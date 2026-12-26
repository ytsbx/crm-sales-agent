import sys
import pytest
from app.core.audit import AuditLog
from app.modules.order.jst_order_store import JstOrder
from app.modules.order.router import get_jst_order_detail
from app.modules.quote.jst_order_submit import confirmed_order_ids, VERIFIED
from app.modules.quote.router import get_version
from tests.conftest import make_user
from tests.test_quote_sandbox_order import local, source_case, accounts

@pytest.mark.anyio
async def test_quote_to_unshipped_order(local):
    db, session, _ = local
    JstOrder.__table__.create(db.get_bind(), checkfirst=True)
    db.add(AuditLog(business_type="quote", business_id=20, action=VERIFIED, after_data={
        "order_id": "55", "version_id": 20, "customer_id": 1, "shop_id": "123",
        "staff_name": "测试业务员", "so_id": "CRM-Q20-V20", "pay_amount": "32.00",
        "items": [{"sku_id": "QA-1", "name": "测试商品", "qty": 3}],
    }))
    db.commit()
    user = make_user(1, permissions=("quote:view", "order:view"), data_scope="all")
    assert await confirmed_order_ids(session, {20: 19}) == {}
    quote = (await get_version(20, user, session))["data"]
    assert quote["submitted_jst_order_id"] == "55"
    order = (await get_jst_order_detail(55, user, session))["data"]
    assert order["source_quote_id"] == 20 and order["items"][0]["quantity"] == "3"
    assert order["shipments"] == [] and order["amount"] == "32.00"


@pytest.fixture
def cancellable_order(local, monkeypatch):
    from app.modules.quote import jst_order_submit as jst
    from app.modules.shipment.model import JstSalesLink

    db, session, _ = local
    db.add(JstSalesLink(jst_name="测试业务员", user_id=1))
    db.add(AuditLog(business_type="quote", business_id=20, action=VERIFIED, after_data={
        "order_id": "55", "version_id": 20, "customer_id": 1, "shop_id": "123",
        "staff_name": "测试业务员", "so_id": "CRM-Q20-V20", "pay_amount": "32.00",
        "items": [{"sku_id": "QA-1", "name": "测试商品", "qty": 3}],
    }))
    db.commit()
    monkeypatch.setattr(jst.settings, "jst_quote_cancel_enabled", True)
    monkeypatch.setattr(jst.settings, "jst_quote_write_shop_ids", "123")
    return db, session


@pytest.mark.anyio
@pytest.mark.parametrize("user_id,roles,allowed", [
    (1, ("salesperson",), True),
    (2, ("salesperson",), False),
    (2, ("sales_manager",), True),
])
async def test_cancellation_ownership_and_reuse(cancellable_order, monkeypatch, user_id, roles, allowed):
    from unittest.mock import AsyncMock
    from app.core.errors import AppError
    from app.modules.quote import jst_order_submit as jst

    _, session = cancellable_order
    upstream = {"order_id": "55", "online_order_no": "CRM-Q20-V20", "shop_id": "123",
                "status": "WaitPay", "paid_amount": "0"}

    async def read(_):
        return {"items": [upstream.copy()], "has_next": False}

    async def write(path, body):
        assert path == jst.CANCEL and body == [{"shop_id": 123, "so_id": "CRM-Q20-V20"}]
        upstream["status"] = "Cancelled"

    monkeypatch.setattr(jst, "read_page", read)
    sender = AsyncMock(side_effect=write)
    monkeypatch.setattr(jst, "gateway", sender)
    user = make_user(user_id, roles=roles, permissions=("quote:view", "order:view"), data_scope="all")
    if not allowed:
        with pytest.raises(AppError) as error:
            await jst.cancel_order(session, user, 55)
        assert error.value.http_status == 403
        sender.assert_not_called()
        return
    assert (await jst.cancel_order(session, user, 55))["status"] == "Cancelled"
    assert (await jst.cancel_order(session, user, 55))["status"] == "Cancelled"
    sender.assert_awaited_once()
    assert await confirmed_order_ids(session, {20: 20}) == {}
    preview = await jst.preview(session, user, 20, 20)
    assert preview["record"] is None and preview["cancelled_order_id"] == "55"
    assert (await jst.receipt_for_order(session, user, 55))["cancelled"] is True
    assert (await jst.verified_link(session, "CRM-Q20-V20", "123", 55))["version_id"] == 20


