"""Short-lived, employee-delegated OA approval access for the CRM backend."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from secrets import token_urlsafe
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import httpx2
import jwt
from authlib.integrations.base_client.errors import OAuthError
from pydantic import SecretStr

from app.core.config import settings as cfg
from app.core.errors import AppError, ErrorCode

from . import identity_platform, oidc

SCOPE = "openid approvals.read"
COOKIE = "__Host-crm-oa-approval-read"
FLOW_TTL = 300
TOKEN_TTL = 600
# 统一应用后，审批授权与 OA 登录共用同一回调；前端 /sso/callback 按 state 前缀分流。
SHARED_CALLBACK_PATH = "/sso/callback"
APPROVAL_STATE_PREFIX = "ar_"


def authorization_required():
    return AppError(ErrorCode.OA_APPROVAL_READ_AUTH_REQUIRED, "请授权读取天初 OA 审批", 403)


def unavailable():
    return AppError(ErrorCode.EXTERNAL_ERROR, "天初 OA 审批读取暂不可用", 503)


def require_config():
    try:
        issuer = urlsplit(cfg.oa_oidc_issuer)
        callback = urlsplit(cfg.oa_approval_read_callback)
        login_callback = urlsplit(cfg.oa_oidc_callback)
        valid_urls = all(
            url.scheme == "https" and url.hostname and not
            (url.username or url.password or url.query or url.fragment)
            for url in (issuer, callback, login_callback)
        )
    except ValueError:
        valid_urls = False
    if not (
        cfg.oa_approval_read_enabled and cfg.oa_oidc_enabled and valid_urls
        and callback.path == SHARED_CALLBACK_PATH
        and cfg.oa_approval_read_callback == cfg.oa_oidc_callback
        # 不强制与 OA_OIDC_CLIENT_ID 相同：OA 切登录应用前，审批可先指向新的统一应用。
        and cfg.oa_approval_read_client_id
        and cfg.oa_approval_read_client_secret.get_secret_value()
    ):
        raise unavailable()


async def read_identity(account_id: int, login_identity: dict | None) -> dict:
    # OIDC 登录身份已经过 load_active_session 核验。其他入口只解析绑定，
    # 不写回登录会话，仍须 OA 本人授权并核对返回的 subject。
    if login_identity:
        return login_identity
    if not cfg.identity_platform_bindings_enabled:
        raise authorization_required()
    link = await identity_platform.resolve(account_id=account_id)
    if not link:
        raise AppError(ErrorCode.FORBIDDEN, "当前 CRM 账号未关联有效的 OA 员工，请联系管理员核对绑定", 403)
    return dict(issuer=cfg.oa_oidc_issuer, tenant_id=cfg.oa_tenant_id,
                client_id=cfg.oa_oidc_client_id, subject=link.subject,
                platform_binding_revision=link.revision, binding_only=True)


def read_oauth():
    return oidc.oauth_client(
        cfg.oa_approval_read_client_id, cfg.oa_approval_read_client_secret.get_secret_value(),
        scope=SCOPE, callback=cfg.oa_approval_read_callback,
    )


@dataclass(frozen=True)
class Flow:
    crm_user_id: int
    crm_sid: str
    crm_token_id: str | None
    identity: dict
    client_id: str
    nonce: str
    verifier: str
    silent: bool = False


@dataclass(frozen=True)
class ReadGrant:
    crm_user_id: int
    crm_sid: str
    identity: dict
    client_id: str
    scopes: frozenset[str]
    token: SecretStr
    expires: datetime


async def authorization_url(user, *, silent: bool = False) -> tuple[str, str, Flow]:
    if not user.sid:
        raise authorization_required()
    identity = await read_identity(user.id, user.oa_identity)
    nonce, verifier = token_urlsafe(32), token_urlsafe(48)
    state = APPROVAL_STATE_PREFIX + token_urlsafe(32)
    meta = await oidc.discovery()
    async with read_oauth() as client:
        url, _ = client.create_authorization_url(
            meta["authorization_endpoint"], state=state, nonce=nonce, code_verifier=verifier, prompt="none" if silent else "consent",
        )
    return url, state, Flow(user.id, user.sid, user.token_id, dict(identity),
                            cfg.oa_approval_read_client_id, nonce, verifier, silent=silent)


async def exchange(code: str, flow: Flow) -> ReadGrant:
    meta = await oidc.discovery()
    started_at = datetime.now(UTC)
    try:
        async with read_oauth() as client:
            tokens = await client.fetch_token(
                meta["token_endpoint"], grant_type="authorization_code", code=code, code_verifier=flow.verifier,
            )
        claims = await oidc.verified_claims(meta, tokens["id_token"], flow.client_id, flow.nonce)
        scopes = frozenset(tokens["scope"].split())
        token = tokens["access_token"]
        lifetime = int(tokens["expires_in"])
        if (
            claims["sub"] != flow.identity["subject"]
            or claims["tenant_id"] != flow.identity["tenant_id"]
            or not set(SCOPE.split()) <= scopes
            or tokens.get("token_type", "").lower() != "bearer"
            or not isinstance(token, str) or not token or not token.isascii()
            or any(c.isspace() or not c.isprintable() for c in token) or lifetime <= 0
        ):
            raise authorization_required()
    except (httpx.HTTPError, httpx2.HTTPError):
        raise unavailable() from None
    except AppError as exc:
        if exc.http_status == 401:
            raise authorization_required() from None
        raise
    except OAuthError as exc:
        if exc.error in {"server_error", "temporarily_unavailable", "invalid_client"}:
            raise unavailable() from None
        raise authorization_required() from None
    except (jwt.PyJWTError, KeyError, AttributeError, TypeError, ValueError, OverflowError):
        raise authorization_required() from None
    expires = started_at + timedelta(seconds=min(lifetime, TOKEN_TTL))
    if expires <= datetime.now(UTC):
        raise authorization_required()
    return ReadGrant(flow.crm_user_id, flow.crm_sid, flow.identity, flow.client_id, scopes,
                     SecretStr(token), expires)


async def read(grant: ReadGrant, path: str, params: dict | None = None) -> dict:
    try:
        async with httpx.AsyncClient(timeout=5, follow_redirects=False) as client:
            response = await client.get(
                cfg.oa_oidc_issuer.rstrip("/") + "/api/v1/integrations/" + path,
                params=params,
                headers={"Authorization": "Bearer " + grant.token.get_secret_value(),
                         "X-Request-ID": str(uuid4())},
            )
    except httpx.HTTPError:
        raise unavailable() from None
    if response.status_code == 401:
        raise authorization_required()
    if response.status_code == 403:
        raise AppError(ErrorCode.FORBIDDEN, "当前员工或应用没有此 OA 审批的读取权限", 403)
    if response.status_code == 404:
        raise AppError(ErrorCode.NOT_FOUND, "OA 审批或页面不存在或不可查看", 404)
    if response.status_code != 200:
        raise unavailable()
    try:
        body = response.json()
        if not isinstance(body, dict):
            raise ValueError
        return body
    except ValueError:
        raise unavailable() from None
