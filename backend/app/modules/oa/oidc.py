"""OA OIDC confidential client. One opaque browser cookie per short-lived server-side login attempt."""

import asyncio
import json
import secrets
import time
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
import httpx2
import jwt
from authlib.integrations.httpx_client import AsyncOAuth2Client
from authlib.integrations.base_client.errors import OAuthError
from fastapi import Request
from fastapi.responses import RedirectResponse
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings as cfg
from app.core.errors import AppError, ErrorCode
from app.modules.auth.model import OaOidcUnboundSubject
from app.modules.user.model import User

from . import identity_platform

COOKIE = "__Host-crm-flow"
# Production runs a single ASGI worker. Restarting safely expires pending logins.
_flows: dict[str, dict] = {}
_TTL = 300


def cookie_name(state: str) -> str:
    return f"{COOKIE}-{state}"


def callback_params(raw: bytes) -> tuple[str, str]:
    # 不让 JSON 解码器静默接受重复参数，也不回显回调内容。
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise denied()
        return result

    try:
        data = json.loads(raw, object_pairs_hook=unique)
    except (ValueError, RecursionError):
        raise denied() from None
    if not isinstance(data, dict) or not isinstance(data.get("state"), str):
        raise denied()
    code = data.get("code")
    if "error" in data or not isinstance(code, str) or not code.strip():
        code = ""
    return code, data["state"]


def consume_flow(request, state):
    # No await between verification and removal in the worker event loop.
    flow = _flows.get(state)
    if not flow or flow["expires"] <= time.monotonic():
        raise denied()
    browser = request.cookies.get(cookie_name(state), "")
    if not browser.isascii() or not secrets.compare_digest(browser, flow["browser"]):
        raise denied()
    return _flows.pop(state)



def denied():
    return AppError(ErrorCode.UNAUTHORIZED, "OA 身份或授权已失效，请重新登录", 401)


def unavailable():
    return AppError(ErrorCode.EXTERNAL_ERROR, "OA 核验暂不可用，请稍后重试", 503)


async def binding(session: AsyncSession, identity: dict | None, *, establish: bool = False) -> int:
    if not (
        identity and cfg.oa_oidc_enabled and cfg.oa_tenant_id and cfg.oa_oidc_client_id
        and identity.get("tenant_id") == cfg.oa_tenant_id
        and identity.get("issuer") == cfg.oa_oidc_issuer
        and identity.get("client_id") == cfg.oa_oidc_client_id
    ):
        raise denied()
    subject = identity.get("subject")
    try:
        if str(UUID(subject)) != subject:
            raise denied()
    except (AttributeError, TypeError, ValueError):
        raise denied() from None
    if cfg.identity_platform_bindings_enabled:
        expected = identity.get("platform_binding_revision")
        if not establish and (type(expected) is not int or expected <= 0):
            raise denied()
        link = await identity_platform.resolve(subject=subject)
        if link is None or (not establish and link.revision != expected):
            raise denied()
        active = await session.scalar(select(User.id).where(User.id == link.account_id, User.status == "active"))
        if active is None:
            raise denied()
        if establish:
            identity["platform_binding_revision"] = link.revision
        return active

    if "platform_binding_revision" in identity:
        raise denied()
    namespace = f"{cfg.oa_oidc_issuer}|{cfg.oa_tenant_id}|"
    key = namespace + subject
    configured_id = cfg.oa_oidc_bindings.get(key)
    matches = (await session.execute(
        select(User.id, User.oa_user_id, User.status)
        .where(or_(User.oa_user_id == subject, User.id == configured_id))
    )).all()
    bound = [row for row in matches if row.oa_user_id == subject]
    if len(bound) > 1 or (bound and configured_id is not None and bound[0].id != configured_id):
        raise denied()
    if bound:
        account = bound[0]
    else:
        account = next((row for row in matches if row.id == configured_id), None)
        if account is None or account.oa_user_id is not None or await session.get(OaOidcUnboundSubject, subject):
            raise denied()
    if account.status != "active" or any(
        other_key != key and other_key.startswith(namespace) and other_id == account.id
        for other_key, other_id in cfg.oa_oidc_bindings.items()
    ):
        raise denied()
    return account.id


async def check_session(
    session: AsyncSession, identity: dict | None, user_id: int | None = None, *, establish: bool = False,
) -> int:
    resolved_id = await binding(session, identity, establish=establish)
    if user_id is not None and resolved_id != user_id:
        raise denied()
    proof = {key: identity[key] for key in ("sid", "client_id", "tenant_id", "subject", "auth_version")}
    await identity_platform.share_in_flight(
        ("session", *proof.values()), lambda: verify_remote_session(proof),
    )
    return resolved_id


async def verify_remote_session(proof: dict) -> None:
    token = cfg.oa_sso_service_token.get_secret_value()
    if not token or not cfg.oa_oidc_issuer.startswith("https://"):
        raise unavailable()
    try:
        # Retry transient session checks once, keeping the original overall timeout.
        async with asyncio.timeout(5), httpx.AsyncClient(timeout=5) as client:
            for attempt in range(2):
                try:
                    response = await client.post(
                        cfg.oa_oidc_issuer.rstrip("/") + "/api/v1/sso/session-check",
                        headers={"Authorization": "Bearer " + token, "X-Request-ID": str(uuid4())},
                        json=proof,
                    )
                except httpx.TransportError:
                    if attempt:
                        raise
                else:
                    if attempt or response.status_code not in (502, 503, 504):
                        break
                await asyncio.sleep(0.2)
            if response.status_code != 200:
                raise unavailable()
            result = response.json()
    except (httpx.HTTPError, ValueError, TimeoutError) as exc:
        raise unavailable() from exc
    if not isinstance(result, dict) or type(result.get("active")) is not bool:
        raise unavailable()
    if not result["active"]:
        raise denied()
    if type(result.get("current_version")) is not int or result["current_version"] < 1:
        raise unavailable()
    if result["current_version"] != proof["auth_version"]:
        raise denied()


