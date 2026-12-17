from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from starlette.requests import Request

from app.core.audit import AuditLog
from app.core.config import settings as cfg
from app.core.errors import AppError
from app.modules.auth.model import LoginSession, OaOidcUnboundSubject
from app.modules.auth.session import load_active_session, open_session
from app.modules.dingtalk import router
from app.modules.oa import client, oidc
from app.modules.user.model import User
from tests.conftest import SyncSessionAsAsync, make_user

pytestmark = pytest.mark.anyio


@pytest.fixture
def bindings(db_session, monkeypatch):
    for model in (LoginSession, OaOidcUnboundSubject, AuditLog):
        model.__table__.create(db_session.get_bind(), checkfirst=True)
    issuer, tenant, subject, other = "https://oa.invalid", *(str(uuid4()) for _ in range(3))
    mapping = {}
    for key, value in {
        "oa_oidc_enabled": True, "oa_oidc_required": False, "oa_oidc_issuer": issuer,
        "oa_oidc_client_id": "crm-login", "oa_tenant_id": tenant, "oa_oidc_bindings": mapping,
    }.items():
        monkeypatch.setattr(cfg, key, value)
    db_session.add_all([
        User(id=1, name="Same Name", username="one", password_hash="synthetic", oa_user_id=subject),
        User(id=2, name="Same Name", username="two", password_hash="synthetic"),
    ])
    db_session.commit()
    session = SyncSessionAsAsync(db_session)
    identity = dict(issuer=issuer, tenant_id=tenant, client_id="crm-login",
                    subject=subject, auth_version=1, sid=str(uuid4()))
    return session, identity, f"{issuer}|{tenant}|", other, mapping


async def test_direct_and_legacy_conflicts(db_session, bindings):
    session, identity, namespace, other, mapping = bindings
    subject = identity["subject"]
    assert await oidc.binding(session, identity) == 1
    mapping[namespace + subject] = 1
    assert await oidc.binding(session, identity) == 1
    mapping[namespace + subject] = 2
    with pytest.raises(AppError) as error:
        await oidc.binding(session, identity)
    assert error.value.http_status == 401
    mapping.clear()
    mapping[namespace + other] = 1
    for presented in (identity, {**identity, "subject": other}):
        with pytest.raises(AppError):
            await oidc.binding(session, presented)
    mapping[namespace + other] = 2
    assert await oidc.binding(session, {**identity, "subject": other}) == 2
    db_session.get(User, 1).status = "disabled"
    db_session.flush()
    invalid = [identity, {**identity, "tenant_id": str(uuid4())},
               {**identity, "client_id": "wrong"}, {**identity, "issuer": "https://wrong.invalid"},
               {**identity, "subject": "two"}, {**identity, "subject": str(uuid4())}]
    for presented in invalid:
        with pytest.raises(AppError) as error:
            await oidc.binding(session, presented)
        assert error.value.http_status == 401


async def test_admin_unlink_revokes_only_oa_subject_and_blocks_legacy_fallback(db_session, monkeypatch, bindings):
    session, identity, namespace, _, mapping = bindings
    subject = identity["subject"]
    mapping[namespace + subject] = 1
    request = Request({"type": "http", "headers": []})
    oa_login = await open_session(session, 1, oa_identity=identity)
    local_login = await open_session(session, 1)
    db_session.commit()
    admin = make_user(101, roles=("admin",))
    await router.set_oa_binding(1, router.OaUserBinding(oa_user_id=None), request, admin, session)
    db_session.refresh(oa_login)
    db_session.refresh(local_login)
    assert oa_login.status == "revoked" and oa_login.revoked_reason == "oa_unbound"
    assert local_login.status == "active"
    assert db_session.get(OaOidcUnboundSubject, subject) is not None
    # Even a stale legacy mapping to another CRM user must not gain access after unlinking.
    for crm_user_id in (1, 2):
        mapping[namespace + subject] = crm_user_id
        with pytest.raises(AppError):
            await oidc.binding(session, identity)
    with pytest.raises(AppError):
        await load_active_session(session, oa_login.sid, 1)
    assert await load_active_session(session, local_login.sid, 1) == local_login

    # An administrator may deliberately restore the verified binding. Prior sessions stay revoked.
    mapping.clear()
    monkeypatch.setattr(client, "list_directory", AsyncMock(return_value={"users": [{"id": subject}]}))
    await router.set_oa_binding(1, router.OaUserBinding(oa_user_id=subject), request, admin, session)
    assert await oidc.binding(session, identity) == 1
    with pytest.raises(AppError):
        await load_active_session(session, oa_login.sid, 1)
