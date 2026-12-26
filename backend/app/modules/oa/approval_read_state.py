"""Encrypted employee delegation state shared by CRM workers."""

from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from secrets import compare_digest

from cryptography.fernet import Fernet, InvalidToken
from pydantic import SecretStr
from sqlalchemy import DateTime, ForeignKey, Index, String, Text, delete, or_, select, update
from sqlalchemy.orm import Mapped, mapped_column

from app.core.base import Base
from app.core.config import settings as cfg
from app.modules.auth.model import LoginSession, SESSION_ACTIVE

from . import approval_read as access


class ApprovalReadState(Base):
    __tablename__ = "oa_approval_read_states"
    __table_args__ = (
        Index("ix_oa_approval_read_state_flow", "flow_ref", unique=True),
        Index("ix_oa_approval_read_state_expiry", "flow_expires_at", "grant_expires_at"),
    )

    sid: Mapped[str] = mapped_column(String(64), ForeignKey("login_sessions.sid", ondelete="CASCADE"),
                                    primary_key=True)
    flow_ref: Mapped[str | None] = mapped_column(String(64))
    flow_payload: Mapped[str | None] = mapped_column(Text)
    flow_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    grant_payload: Mapped[str | None] = mapped_column(Text)
    grant_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


def cipher() -> Fernet:
    try:
        return Fernet(cfg.oa_approval_read_encryption_key.get_secret_value().encode("ascii"))
    except (ValueError, TypeError):
        raise access.unavailable() from None


def seal(body: dict) -> str:
    return cipher().encrypt(json.dumps(body, separators=(",", ":")).encode()).decode()


def unseal(blob: str) -> dict:
    try:
        return json.loads(cipher().decrypt(blob.encode(), ttl=access.TOKEN_TTL))
    except (InvalidToken, ValueError, TypeError):
        raise access.authorization_required() from None


def digest(state: str) -> str:
    return sha256(state.encode()).hexdigest()


async def start(session, state: str, flow: access.Flow):
    now = datetime.now(UTC)
    encrypted = seal(asdict(flow))
    # Lock the existing CRM session while opening or replacing the one pending flow.
    login = (await session.execute(select(LoginSession).where(
        LoginSession.sid == flow.crm_sid,
    ).with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()
    if (login is None or login.status != SESSION_ACTIVE or login.user_id != flow.crm_user_id
            or login.token_id != flow.crm_token_id or login.oidc_identity != (None if flow.identity.get("binding_only") else flow.identity)):
        raise access.authorization_required()
    await session.execute(delete(ApprovalReadState).where(
        ApprovalReadState.sid != flow.crm_sid,
        or_(ApprovalReadState.flow_expires_at.is_(None), ApprovalReadState.flow_expires_at <= now),
        or_(ApprovalReadState.grant_expires_at.is_(None), ApprovalReadState.grant_expires_at <= now),
    ))
    row = await session.get(ApprovalReadState, flow.crm_sid)
    # A background check must never replace an employee's unfinished interactive flow.
    if (flow.silent and row is not None and row.flow_ref and row.flow_expires_at
            and row.flow_expires_at.replace(tzinfo=UTC) > now
            and row.flow_payload and not unseal(row.flow_payload).get("silent")):
        raise access.authorization_required()
    if row is None:
        row = ApprovalReadState(sid=flow.crm_sid)
        session.add(row)
    row.flow_ref = digest(state)
    row.flow_payload = encrypted
    row.flow_expires_at = now + timedelta(seconds=access.FLOW_TTL)
    await session.commit()


async def consume(session, state: str, cookie: str | None) -> access.Flow:
    if not cookie or not compare_digest(state.encode(), cookie.encode()):
        raise access.authorization_required()
    row = (await session.execute(select(ApprovalReadState).where(
        ApprovalReadState.flow_ref == digest(state),
        ApprovalReadState.flow_payload.is_not(None),
        ApprovalReadState.flow_expires_at > datetime.now(UTC),
    ).with_for_update())).scalar_one_or_none()
    if row is None:
        raise access.authorization_required()
    flow = access.Flow(**unseal(row.flow_payload))
    if flow.crm_sid != row.sid or flow.client_id != cfg.oa_approval_read_client_id:
        raise access.authorization_required()
    row.flow_payload = None
    await session.commit()
    return flow


async def save(session, state: str, grant: access.ReadGrant):
    body = {
        **asdict(grant),
        "token": grant.token.get_secret_value(),
        "scopes": sorted(grant.scopes),
        "expires": grant.expires.isoformat(),
    }
    result = await session.execute(update(ApprovalReadState).where(
        ApprovalReadState.sid == grant.crm_sid, ApprovalReadState.flow_ref == digest(state),
        ApprovalReadState.flow_payload.is_(None),
        ApprovalReadState.flow_expires_at > datetime.now(UTC),
    ).values(flow_ref=None, flow_expires_at=None, grant_payload=seal(body), grant_expires_at=grant.expires))
    if result.rowcount != 1:
        raise access.authorization_required()
    await session.commit()


async def lookup(session, user) -> tuple[access.ReadGrant, str]:
    if not user.sid:
        raise access.authorization_required()
    blob = await session.scalar(select(ApprovalReadState.grant_payload).where(
        ApprovalReadState.sid == user.sid,
        ApprovalReadState.grant_expires_at > datetime.now(UTC),
    ))
    if not blob:
        raise access.authorization_required()
    identity = await access.read_identity(user.id, user.oa_identity)
    body = unseal(blob)
    grant = access.ReadGrant(**{
        **body, "scopes": frozenset(body["scopes"]), "token": SecretStr(body["token"]),
        "expires": datetime.fromisoformat(body["expires"]),
    })
    if (grant.crm_user_id != user.id or grant.crm_sid != user.sid or grant.identity != identity
            or grant.client_id != cfg.oa_approval_read_client_id or not set(access.SCOPE.split()) <= grant.scopes
            or grant.expires <= datetime.now(UTC)):
        raise access.authorization_required()
    return grant, blob


async def drop(session, sid: str, blob: str):
    # A late rejection of an old token must not clear a replacement grant.
    await session.execute(update(ApprovalReadState).where(
        ApprovalReadState.sid == sid, ApprovalReadState.grant_payload == blob,
    ).values(grant_payload=None, grant_expires_at=None))
    await session.commit()