def oauth():
    if not (
        cfg.oa_oidc_enabled
        and cfg.oa_oidc_client_id
        and cfg.oa_oidc_client_secret.get_secret_value()
        and cfg.oa_oidc_issuer.startswith("https://")
        and cfg.oa_oidc_callback.startswith("https://")
    ):
        raise unavailable()
    return oauth_client(
        cfg.oa_oidc_client_id, cfg.oa_oidc_client_secret.get_secret_value(),
        scope="openid", callback=cfg.oa_oidc_callback,
    )


def oauth_client(client_id: str, secret: str, *, scope: str, callback: str):
    return AsyncOAuth2Client(
        client_id,
        secret,
        scope=scope,
        redirect_uri=callback,
        code_challenge_method="S256",
        token_endpoint_auth_method="client_secret_basic",
        timeout=6,
    )


async def discovery():
    issuer = cfg.oa_oidc_issuer
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            meta = (
                (await client.get(issuer.rstrip("/") + "/.well-known/openid-configuration"))
                .raise_for_status()
                .json()
            )
        if not isinstance(meta, dict) or meta["issuer"] != issuer or any(
            not isinstance(meta[k], str) or urlsplit(meta[k])[:2] != urlsplit(issuer)[:2]
            or urlsplit(meta[k]).fragment
            for k in ("authorization_endpoint", "token_endpoint", "jwks_uri")
        ):
            raise unavailable()
        return meta
    except (httpx.HTTPError, KeyError, ValueError, TypeError) as exc:
        raise unavailable() from exc


async def start(next_path, *, embedded=False, prompt=""):
    if prompt not in ("", "login", "none"):
        raise denied()
    if len(_flows) >= 2048:
        raise unavailable()
    async with oauth() as client:
        meta = await discovery()
        nonce, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
        url, state = client.create_authorization_url(
            meta["authorization_endpoint"], nonce=nonce, code_verifier=verifier,
            **({"prompt": prompt} if prompt else {}),
        )
    if (
        not next_path.startswith("/")
        or next_path.startswith("//")
        or "\\" in next_path
        or any(ord(c) < 32 for c in next_path)
        or len(next_path) > 512
    ):
        next_path = "/workbench"
    if state in _flows or len(_flows) >= 2048:
        raise unavailable()
    browser = secrets.token_urlsafe(32)
    _flows[state] = dict(browser=browser, nonce=nonce, verifier=verifier, next=next_path,
                         embedded=embedded, expires=time.monotonic() + _TTL,
                         callback=cfg.oa_oidc_callback, issuer=cfg.oa_oidc_issuer, client=cfg.oa_oidc_client_id)
    asyncio.get_running_loop().call_later(_TTL, _flows.pop, state, None)
    response = RedirectResponse(url, 302, headers={"Cache-Control": "no-store"})
    response.set_cookie(cookie_name(state), browser, max_age=_TTL, secure=True, httponly=True, samesite="lax")
    return response


async def verified_claims(meta: dict, raw: str, client_id: str, nonce: str) -> dict:
    async with httpx.AsyncClient(timeout=5) as http:
        keys = jwt.PyJWKSet.from_dict((await http.get(meta["jwks_uri"])).raise_for_status().json())
    key = keys[jwt.get_unverified_header(raw)["kid"]]
    claims = jwt.decode(
        raw,
        key.key,
        algorithms=["RS256"],
        audience=client_id,
        issuer=cfg.oa_oidc_issuer,
        options={"require": ["exp", "iat", "sub", "sid", "tenant_id", "auth_version", "nonce"]},
    )
    if (
        type(claims["exp"]) is not int or type(claims["iat"]) is not int
        or claims["exp"] <= claims["iat"]
        or claims["nonce"] != nonce
        or claims.get("azp", client_id) != client_id
        or (isinstance(claims["aud"], list) and len(claims["aud"]) > 1 and not claims.get("azp"))
        or type(claims["auth_version"]) is not int
        or claims["auth_version"] < 1
    ):
        raise denied()
    return claims


async def exchange(session: AsyncSession, request: Request, code: str, state: str):
    try:
        flow = consume_flow(request, state)
        if (not code or flow["callback"] != cfg.oa_oidc_callback
                or flow["issuer"] != cfg.oa_oidc_issuer or flow["client"] != cfg.oa_oidc_client_id):
            raise denied()
        async with oauth() as client:
            meta = await discovery()
            tokens = await client.fetch_token(
                meta["token_endpoint"],
                grant_type="authorization_code",
                code=code,
                code_verifier=flow["verifier"],
            )
        claims = await verified_claims(meta, tokens["id_token"], cfg.oa_oidc_client_id, flow["nonce"])
        if not isinstance(claims["sid"], str) or str(UUID(claims["sid"])) != claims["sid"]:
            raise denied()
        identity = dict(
            issuer=claims["iss"],
            client_id=cfg.oa_oidc_client_id,
            subject=claims["sub"],
            sid=claims["sid"],
            tenant_id=claims["tenant_id"],
            auth_version=claims["auth_version"],
        )
        if flow.get("embedded") is True:
            identity["embedded"] = True
        user_id = await check_session(session, identity, establish=True)
        return user_id, identity, flow["next"]
    except (httpx.HTTPError, httpx2.HTTPError) as exc:
        raise unavailable() from exc
    except (jwt.PyJWTError, KeyError, ValueError, TypeError, OAuthError) as exc:
        raise denied() from exc
