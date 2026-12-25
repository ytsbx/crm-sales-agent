"""未出库 CRM 核实单快照、聚水潭取消回写与重新下单回归。"""
from datetime import UTC, datetime

import pytest
from sqlalchemy import func, select

from app.core.audit import AuditLog
from app.modules.order import jst_order_sync
from app.modules.order.jst_order_store import JstOrder, import_shipped_orders
from app.modules.order.router import get_jst_order_detail
from app.modules.quote import jst_order_submit as jst
from app.modules.quote.jst_order_submit import cancelled_orders, order_progress, require_unlinked
from app.modules.shipment.model import JstShipment, JstShipmentItem
from tests.conftest import _register_sqlite_bigint_as_integer, make_user
from tests.test_quote_sandbox_order import local, source_case, accounts, ACTOR  # noqa: F401

ORDER_ID = 7209445
SO_ID = "CRM-Q20-V20"
SHOP_ID = "17921617"


def seed_verified(local):
    db, session, _ = local
    _register_sqlite_bigint_as_integer()
    for table in (JstOrder.__table__, JstShipment.__table__, JstShipmentItem.__table__):
        table.create(db.get_bind(), checkfirst=True)
    db.add(AuditLog(
        operator_id=1, business_type="quote", business_id=20, action=jst.VERIFIED,
        after_data={
            "order_id": str(ORDER_ID), "version_id": 20, "customer_id": 1,
            "shop_id": SHOP_ID, "staff_name": "王松（贰一）", "so_id": SO_ID,
            "pay_amount": "5950.00", "freight": "150.00", "jst_status": "WaitConfirm",
            "payment_mode": "quick", "monthly": False, "items": [
                {"sku_id": "K0AXX00010001701", "name": "测试商品", "qty": 1},
            ],
        },
    ))
    db.commit()
    user = make_user(1, roles=("admin",), permissions=("quote:view", "order:view"), data_scope="all")
    return db, session, user


def live_row(status, **extra):
    return {
        "order_id": str(ORDER_ID), "online_order_no": SO_ID, "shop_id": SHOP_ID,
        "shop_name": "线下批发-贰一", "status": status, "order_type": "普通订单",
        "ordered_at": "2026-12-23 10:00:00", "currency": "CNY",
        "pay_amount": "5950.00", "amount": "5950.00", "freight": "150", "labels": "CRM",
        "items": [], **extra,
    }


@pytest.mark.anyio
async def test_unshipped_verified_order_snapshots_and_external_cancel_releases_reorder(local):
    db, session, user = seed_verified(local)

    # 未出库的 CRM 核实单也落快照，报价中心仍显示待出库
    await import_shipped_orders(
        session, [live_row("WaitConfirm", paid_amount="0", paid_at=None)],
        captured_at=datetime(2026, 12, 23, 2, 0, tzinfo=UTC), offline_shop_ids={SHOP_ID},
    )
    await session.flush()
    assert await session.get(JstOrder, ORDER_ID) is not None
    assert await session.scalar(select(func.count(AuditLog.id)).where(
        AuditLog.action == jst.CANCELLED)) == 0
    assert (await order_progress(session, {20: 20}))[20] == (str(ORDER_ID), "已下单 · 待出库")

    # 聚水潭侧取消且已付 5950：同步后自动写取消留痕并带付款证据
    await import_shipped_orders(
        session, [live_row("Cancelled", paid_amount="5950.00", paid_at="2026-12-23 11:35:33")],
        captured_at=datetime(2026, 12, 23, 3, 40, tzinfo=UTC), offline_shop_ids={SHOP_ID},
    )
    await session.flush()
    assert (await session.get(JstOrder, ORDER_ID)).q_status == "Cancelled"
    assert (await order_progress(session, {20: 20}))[20] == (None, "订单已取消")
    cancelled = await session.scalar(select(AuditLog).where(
        AuditLog.action == jst.CANCELLED).order_by(AuditLog.id.desc()))
    assert cancelled is not None and cancelled.source == "SYSTEM"
    assert cancelled.after_data["paid_amount"] == "5950.00"
    assert cancelled.after_data["paid_at"] == "2026-12-23 11:35:33"
    assert cancelled.after_data["source"] == "jst_sync"
    assert (await cancelled_orders(session, 20, 20))[0]["order_id"] == str(ORDER_ID)

    # 订单详情能看到已取消与实付；取消按钮隐藏；原报价可以重新下单
    detail = (await get_jst_order_detail(ORDER_ID, user, session))["data"]
    assert detail["status"] == "Cancelled"
    assert detail["paid_amount"] == "5950.00"
    assert detail["can_cancel"] is False
    await require_unlinked(session, 20, 20)

    # 重复同步幂等，不会重复写取消审计
    await import_shipped_orders(
        session, [live_row("Cancelled", paid_amount="5950.00", paid_at="2026-12-23 11:35:33")],
        captured_at=datetime(2026, 12, 23, 3, 45, tzinfo=UTC), offline_shop_ids={SHOP_ID},
    )
    await session.flush()
    assert await session.scalar(select(func.count(AuditLog.id)).where(
        AuditLog.action == jst.CANCELLED)) == 1


