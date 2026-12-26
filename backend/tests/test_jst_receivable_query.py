"""按原单分页与出库下钻，包含跨负责人拆单和历史记录更正。"""

from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.modules.order.jst_order_store import JstOrder
from app.modules.payment.jst_receivables import list_order_receivables
from app.modules.shipment.service import list_shipments, upsert_shipment
from test_shipment_ledger import NOW, ledger, row


@pytest.mark.anyio
async def test_center_buyer_hints_are_display_only(ledger):
    from app.core.audit import AuditLog
    from app.modules.customer.model import Customer

    db, session = ledger
    JstOrder.__table__.create(session.get_bind(), checkfirst=True)
    db.add(Customer(id=31, name="已关联客户"))
    for oid in (100, 101, 102, 200, 300, 400, 500):
        payload = dict(amount="200", paid_amount="30", freight="0")
        if oid in (101, 102):
            payload["original_order_id"] = 100
        if oid == 400:
            payload["channel"] = "供销分销"
            db.add(AuditLog(business_type="quote", business_id=5, action="jst_order_submission_verified",
                            after_data={"order_id": "400"}))
        db.add(JstOrder(order_id=oid, ordered_at=NOW, synced_at=NOW, payload=payload))
    recipients = {1: " 陈一 ", 2: "陈一", 3: "陈二", 4: "仓库", 5: "仅收件人", 6: "下游收件人",
                  7: "王师傅 138-0000-1234", 8: "已取消的收件人"}
    for io, oid, buyer in [(1, 101, " 买家甲 "), (2, 102, "买家甲"), (3, 102, "买家乙"),
                           (4, 200, "买家旧名"), (5, 300, "0"), (6, 400, "下游买家"),
                           (7, 500, "13800001234"), (8, 100, "已取消买家")]:
        batch, _ = await upsert_shipment(session, row(
            io, o_id=oid, shop_buyer_id=buyer, receiver_name=recipients[io], receiver_mobile="13800005678",
            status="Cancelled" if io == 8 else "Confirmed"), now=NOW)
        batch.sales_owner_id = 2 if io == 3 else 1
        if oid == 200:
            batch.customer_id = 31
    db.commit()

    async def load(scope="all", *, order_view=False, admin=False, **kwargs):
        user = SimpleNamespace(id=1, data_scope=scope, roles=["admin"] if admin else [],
                               has=lambda code: order_view and code == "order:view")
        result = await list_order_receivables(session, user,
            order_no=None, page=1, page_size=20, channel="center", **kwargs)
        return {item["jst_order_id"]: item for item in result["items"]}

    rows = await load()
    assert rows["100"]["buyer_accounts"] == ["买家甲", "买家乙"]
    assert rows["100"]["customer_name"] is None and rows["100"]["outstanding_amount"] == "170.00"
    assert rows["200"]["customer_name"] == "已关联客户" and not rows["200"]["buyer_accounts"]
    assert not rows["300"]["buyer_accounts"] and not rows["400"]["buyer_accounts"]
    assert rows["500"]["buyer_accounts"] == ["138****1234"]
    assert "receiver_name" not in str(rows) and "下游买家" not in str(rows) and "买家旧名" not in str(rows)
    assert "100" not in await load("self", order_view=True)
    visible = await load(order_view=True)
    assert [(b["outbound_no"], b["buyer_account"], b["receiver_name"]) for b in visible["100"]["batches"]] == [
        ("1", "买家甲", "陈一"), ("2", "买家甲", "陈一"), ("3", "买家乙", "陈二")]
    assert visible["200"]["customer_name"] == "已关联客户"
    assert visible["200"]["batches"][0]["receiver_name"] == "仓库"
    assert visible["300"]["customer_name"] is None and not visible["300"]["buyer_accounts"]
    assert visible["300"]["batches"][0]["receiver_name"] == "仅收件人"
    assert visible["500"]["batches"][0]["receiver_name"] == "王师傅 138****1234"
    assert "下游" not in str(visible) and "已取消" not in str(visible) and "1380000" not in str(visible)
    assert (await load(admin=True))["100"]["batches"] == visible["100"]["batches"]
    assert (await load(order_view=True, outstanding_only=True))["100"] == visible["100"]
    assert (await load(outstanding_only=True))["100"]["buyer_accounts"] == ["买家甲", "买家乙"]


