#!/usr/bin/env python3
"""CRM ↔ MES 本地业务全链路验收（不连线上 CRM/MES，不改 MES 仓库）。

流程：本机内存-SQLite 造一张 CRM 已核实、聚水潭未出库的正式单 →
真实调用 CRM 的 MES 联调接口 → 请求发到本机模拟 MES（校验签名） →
再用 MES 回调格式打 CRM 现有 webhook 路径 → 查询本地状态。

运行：
  cd backend
  ../.venv/bin/python scripts/check_mes_local_flow.py
（实际用主仓 venv 绝对路径即可。）
"""

from __future__ import annotations

import asyncio
import sys
import threading
from datetime import UTC, datetime
from decimal import Decimal
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))
SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

import httpx  # noqa: E402
from sqlalchemy import BigInteger, create_engine, select  # noqa: E402
from sqlalchemy.ext.compiler import compiles  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app.core.audit import AuditLog  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.core.database import get_db  # noqa: E402
from app.core.deps import CurrentUser, get_current_user  # noqa: E402
from app.core.timebase import BUSINESS_TZ  # noqa: E402
from app.main import app  # noqa: E402
from app.modules.customer.model import Customer, CustomerFollower  # noqa: E402
from app.modules.erp.mes_model import MesOrderPlan, MesOrderShare  # noqa: E402
from app.modules.integration.model import ExternalMapping, IntegrationLog  # noqa: E402
from app.modules.order.jst_order_store import JstOrder  # noqa: E402
from app.modules.product.model import Sku  # noqa: E402
from app.modules.quote.model import Quote, QuoteItem, QuoteVersion  # noqa: E402
from app.modules.shipment.model import JstShipment  # noqa: E402
from app.modules.user.model import User  # noqa: E402
from check_mes_interface import KEY, SECRET, STATE, StubHandler  # noqa: E402

JST_ORDER_ID = 7209445
ORDER_NO = "CRM-12345678"
WEBHOOK_SECRET = "local-webhook-secret"


class AsyncSessionShim:
    """把同步 SQLite Session 包成路由能 await 的最小会话替身（只用于本地验收）。"""

    def __init__(self, raw: Session) -> None:
        self._raw = raw

    def get_bind(self):
        return self._raw.get_bind()

    async def execute(self, stmt, *args, **kwargs):
        return self._raw.execute(stmt, *args, **kwargs)

    async def get(self, entity, ident, *args, **kwargs):
        return self._raw.get(entity, ident, *args, **kwargs)

    async def scalar(self, stmt, *args, **kwargs):
        return self._raw.scalar(stmt, *args, **kwargs)

    async def scalars(self, stmt, *args, **kwargs):
        return self._raw.scalars(stmt, *args, **kwargs)

    def add(self, obj) -> None:
        self._raw.add(obj)

    async def flush(self) -> None:
        self._raw.flush()

    async def commit(self) -> None:
        self._raw.commit()

    async def rollback(self) -> None:
        self._raw.rollback()

    async def refresh(self, obj) -> None:
        self._raw.refresh(obj)

    async def delete(self, obj) -> None:
        self._raw.delete(obj)


@compiles(BigInteger, "sqlite")
def _bigint_as_integer(type_, compiler, **kw):
    """SQLite 只对 INTEGER PRIMARY KEY 自增，本地内存库统一把 BIGINT 建为 INTEGER。"""
    return "INTEGER"


def build_engine():
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    for model in (
        Customer,
        CustomerFollower,
        Sku,
        Quote,
        QuoteVersion,
        QuoteItem,
        AuditLog,
        JstOrder,
        JstShipment,
        ExternalMapping,
        IntegrationLog,
        MesOrderPlan,
        MesOrderShare,
        User,
    ):
        model.__table__.create(engine, checkfirst=True)
    return engine


