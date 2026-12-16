"""OA OIDC confidential client. Only a signed short-lived flow cookie reaches the browser."""

import secrets
import time
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import httpx2
import jwt
from authlib.integrations.httpx_client import AsyncOAuth2Client
from authlib.integrations.base_client.errors import OAuthError
from fastapi import Request
from fastapi.responses import RedirectResponse

from app.core.config import settings as cfg
from app.core.errors import AppError, ErrorCode

COOKIE = "__Host-crm-flow"


def denied():
    return AppError(ErrorCode.UNAUTHORIZED, "OA 身份或授权已失效，请重新登录", 401)


def unavailable():
    return AppError(ErrorCode.EXTERNAL_ERROR, "OA 核验暂不可用，请稍后重试", 503)


def binding(identity):
    if (
        not identity
        or not cfg.oa_oidc_enabled
        or not cfg.oa_tenant_id
        or (
            identity["tenant_id"] != cfg.oa_tenant_id
            or identity["issuer"] != cfg.oa_oidc_issuer
            or identity["client_id"] != cfg.oa_oidc_client_id
        )
    ):
        raise denied()
    key = "|".join(identity[k] for k in ("issuer", "tenant_id", "subject"))
    user_id = cfg.oa_oidc_bindings.get(key)
    if not user_id:
        raise denied()
    return user_id


async def check_session(identity, user_id):
    if binding(identity) != user_id:
        raise denied()
    token = cfg.oa_sso_service_token.get_secret_value()
    if not token or not cfg.oa_oidc_issuer.startswith("https://"):
        raise unavailable()
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.post(
                cfg.oa_oidc_issuer.rstrip("/") + "/api/v1/sso/session-check",
                headers={"Authorization": "Bearer " + token, "X-Request-ID": str(uuid4())},
                json={k: identity[k] for k in ("sid", "client_id", "tenant_id", "subject", "auth_version")},
            )
            response.raise_for_status()
            result = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise unavailable() from exc
    if not isinstance(result, dict) or type(result.get("active")) is not bool:
        raise unavailable()
    if (
        not result["active"]
        or type(result.get("current_version")) is not int
        or result["current_version"] != identity["auth_version"]
    ):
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
    return AsyncOAuth2Client(
        cfg.oa_oidc_client_id,
        cfg.oa_oidc_client_secret.get_secret_value(),
        scope="openid",
        redirect_uri=cfg.oa_oidc_callback,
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
        if meta["issuer"] != issuer or any(
            urlsplit(meta[k])[:2] != urlsplit(issuer)[:2]
            for k in ("authorization_endpoint", "token_endpoint", "jwks_uri")
        ):
            raise unavailable()
        return meta
    except (httpx.HTTPError, KeyError, ValueError, TypeError) as exc:
        raise unavailable() from exc


async def start(next_path):
    async with oauth() as client:
        meta = await discovery()
        nonce, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
        url, state = client.create_authorization_url(
            meta["authorization_endpoint"], nonce=nonce, code_verifier=verifier
        )
    if (
        not next_path.startswith("/")
        or next_path.startswith("//")
        or "\\" in next_path
        or len(next_path) > 512
    ):
        next_path = "/workbench"
    flow = jwt.encode(
        dict(
            state=state,
            nonce=nonce,
            verifier=verifier,
            next=next_path,
            aud="crm-oa-flow",
            exp=int(time.time()) + 300,
        ),
        cfg.jwt_secret,
        algorithm="HS256",
    )
    response = RedirectResponse(url, 302, headers={"Cache-Control": "no-store"})
    response.set_cookie(COOKIE, flow, max_age=300, secure=True, httponly=True, samesite="lax")
    return response


async def exchange(request: Request, code: str, state: str):
    try:
        flow = jwt.decode(
            request.cookies.get(COOKIE, ""), cfg.jwt_secret, algorithms=["HS256"], audience="crm-oa-flow"
        )
        if not code or not secrets.compare_digest(flow["state"], state):
            raise denied()
        async with oauth() as client:
            meta = await discovery()
            tokens = await client.fetch_token(
                meta["token_endpoint"],
                grant_type="authorization_code",
                code=code,
                code_verifier=flow["verifier"],
            )
        async with httpx.AsyncClient(timeout=5) as http:
            keys = jwt.PyJWKSet.from_dict((await http.get(meta["jwks_uri"])).raise_for_status().json())
        raw = tokens["id_token"]
        key = keys[jwt.get_unverified_header(raw)["kid"]]
        claims = jwt.decode(
            raw,
            key.key,
            algorithms=["RS256"],
            audience=cfg.oa_oidc_client_id,
            issuer=cfg.oa_oidc_issuer,
            options={"require": ["exp", "iat", "sub", "sid", "tenant_id", "auth_version", "nonce"]},
        )
        if (
            claims["nonce"] != flow["nonce"]
            or claims.get("azp", cfg.oa_oidc_client_id) != cfg.oa_oidc_client_id
            or (isinstance(claims["aud"], list) and len(claims["aud"]) > 1 and not claims.get("azp"))
            or type(claims["auth_version"]) is not int
            or claims["auth_version"] < 1
        ):
            raise denied()
        identity = dict(
            issuer=claims["iss"],
            client_id=cfg.oa_oidc_client_id,
            subject=claims["sub"],
            sid=claims["sid"],
            tenant_id=claims["tenant_id"],
            auth_version=claims["auth_version"],
        )
        user_id = binding(identity)
        await check_session(identity, user_id)
        return user_id, identity, flow["next"]
    except (httpx.HTTPError, httpx2.HTTPError) as exc:
        raise unavailable() from exc
    except (jwt.PyJWTError, KeyError, ValueError, TypeError, OAuthError) as exc:
        raise denied() from exc