@pytest.mark.anyio
async def test_monthly_buyer_hints_match_detail_without_changing_group(ledger):
    from datetime import UTC, datetime

    db, session = ledger
    JstOrder.__table__.create(session.get_bind(), checkfirst=True)
    when = datetime(2026, 12, 20, 4, tzinfo=UTC)
    db.add(JstOrder(order_id=61, ordered_at=when, synced_at=when,
                    payload=dict(amount="100", paid_amount="0", monthly_billing=True, finance_settled=False)))
    await upsert_shipment(session, row(61, o_id=61, buyer_id="601", shop_buyer_id=" 店铺 138.0000.1234 "), now=when)
    await upsert_shipment(session, row(62, o_id=61, buyer_id="601", shop_buyer_id="store@example.org"), now=when)
    db.commit()

    async def monthly(key=None):
        return await list_order_receivables(session, SimpleNamespace(id=1, data_scope="all"),
            order_no=None, page=1, page_size=20, channel="center", ledger_tab="monthly", group_key=key)

    summary = await monthly()
    assert summary["groups"] == [dict(key="buyer:601", name="店铺 138****1234、s***@example.org",
                                      amount="100.00", count=1)]
    items = (await monthly("buyer:601"))["items"]
    assert len(items) == 1 and items[0]["buyer_accounts"] == ["店铺 138****1234", "s***@example.org"]


@pytest.mark.anyio
async def test_receivable_pages_count_visible_roots_and_reload_history(ledger):
    db, session = ledger
    JstOrder.__table__.create(session.get_bind(), checkfirst=True)
    for oid in (100, 101, 102, 200, 201, 202, 300, 400):
        payload = dict(amount="200", paid_amount="30", freight="0")
        if oid % 100:
            payload["original_order_id"] = oid // 100 * 100
        if oid == 400:
            payload["status"] = "Cancelled"
        db.add(JstOrder(order_id=oid, ordered_at=NOW, synced_at=NOW, payload=payload))
    # 同一出库时间，原单号倒序。200 的两张出库单分属不同业务员。
    for oid in (101, 102, 201, 202, 300, 400):
        batch, _ = await upsert_shipment(session, row(oid, o_id=oid), now=NOW)
        batch.sales_owner_id = 2 if oid == 202 else 1
    db.commit()

    async def load(page=1, number=None, scope="self"):
        return await list_order_receivables(
            session, SimpleNamespace(id=1, data_scope=scope), channel="center",
            order_no=number, page=page, page_size=1,
        )

    first, second, empty = await load(), await load(2), await load(3)
    assert first["total"] == second["total"] == empty["total"] == 2
    assert first["items"][0]["jst_order_id"] == "300"
    assert empty["items"] == []
    assert (await load(number="200"))["total"] == 0
    assert (await load(number="101"))["total"] == 0
    assert (await load(number="100"))["items"] == second["items"]
    item, = second["items"]
    assert (item["jst_order_id"], item["confirmed_batches"], item["outstanding_amount"]) == ("100", 2, "170.00")
    admin = await load(2, scope="all")
    assert admin["total"] == 3
    assert admin["items"][0]["jst_order_id"] == "200"

    root = db.get(JstOrder, 100)
    root.payload = {**root.payload, "paid_amount": "80"}
    await upsert_shipment(session, row(102, o_id=102, status="Cancelled"), now=NOW)
    db.commit()
    revised, = (await load(2))["items"]
    assert (revised["confirmed_batches"], revised["outstanding_amount"]) == (1, "120.00")


@pytest.mark.anyio
async def test_shipment_order_lookup_includes_siblings_and_unmatched_history(ledger):
    db, session = ledger
    JstOrder.__table__.create(session.get_bind(), checkfirst=True)
    for oid in (101, 102):
        db.add(JstOrder(order_id=oid, ordered_at=NOW, synced_at=NOW, payload={"original_order_id": 100}))
    for oid in (101, 102, 300):
        await upsert_shipment(session, row(oid, o_id=oid), now=NOW)
    db.commit()
    # 原单快照缺失，仍可从子单定位全部批次。货值取全部命中行。
    for oid in (100, 101, 102):
        items, total, amount = await list_shipments(session, jst_o_id=oid, page=2, page_size=1)
        assert (total, amount, items[0]["o_id"]) == (2, Decimal("200.00"), 101)
    items, total, amount = await list_shipments(session, jst_o_id=300)
    assert (total, amount, items[0]["o_id"]) == (1, Decimal("100.00"), 300)