def seed_order(raw: Session) -> None:
    raw.add(Customer(id=7, name="鑫瑞贸易", tax_no="91330782TEST", owner_id=1))
    raw.add(Sku(id=885, product_id=1, sku_code="SKU0010101", name="测试成品", unit="件"))
    raw.add(
        Quote(
            id=100,
            quote_no="Q202612250001",
            customer_id=7,
            owner_id=1,
            status="accepted",
            current_version_id=200,
        )
    )
    raw.add(
        QuoteVersion(
            id=200,
            quote_id=100,
            version_no=1,
            currency="CNY",
            invoice_type="special",
            invoice_tax_rate=Decimal("13"),
            price_includes_tax=True,
            payment_terms="月结30天",
            approval_status="approved",
            created_at=datetime(2026, 12, 25, 9, 0, tzinfo=UTC),
        )
    )
    raw.add(
        QuoteItem(
            id=11,
            quote_version_id=200,
            sku_id=885,
            sku_code_snapshot="SKU0010101",
            sku_name_snapshot="测试成品",
            unit_snapshot="件",
            quantity=Decimal("10"),
            quoted_price=Decimal("119.0000"),
            remark="客户备注",
        )
    )
    raw.add(
        AuditLog(
            id=1,
            business_type="quote",
            business_id=100,
            action="jst_order_submission_verified",
            created_at=datetime(2026, 12, 25, 10, 0, tzinfo=UTC),
            after_data={
                "order_id": str(JST_ORDER_ID),
                "version_id": 200,
                "so_id": ORDER_NO,
                "customer_id": 7,
                "shop_id": "12345",
                "items": [{"sku_id": "SKU0010101", "qty": 10, "price": "119.0000"}],
            },
        )
    )
    raw.add(
        JstOrder(
            order_id=JST_ORDER_ID,
            ordered_at=datetime(2026, 12, 25, 10, 0, tzinfo=BUSINESS_TZ),
            online_order_no=ORDER_NO,
            synced_at=datetime(2026, 12, 25, 10, 1, tzinfo=UTC),
            payload={"status": "WaitConfirm", "is_split": False, "is_merge": False},
        )
    )
    raw.commit()


def make_actor() -> CurrentUser:
    user = SimpleNamespace(
        id=1,
        name="本地验收",
        username="local_check",
        department_id=None,
        initial_password_pending=False,
    )
    return CurrentUser(
        user,
        permissions={"quote:view", "order:view", "order:manage"},
        roles=["admin"],
        data_scope="all",
    )