@pytest.mark.anyio
@pytest.mark.parametrize("unsafe", [{"paid_amount": "3"}, {"is_split": True}, {"status": "Sent"}, {"is_merge": True}])
async def test_cancellation_rejects_orders_in_progress(cancellable_order, monkeypatch, unsafe):
    from unittest.mock import AsyncMock
    from app.core.errors import AppError
    from app.modules.quote import jst_order_submit as jst

    _, session = cancellable_order
    row = {"order_id": "55", "online_order_no": "CRM-Q20-V20", "shop_id": "123",
           "status": "WaitPay", "paid_amount": "0", **unsafe}
    monkeypatch.setattr(jst, "read_page", AsyncMock(return_value={"items": [row], "has_next": False}))
    sender = AsyncMock()
    monkeypatch.setattr(jst, "gateway", sender)
    user = make_user(1, roles=("salesperson",), permissions=("quote:view", "order:view"), data_scope="all")
    with pytest.raises(AppError):
        await jst.cancel_order(session, user, 55)
    sender.assert_not_called()


@pytest.mark.anyio
async def test_cancelled_order_can_resubmit_same_version(cancellable_order, monkeypatch):
    from app.modules.quote import jst_order_submit as jst
    from app.modules.quote.jst_quote_upload import validate
    from app.core.jsonio import exact_json_dumps
    from datetime import UTC, datetime

    db, session = cancellable_order
    JstOrder.__table__.create(db.get_bind(), checkfirst=True)
    now = datetime.now(UTC)
    db.add(JstOrder(order_id=55, ordered_at=now, synced_at=now, quote_version_id=20, payload={}))
    db.add(AuditLog(business_type="quote", business_id=20, action=jst.CANCELLED,
                    after_data={"order_id": "55", "version_id": 20, "so_id": "CRM-Q20-V20"}))
    db.commit()
    monkeypatch.setattr(jst.settings, "jst_quote_writer_python", sys.executable)
    sent = []

    async def gateway(path, orders):
        assert path == jst.UPLOAD
        validate(exact_json_dumps(orders), {"123"})
        sent.extend(orders)

    async def read(_):
        order = sent[-1]
        return {"has_next": False, "items": [{
            "order_id": "56", "status": "WaitPay", "online_order_no": order["so_id"], "shop_id": "123",
            "shop_buyer_id": order["shop_buyer_id"], "amount": "32", "freight": "2",
            "items": [{"sku": item["sku_id"], "quantity": item["qty"], "price": item["price"]}
                      for item in order["items"]],
        }]}

    monkeypatch.setattr(jst, "gateway", gateway)
    monkeypatch.setattr(jst, "read_page", read)
    user = make_user(1, roles=("salesperson",), permissions=("quote:view", "order:view"), data_scope="all")
    data = await jst.preview(session, user, 20, 20)
    form = jst.ConfirmOrder(shop_id="123", receiver_name="测试", receiver_phone="00000000000",
                            province="浙江", city="金华", district="义乌", address="模拟地址",
                            delivery_method="现付+送货上门", confirm_unpaid=True, fingerprint=data["fingerprint"])
    for _ in range(2):
        assert (await jst.submit(session, user, 20, 20, form))["order_id"] == "56"
    assert [order["so_id"] for order in sent] == ["CRM-72836195"]
    assert await confirmed_order_ids(session, {20: 20}) == {20: "56"}
    assert (await jst.receipt_for_order(session, user, 55))["cancelled"]

@pytest.mark.anyio
async def test_cancelled_order_history_by_version(local):
    from app.modules.quote.jst_order_submit import RESERVED, CANCELLED
    db, session, _ = local
    JstOrder.__table__.create(db.get_bind(), checkfirst=True)
    for version, oid in [(20, "7194562"), (20, "7194992"), (19, "99")]:
        for action in (RESERVED, VERIFIED, CANCELLED, CANCELLED):
            db.add(AuditLog(business_type="quote", business_id=20, action=action, after_data={
                "order_id": oid if action != RESERVED else None, "version_id": version, "so_id": "ref-" + oid}))
    db.commit()
    user = make_user(1, permissions=("quote:view", "order:view"), data_scope="all")
    data = (await get_version(20, user, session))["data"]
    rows = data["cancelled_jst_orders"]
    assert [r["order_id"] for r in rows] == ["7194992", "7194562"]
    assert all(r["submitted_at"] and r["cancelled_at"] for r in rows)
    assert data["cancelled_jst_order_id"] == "7194992"
    assert data["submitted_jst_order_id"] is None


