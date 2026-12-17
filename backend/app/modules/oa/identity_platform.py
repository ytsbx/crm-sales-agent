"""CRM adapter to the OA-managed identity platform."""

import asyncio
from dataclasses import dataclass
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx

from app.core.config import settings
from app.core.errors import AppError, ErrorCode


@dataclass(frozen=True)
class Binding:
    subject: str
    account_id: int
    revision: int


def unavailable():
    return AppError(ErrorCode.EXTERNAL_ERROR, "天初 OA 身份平台暂不可用，请稍后重试", 503)


def require_local_binding_management():
    if settings.identity_platform_bindings_enabled:
        raise AppError(ErrorCode.FORBIDDEN, "请在天初 OA 身份平台维护员工绑定", 403)


_in_flight: dict[tuple, asyncio.Task] = {}


async def share_in_flight(key, fetch):
    """Reuse a concurrent OA request without caching its result after completion."""
    key = (asyncio.get_running_loop(), *key)
    task = _in_flight.get(key)
    if task is None or task.done():
        task = _in_flight[key] = asyncio.create_task(fetch())

        def clear(completed):
            if _in_flight.get(key) is completed:
                _in_flight.pop(key)
            if not completed.cancelled():
                completed.exception()

        task.add_done_callback(clear)
    return await asyncio.shield(task)


async def resolve(*, subject: str | None = None, account_id: int | None = None) -> Binding | None:
    return await share_in_flight(("binding", subject, account_id),
                                 lambda: _fetch_binding(subject=subject, account_id=account_id))


async def _fetch_binding(*, subject: str | None = None, account_id: int | None = None) -> Binding | None:
    if (subject is None) == (account_id is None):
        raise ValueError("Pass one identity key")
    token = settings.oa_sso_service_token.get_secret_value()
    issuer = settings.oa_oidc_issuer
    try:
        base = urlsplit(issuer)
        if not (settings.oa_oidc_enabled and settings.oa_tenant_id and settings.oa_oidc_client_id and token
                and base.scheme == "https" and base.hostname
                and not (base.username or base.password or base.query or base.fragment)):
            raise unavailable()
        payload = {"client_id": settings.oa_oidc_client_id}
        payload.update({"subject": subject} if subject is not None else {"account_id": str(account_id)})
        async with httpx.AsyncClient(timeout=5, follow_redirects=False) as client:
            response = await client.post(
                issuer.rstrip("/") + "/api/v1/identity-platform/bindings/resolve/",
                json=payload,
                headers={"Authorization": "Bearer " + token, "X-Request-ID": str(uuid4())},
            )
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise unavailable()
        body = response.json()
        raw_subject, raw_id, revision = body["subject"], body["account_id"], body["revision"]
        if (str(UUID(raw_subject)) != raw_subject
                or not isinstance(raw_id, str) or not raw_id.isascii() or not raw_id.isdecimal()
                or len(raw_id) > 19 or not 1 <= int(raw_id) <= 2**63 - 1 or str(int(raw_id)) != raw_id
                or type(revision) is not int or revision <= 0
                or subject is not None and subject != raw_subject
                or account_id is not None and str(account_id) != raw_id):
            raise unavailable()
        return Binding(raw_subject, int(raw_id), revision)
    except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
        raise unavailable() from None
