"""Run backend/.venv/bin/python ops/qa/oa121_access_preflight.py from the checkout.
Exercise the local ASGI factory without startup, live HTTP, database or external credentials.
"""
import asyncio
import os
from pathlib import Path
import sys
from secrets import token_hex

os.environ.update(DATABASE_URL="postgresql+asyncpg://qa@127.0.0.1:1/never_used",
                  SCHEDULER_ENABLED="0")
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from starlette.routing import Match
from app.main import app
from app.modules.oa import archive_access, metric_router

SCOPE = dict(entity_ref="qa01", period_start="2026-11-01", period_end="2026-12-01",
             rule_version=1, purpose="display")
CHECKS = {
    "metrics/sales_net": SCOPE,
    "commercial-fulfillments/QA1": dict(from_revision=0),
    "quote-comparisons/QA1": dict(base_version=1, current_version=2, purpose="display"),
}
ERRORS = {
    (403, "CAPABILITY_DISABLED"): {"销售指标读取尚未启用", "读取尚未启用"},
    (403, "FORBIDDEN"): {"无权读取该指标或统计范围", "查询超出授权范围"},
    (401, "UNAUTHENTICATED"): {"缺少有效凭据"},
}


def require(condition, name):
    if not condition:
        raise RuntimeError(name + " failed (response withheld)")


async def probe(target, label, expected, token=None):
    headers = {"X-Request-ID": "qa-check"}
    if token:
        headers["Authorization"] = "Bearer " + token
    async with AsyncClient(transport=ASGITransport(app=target), base_url="http://localhost",
                           headers=headers) as client:
        for (suffix, query), want in zip(CHECKS.items(), expected, strict=True):
            path = "/integration/v1/" + suffix
            name = label + " " + suffix
            scope = {"type": "http", "method": "GET", "path": path}
            mounted = any(route.matches(scope)[0] == Match.FULL for route in target.routes)
            response = await client.get(path, params=query)
            data = response.json()
            if not mounted:
                require(response.status_code == 404 and data == {"code": 40401, "message": "接口或数据不存在", "data": None}, name)
                status = "UNMOUNTED"
            else:
                status = data.get("error_code")
                require(response.headers.get("cache-control") == "no-store", name)
                require(data.get("message") in ERRORS.get((response.status_code, status), set()), name)
                rid = data.get("request_id")
                require(rid == "qa-check" or (isinstance(rid, str) and len(rid) == 32
                        and all(c in "0123456789abcdef" for c in rid)), name)
                require(data == dict(request_id=rid, message_id=None, error_code=status,
                                     message=data["message"], retryable=False,
                                     retry_after_seconds=None, issues=[]), name)
            print(name, response.status_code, status)
            require(status == want, name)


def no_db():
    raise RuntimeError("unexpected archive read")


async def main():
    disabled = "CAPABILITY_DISABLED"
    await probe(app, "local-default", [disabled, "UNMOUNTED", "UNMOUNTED"])
    isolated = FastAPI()
    isolated.include_router(metric_router.router)
    isolated.include_router(archive_access.router)
    await probe(isolated, "mounted-off", [disabled] * 3)
    token = token_hex(24)
    scope = metric_router.MetricQuery(**dict(SCOPE, entity_ref="other"))
    grant = archive_access.Grant(SecretStr(token), "fixture", metrics=scope)
    archive_access.install_archive_access(isolated, grant, no_db)
    await probe(isolated, "missing-credential", [disabled, "UNAUTHENTICATED", "UNAUTHENTICATED"])
    await probe(isolated, "wrong-scope", ["FORBIDDEN"] * 3, token)


if __name__ == "__main__":
    asyncio.run(main())