@pytest.mark.anyio
async def test_progress_uses_confirmed_sku_totals_and_current_receipt(cancellable_order):
    from datetime import timedelta
    from app.core.timebase import business_day_start, today_business
    from app.modules.quote.jst_order_submit import order_progress, CANCELLED, RESERVED
    from app.modules.shipment.model import JstShipment, JstShipmentItem
    from app.modules.order.jst_order_store import read_orders
    db, session = cancellable_order
    day = today_business()
    start = business_day_start(day.year, day.month, day.day)
    yesterday = start - timedelta(hours=12)
    db.add(JstOrder(order_id=56, ordered_at=yesterday, synced_at=start, payload={"original_order_id": 55}))
    batches = []
    for n, qty in enumerate([1, 2], 1):
        batch = JstShipment(io_id=n, o_id=56, shop_id="123", io_date=start, status="WaitConfirm")
        batches.append(batch)
        db.add(batch)
        db.flush()
        db.add(JstShipmentItem(shipment_id=batch.id, ioi_id=n, sku_id="QA-1", qty=qty))

    async def progress():
        db.flush()
        return (await order_progress(session, {20: 20}))[20]

    async def listed():
        return (await read_orders(session, None, None, 1, None, owner_ids=None, sort="newest",
                                  shipped_only=True, order_center=True, quote_matched=True))["total"]

    assert await progress() == ("55", "已下单 · 待出库")
    assert await listed() == 0
    batches[0].status = "Confirmed"
    assert await progress() == ("55", "部分出库")
    # 报价进度实时更新，订单中心按首批确认出库日截至昨日。
    assert await listed() == 0
    batches[0].io_date = yesterday
    db.flush()
    assert await listed() == 1
    batches[1].status = "Confirmed"
    assert await progress() == ("55", "已出库")
    assert await listed() == 1
    db.query(JstShipmentItem).filter_by(ioi_id=2).one().sku_id = "OTHER"
    assert await progress() == ("55", "出库数量待核对")
    for batch in batches:
        batch.status = "Cancelled"
    assert await progress() == ("55", "已下单 · 待出库")
    assert await listed() == 0
    for action, oid, state in [(CANCELLED, "55", "订单已取消"), (RESERVED, None, "下单结果待确认"),
                               (VERIFIED, "57", "已下单 · 待出库")]:
        db.add(AuditLog(business_type="quote", business_id=20, action=action,
                        after_data={"version_id": 20, "order_id": oid}))
        assert await progress() == (oid if action == VERIFIED else None, state)


@pytest.mark.anyio
async def test_order_reference_collision_and_exhaustion(local, monkeypatch):
    from app.modules.quote import jst_order_submit as jst
    from app.core.errors import AppError
    db, session, _ = local
    db.add(AuditLog(business_type="quote", business_id=999, action=jst.RESERVED,
                    after_data={"so_id": "CRM-72836195"}))
    db.commit()
    with pytest.raises(AppError, match="唯一线上订单号"):
        await jst.allocate_order_reference(session)
    refs = iter(("CRM-72836195", "CRM-12345678"))
    monkeypatch.setattr(jst, "_new_reference", lambda: next(refs))
    assert await jst.allocate_order_reference(session) == "CRM-12345678"


@pytest.mark.anyio
async def test_order_reference_busy_and_synced_collisions(monkeypatch):
    from app.modules.quote import jst_order_submit as jst
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    import re
    for _ in range(20):
        assert re.fullmatch(r"CRM-[1-9][0-9]{7}", jst._new_reference())
    refs = iter(("CRM-10000000", "CRM-10000001", "CRM-10000002", "CRM-10000003"))
    monkeypatch.setattr(jst, "_new_reference", lambda: next(refs))
    session = SimpleNamespace(get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name="postgresql")),
                              scalar=AsyncMock(side_effect=[False, True, None, 55, True, None, None, 66,
                                                            True, None, None, None]))
    assert await jst.allocate_order_reference(session) == "CRM-10000003"
    assert session.scalar.await_args_list[0].args[1] == {"number": 10000000}
