"""企微直接导入客户中心：已停用。

2026-12-05 主人口径：企微好友一律先生成线索，补全公司信息后再走「线索转客户」，
不存在"从企微直接建客户"的路径。接口保留路由，只为给旧调用一个明确的 410。
"""

import httpx
import pytest
from fastapi import FastAPI

from app.core.database import get_db
from app.core.deps import get_current_user
from app.core.errors import register_exception_handlers
from app.core.jsonio import DecimalJSONResponse
from app.modules.wecom import router as routes
from conftest import SyncSessionAsAsync, make_user


@pytest.mark.anyio
async def test_customer_import_endpoints_return_gone(db_session):
    actor = make_user(
        101,
        permissions=(
            "wecom:view",
            "wecom:import",
            "wecom:import_preview",
            "customer:create",
            "customer:assign",
        ),
    )
    app = FastAPI(default_response_class=DecimalJSONResponse)
    register_exception_handlers(app)
    app.include_router(routes.router)
    session = SyncSessionAsAsync(db_session)
    app.dependency_overrides[get_current_user] = lambda: actor
    app.dependency_overrides[get_db] = lambda: session
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        preview = await client.get("/integrations/wecom/customer-import/preview")
        assert preview.status_code == 410, preview.text
        executed = await client.post(
            "/integrations/wecom/customer-import", json={"digest": "0" * 64}
        )
        assert executed.status_code == 410, executed.text
        assert "线索" in executed.text