class _SessionContext:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, exc_type, exc, tb):
        if exc_type is None:
            await self.session.commit()
        return False


class _SessionFactory:
    def __init__(self, session):
        self.session = session

    def __call__(self):
        return _SessionContext(self.session)

    def begin(self):
        return _SessionContext(self.session)


@pytest.mark.anyio
async def test_missing_verified_snapshot_is_backfilled_and_cancelled(local, monkeypatch):
    db, session, user = seed_verified(local)
    monkeypatch.setattr(jst_order_sync, "SessionLocal", _SessionFactory(session))
    monkeypatch.setattr(jst_order_sync, "read_page", lambda params: _ready(
        {"items": [live_row("Cancelled", paid_amount="5950.00", paid_at="2026-12-23 11:35:33")],
         "has_next": False}))

    changed = await jst_order_sync._fetch_missing_quote_orders({SHOP_ID})
    assert changed == 1
    assert (await session.get(JstOrder, ORDER_ID)).q_status == "Cancelled"
    assert (await order_progress(session, {20: 20}))[20] == (None, "订单已取消")
    audit = await session.scalar(select(AuditLog).where(AuditLog.action == jst.CANCELLED))
    assert audit.after_data["paid_amount"] == "5950.00"


@pytest.mark.anyio
async def test_external_cancel_reads_snapshot_columns_without_orm_lazy_load(monkeypatch):
    from app.modules.quote import jst_order_submit as q

    class Result:
        def first(self):
            return ("Cancelled", {"paid_amount": "5950.00", "paid_at": "2026-12-23 11:35:33"})

    class Session:
        async def execute(self, stmt):
            return Result()

        async def scalar(self, stmt):
            return None

        async def get(self, *args, **kwargs):
            raise AssertionError("不应通过 ORM 对象触发异步懒加载")

    captured = {}
    async def latest_submission(session, quote_id):
        return q.VERIFIED, {"order_id": str(ORDER_ID)}

    async def cancelled_receipt(session, quote_id, order_id):
        return None

    async def write_audit(session, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(q, "latest_submission", latest_submission)
    monkeypatch.setattr(q, "cancelled_receipt", cancelled_receipt)
    monkeypatch.setattr(q, "write_audit", write_audit)
    receipt = {"quote_id": 20, "order_id": str(ORDER_ID), "version_id": 20, "so_id": SO_ID}
    assert await q.sync_external_cancellation(Session(), receipt, {"status": "Cancelled"}) is True
    assert captured["after"]["status"] == "Cancelled"
    assert captured["after"]["paid_amount"] == "5950.00"
    assert captured["after"]["source"] == "jst_sync"


async def _ready(value):
    return value