async def run_flow(port: int) -> list[str]:
    steps: list[str] = []
    engine = build_engine()
    raw = Session(engine)
    seed_order(raw)
    session = AsyncSessionShim(raw)

    settings.mes_base_url = f"http://127.0.0.1:{port}"
    settings.mes_integration_key = KEY
    settings.erp_webhook_secret = WEBHOOK_SECRET

    app.dependency_overrides[get_db] = lambda: session
    app.dependency_overrides[get_current_user] = lambda: make_actor()
    headers = {"X-ERP-Secret": WEBHOOK_SECRET}
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://crm.local"
        ) as client:
            ready = await client.get("/api/v1/integrations/mes/readiness")
            assert ready.status_code == 200, ready.text
            ready_data = ready.json()["data"]
            assert ready_data["configured"] is True and ready_data["webhook_configured"] is True
            assert ready_data["receiving_factory"]
            steps.append("readiness：MES 地址/密钥、回调密钥与接收厂配置均已就绪")

            queue = await client.get("/api/v1/integrations/mes/queue")
            assert queue.status_code == 200, queue.text
            queue_data = queue.json()["data"]
            assert queue_data["total"] == 1
            assert queue_data["items"][0]["queue_status"] == "pending"
            assert queue_data["items"][0]["eligible"] is True
            steps.append("MES 待确认队列：未出库正式单进入待确认，未审批前不会推送")

            detail = await client.get(f"/api/v1/integrations/mes/queue/{JST_ORDER_ID}")
            assert detail.status_code == 200, detail.text
            line = detail.json()["data"]["lines"][0]
            assert line["effective_qty"] == "10.0000"
            assert line["unassigned_qty"] == "10.0000"
            assert line["factory_qty"] == "0.0000"
            steps.append("打开待确认详情：默认全部留在待分配，不自动猜工单归属")

            blocked = await client.post(
                f"/api/v1/integrations/mes/orders/{JST_ORDER_ID}/push", json={}
            )
            assert blocked.status_code == 409, blocked.text
            assert "待确认队列" in blocked.json()["message"] or "审批" in blocked.json()["message"]
            steps.append("未填写份额直接推单：被 409 拒绝，旧直推入口已堵住")

            saved = await client.put(
                f"/api/v1/integrations/mes/queue/{JST_ORDER_ID}",
                json={
                    "promised_date": "2026-12-31",
                    "lines": [{
                        "quote_item_id": 11,
                        "external_qty": "2",
                        "factory_qty": "8",
                        "unassigned_qty": "0",
                        "factory_stock_qty": "3",
                        "factory_production_qty": "5",
                    }],
                },
            )
            assert saved.status_code == 200, saved.text
            saved_data = saved.json()["data"]
            assert saved_data["plan"]["status"] == "pending"
            assert saved_data["summary"]["factory_qty"] == "8.0000"
            assert saved_data["summary"]["factory_production_qty"] == "5.0000"
            steps.append("保存原行份额：外仓 2 + 工厂 8 = 应交 10，工厂内现货 3 + 需生产 5")

            submitted = await client.post(
                f"/api/v1/integrations/mes/queue/{JST_ORDER_ID}/submit"
            )
            assert submitted.status_code == 200, submitted.text
            assert submitted.json()["data"]["plan"]["status"] == "submitted"
            steps.append("提交审批：份额与交期锁定，等待主管审批")

            approved = await client.post(
                f"/api/v1/integrations/mes/queue/{JST_ORDER_ID}/approve"
            )
            assert approved.status_code == 200, approved.text
            approved_data = approved.json()["data"]
            assert approved_data["push"]["pushed"] is True
            assert approved_data["push"]["mes_order_id"] == "mes-0001"
            assert approved_data["detail"]["plan"]["status"] == "pushed"
            post_requests = [r for r in STATE.requests if r["method"] == "POST"]
            assert len(post_requests) == 1
            sent_lines = STATE.mes_orders["mes-0001"]["lines"]
            assert len(sent_lines) == 1 and sent_lines[0]["crm_line_id"] == 11
            assert sent_lines[0]["qty"] == "8.0000"
            steps.append("主管审批并自动推 MES：只发送工厂份额 8 件，不是整单 10 件也不是生产 5 件")

            again = await client.post(
                f"/api/v1/integrations/mes/orders/{JST_ORDER_ID}/push", json={}
            )
            assert again.status_code == 200, again.text
            assert again.json()["data"]["already_pushed"] is True
            post_count = sum(1 for r in STATE.requests if r["method"] == "POST")
            assert post_count == 1
            steps.append("重复点击推单：命中本地映射，不重复向 MES 建单")

            queried = await client.post(
                f"/api/v1/integrations/mes/orders/{JST_ORDER_ID}/query"
            )
            assert queried.status_code == 200, queried.text
            assert queried.json()["data"]["mes_order_id"] == "mes-0001"
            steps.append("按原 CRM 订单号向 MES 查单：成功返回 MES 状态")

            materials = await client.get(
                "/api/v1/integrations/mes/materials", params={"page": 1, "page_size": 10}
            )
            assert materials.status_code == 200, materials.text
            assert materials.json()["data"]["total"] == 1
            steps.append("只读拉取 MES 成品物料：签名与返回解析正常")

            events = [
                ("/api/v1/webhooks/erp/order-status", {
                    "source": "MES", "event_id": "mes-order-evt-1", "order_no": ORDER_NO,
                    "erp_order_id": "mes-0001", "status": "RECEIVED", "remark": "MES 已接单",
                }),
                ("/api/v1/webhooks/erp/order-status", {
                    "source": "MES", "event_id": "mes-order-evt-2", "order_no": ORDER_NO,
                    "erp_order_id": "mes-0001", "status": "CONFIRMED", "remark": "MES 已确认",
                }),
                ("/api/v1/webhooks/erp/order-status", {
                    "source": "MES", "event_id": "mes-order-evt-3", "order_no": ORDER_NO,
                    "erp_order_id": "mes-0001", "status": "IN_PRODUCTION", "remark": "MES 已开工",
                }),
                ("/api/v1/webhooks/erp/shipment-status", {
                    "source": "MES", "event_id": "mes-ship-evt-1", "order_no": ORDER_NO,
                    "erp_order_id": "mes-0001", "status": "PARTIALLY_SHIPPED",
                    "remark": "MES 发运单 SH-1 已发货",
                    "shipment": {
                        "mes_shipment_id": "sh-1", "document_no": "SH-1",
                        "dispatched_at": "2026-12-27T10:00:00+08:00",
                        "carrier_name": "顺丰", "tracking_no": "SF001",
                        "lines": [{"crm_line_id": 11, "qty": "4.0000"}],
                    },
                }),
                ("/api/v1/webhooks/erp/shipment-status", {
                    "source": "MES", "event_id": "mes-ship-evt-2", "order_no": ORDER_NO,
                    "erp_order_id": "mes-0001", "status": "SHIPPED",
                    "remark": "MES 发运单 SH-2 已发货",
                    "shipment": {
                        "mes_shipment_id": "sh-2", "document_no": "SH-2",
                        "dispatched_at": "2026-12-28T10:00:00+08:00",
                        "carrier_name": "顺丰", "tracking_no": "SF002",
                        "lines": [{"crm_line_id": 11, "qty": "4.0000"}],
                    },
                }),
                ("/api/v1/webhooks/erp/order-status", {
                    "source": "MES", "event_id": "mes-order-evt-4", "order_no": ORDER_NO,
                    "erp_order_id": "mes-0001", "status": "DELIVERED", "remark": "MES 已完成交货",
                }),
            ]
            for url, body in events:
                response = await client.post(url, headers=headers, json=body)
                assert response.status_code == 200, response.text
                assert response.json()["result"] == "accepted", response.text
            steps.append("MES 履约回调：订单接收/确认/生产 + 部分发货/全发/交货 6 类事件全部接收")

            duplicate = await client.post(
                "/api/v1/webhooks/erp/shipment-status",
                headers=headers,
                json=events[4][1],
            )
            assert duplicate.status_code == 200
            assert duplicate.json()["result"] == "duplicate"
            steps.append("同一 MES 事件重复回调：返回 duplicate，不重复记账")

            status = await client.get(
                f"/api/v1/integrations/mes/orders/{JST_ORDER_ID}/status"
            )
            assert status.status_code == 200, status.text
            status_data = status.json()["data"]
            assert status_data["mapped"] is True
            assert status_data["order_status"] == "DELIVERED"
            assert status_data["shipment_status"] == "SHIPPED"
            assert status_data["shipped_lines"] == [{"crm_line_id": 11, "qty": "8.0000"}]
            assert len(status_data["events"]) == 6
            steps.append("CRM 本地 MES 状态：已映射、已交货、累计已发 8 件（仅工厂份额）")
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)
        raw.close()

    assert all(item["auth_ok"] for item in STATE.requests)
    steps.append("本机模拟 MES 校验：所有请求的 HMAC 签名全部通过，MES 仓库未被修改")
    return steps


def main() -> int:
    STATE.requests.clear()
    STATE.pushed.clear()
    STATE.mes_orders.clear()
    server = ThreadingHTTPServer(("127.0.0.1", 0), StubHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    try:
        # Settings 里是 SecretStr；脚本里临时包一下，避免污染进程环境。
        from pydantic import SecretStr

        settings.mes_integration_secret = SecretStr(SECRET)
        steps = asyncio.run(run_flow(port))
    finally:
        server.shutdown()
        server.server_close()
    print("本地 CRM ↔ MES 联调验收结果：")
    for index, step in enumerate(steps, 1):
        print(f"  {index}. [通过] {step}")
    print(f"合计 {len(steps)} 项全部通过（仅本机内存库 + 模拟 MES，未访问线上环境）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())