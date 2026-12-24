"""Employee-scoped OA reads. Never retry an OA denial through personal OAuth."""
import asyncio
import time
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import jwt
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from sqlalchemy import select

from app.core.config import settings as cfg
from app.core.errors import AppError, ErrorCode
from app.modules.auth.session import load_active_session
from app.modules.user.model import User
from . import identity_platform
from .approval_read import unavailable

ROOT = "/api/v1/integrations/delegated-approvals/"
VERIFY = "请使用本人钉钉或 OA 重新登录 CRM，或设置个人密码后重新登录"
STALE = "员工绑定已变更，请重新登录 CRM"
DENIALS = {
    "identity_binding_required": "当前账号未绑定 OA 员工，请联系管理员核对绑定",
    "identity_employee_unavailable": "OA 员工账号已停用或离职",
    "identity_verification_required": VERIFY,
    "identity_access_revoked": "OA 员工应用授权未生效或已撤销，请联系管理员",
    "approval_read_forbidden": "请联系 OA 主管理员为 CRM 开通审批读取权限",
}


async def pin_local_binding(login, method, *, verified):
    if not cfg.oa_delegated_read_enabled or method not in cfg.oa_delegated_read_methods:
        return
    # Bind once at actual sign-in, never during refresh or when opening an approval.
    data = {"method": method, "error": "identity_verification_required"}
    if verified and cfg.identity_platform_bindings_enabled:
        try:
            link = await asyncio.wait_for(identity_platform.resolve(account_id=login.user_id),
                                          cfg.oa_delegated_read_timeout)
        except (AppError, TimeoutError):
            data["error"] = "unavailable"
        else:
            if link is None:
                data["error"] = "identity_binding_required"
            else:
                data = dict(method=method, account_id=link.account_id, subject=link.subject,
                            revision=link.revision, issuer=cfg.oa_oidc_issuer,
                            tenant=cfg.oa_tenant_id, client=cfg.oa_oidc_client_id)
    login.oa_identity = {"crm_approval_binding": data}


def signing_key():
    try:
        url = urlsplit(cfg.oa_oidc_issuer)
        if not (cfg.identity_platform_bindings_enabled and cfg.oa_oidc_enabled and
                cfg.oa_oidc_client_id and cfg.oa_tenant_id and cfg.oa_sso_service_token.get_secret_value()
                and url.scheme == "https" and url.hostname and not
                (url.username or url.password or url.query or url.fragment)):
            raise unavailable()
        key = load_pem_private_key(Path(cfg.oa_delegated_read_key_file).read_bytes(), password=None)
        if not isinstance(key, RSAPrivateKey) or key.key_size < 2048:
            raise unavailable()
        return key
    except (OSError, ValueError, TypeError, UnsupportedAlgorithm):
        raise unavailable() from None


async def proof(session, user, *, retry):
    # get_current_user already checked OIDC and the live CRM session for this request.
    if user.oa_identity and not retry:
        if "oa_oidc" not in cfg.oa_delegated_read_methods:
            raise AppError(ErrorCode.FORBIDDEN, "此登录方式未开通审批读取，请联系管理员", 403)
        return dict(auth_method="oa_oidc", sub=user.oa_identity["subject"],
                    binding_revision=user.oa_identity["platform_binding_revision"],
                    account_id=str(user.id), identity_verified=True)
    active = await session.scalar(select(User.id).where(User.id == user.id, User.status == "active"))
    if not active or not user.token_id:
        raise AppError(ErrorCode.UNAUTHORIZED, "登录状态已失效，请重新登录", 401)
    login = await load_active_session(session, user.sid, user.id, token_id=user.token_id)
    if login.oidc_identity:
        # load_active_session already checked the OIDC session, subject and revision.
        identity = login.oidc_identity
        method, subject, revision = "oa_oidc", identity["subject"], identity["platform_binding_revision"]
    else:
        data = (login.oa_identity or {}).get("crm_approval_binding") or {}
        method = data.get("method")
        if data.get("error") == "unavailable":
            raise AppError(ErrorCode.EXTERNAL_ERROR, "登录时未能核验 OA 身份，请稍后重新登录", 503)
        if data.get("error") or method not in ("dingtalk", "password"):
            raise AppError(ErrorCode.FORBIDDEN, DENIALS.get(data.get("error"), VERIFY), 403)
        link = await identity_platform.resolve(account_id=user.id)
        if not link or (data["issuer"], data["tenant"], data["client"], data["account_id"],
                        data["subject"], data["revision"]) != (
                cfg.oa_oidc_issuer, cfg.oa_tenant_id, cfg.oa_oidc_client_id, user.id,
                link.subject, link.revision):
            raise AppError(ErrorCode.VERSION_CONFLICT, STALE, 409)
        subject, revision = link.subject, link.revision
    if method not in cfg.oa_delegated_read_methods:
        raise AppError(ErrorCode.FORBIDDEN, "此登录方式未开通审批读取，请联系管理员", 403)
    return dict(auth_method=method, sub=subject, binding_revision=revision,
                account_id=str(user.id), identity_verified=True)


async def read(session, user, path, params):
    audience = cfg.oa_oidc_issuer.rstrip("/") + ROOT
    key = await asyncio.to_thread(signing_key)
    try:
        async with httpx.AsyncClient(timeout=cfg.oa_delegated_read_timeout, follow_redirects=False) as client:
            for attempt in range(2):
                identity = await proof(session, user, retry=bool(attempt))
                await session.rollback()
                request = client.build_request("GET", audience + path, params=params)
                rid, now = str(uuid4()), int(time.time())
                claims = dict(identity, iss=cfg.oa_oidc_client_id, aud=audience, tenant_id=cfg.oa_tenant_id,
                              iat=now, exp=now + 60, jti=rid, method="GET", target=request.url.raw_path.decode("ascii"))
                request.headers.update({
                    "Authorization": "Bearer " + cfg.oa_sso_service_token.get_secret_value(),
                    "X-OA-Client-ID": cfg.oa_oidc_client_id, "X-Request-ID": rid,
                    "X-OA-Employee-Assertion": jwt.encode(claims, key, algorithm="RS256"),
                })
                response = await client.send(request)
                status = response.status_code
                if status >= 500:
                    raise unavailable()
                body = response.json()
                if not isinstance(body, dict):
                    raise unavailable()
                if status == 200:
                    return body
                code = body.get("code")
                if not isinstance(code, str):
                    raise unavailable()
                if not attempt and (status, code) in ((401, "assertion_expired"), (409, "assertion_replayed")):
                    continue
                if status == 403:
                    raise AppError(ErrorCode.FORBIDDEN, DENIALS.get(code, "无权查看此审批"), 403)
                if status == 404:
                    raise AppError(ErrorCode.NOT_FOUND, "审批不存在或无权查看", 404)
                if status == 409 and code == "identity_binding_stale":
                    raise AppError(ErrorCode.VERSION_CONFLICT, STALE, 409)
                if status == 401 and code == "invalid_client":
                    raise AppError(ErrorCode.EXTERNAL_ERROR, "审批读取配置无效，请联系管理员", 503)
                raise unavailable()
    except (httpx.HTTPError, ValueError, jwt.PyJWTError):
        raise unavailable() from None
