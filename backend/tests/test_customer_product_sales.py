"""客户档案产品销售汇总，使用独立内存 SQLite 和 PostgreSQL 离线 SQL 编译。"""
from decimal import Decimal

import pytest

from app.core.errors import AppError
from app.modules.analytics.router import customer_product_sales_report
from app.modules.customer.model import Customer
from app.modules.order.jst_order_store import JstOrder
from app.modules.product.model import Product, Sku
from app.modules.shipment.service import upsert_shipment
from app.modules.user.model import User
from conftest import follow_customer, make_user
from test_shipment_board import board, row, DAY8, DAY9, NOW

pytestmark = pytest.mark.anyio
VIEW = ("customer:view", "order:view")


@pytest.fixture
def sales(board):
    db, session = board
    for model in (Product, Sku):
        model.__table__.create(db.get_bind(), checkfirst=True)
    db.add_all([Customer(id=71, name="客户甲"), Customer(id=72, name="客户乙"),
                Product(id=10, name="测试产品"),
                Sku(id=11, product_id=10, name="折叠桶", sku_code="SKU-1", source_image_url="bucket.jpg")])
    follow_customer(db, 71, 1)
    db.commit()

    async def add(idx, *, oid=None, payload=None, cid=71, owner=1, **kwargs):
        oid = oid or idx
        if payload is not None:
            db.add(JstOrder(order_id=oid, ordered_at=NOW, synced_at=NOW, payload=payload))
        ship, _ = await upsert_shipment(session, row(idx, o_id=oid, **kwargs), now=NOW)
        ship.customer_id, ship.sales_owner_id = cid, owner
        db.commit()

    async def report(*, user=None, cid=71, start=DAY8, end=DAY8):
        result = await customer_product_sales_report(
            customer_id=cid, date_from=start.date(), date_to=end.date(), session=session,
            user=user or make_user(1, permissions=VIEW, data_scope="all"))
        return result["data"]
    return add, report


async def test_same_product_many_prices_channels_and_split_batches(sales):
    add, report = sales
    await add(1, payload={"items": [{"sku": "SKU-1", "quantity": 4, "price": "50.00"}]})
    await add(2, oid=1)
    await add(3, payload={"items": [{"sku": "SKU-1", "quantity": 1, "price": "50"},
                                    {"sku": "SKU-1", "quantity": 1, "price": "37.1255"}]})
    await add(4, drp_co_id_from="123", payload={"items": [
        {"sku": "SKU-1", "quantity": 2, "price": "35.50"}]})
    await add(5, status="Cancelled")
    await add(6, status="Delete")
    await add(7, cid=72)
    await add(8, order_type="补发订单")
    await add(9, created="2026-12-09 00:00:00")
    data = await report()
    ordinary = data["ordinary"]
    assert not ordinary["incomplete"]
    p, = ordinary["products"]
    assert p["code"] == "SKU-1" and p["qty"] == "6"
    assert p["image"] is None and Decimal(p["amount"]) == Decimal(ordinary["amount"]) == Decimal("287.13")
    assert p["prices"] == [{"price": "50", "qty": "5", "amount": "250.00"},
                            {"price": "37.1255", "qty": "1", "amount": "37.13"}]
    assert Decimal(data["distribution"]["amount"]) == 71
    assert not any(k in str(data) for k in ("order_id", "io_id", "orders", "freight", "gross"))
    with_images = await report(user=make_user(1, permissions=(*VIEW, "product:view")))
    assert with_images["ordinary"]["products"][0]["image"] == "bucket.jpg"


async def test_mixed_skus_gifts_freight_uncertain_amount(sales):
    add, report = sales
    await add(1, freight="10", pay_amount="87", payload={"amount": "87", "items": [
        {"sku": "A", "price": "36", "quantity": 2, "amount": "72.00"},
        {"sku": "B", "price": "5", "quantity": 1, "amount": "5.00"},
        {"sku": "GIFT", "price": "100", "quantity": 1, "gift": True},
    ]}, items=[{"sku_id": "A", "qty": 2}, {"sku_id": "B", "qty": 1}, {"sku_id": "GIFT", "qty": 1}])
    await add(2, status="WaitConfirm", items=[{"sku_id": "A", "qty": 1}])
    await add(3, items=[{"sku_id": "F", "name": "【日发快递费】运费", "qty": 1}])
    await add(4, items=[{"sku_id": "C", "qty": 1}], payload={"items": [
        {"sku": "C", "price": "22", "quantity": 1, "amount": "2.00"}]})
    d = (await report())["ordinary"]
    assert Decimal(d["amount"]) == 77 and d["incomplete"]
    a, b, c = d["products"]
    assert (a["code"], a["qty"], a["pending_qty"], Decimal(a["amount"])) == ("A", "3", "1", 72)
    assert b["code"] == "B" and Decimal(b["amount"]) == 5
    assert c["code"] == "C" and c["amount"] is None and not c["prices"]


async def test_kit_counts_once_and_conflicting_quantity_never_uses_component_prices(sales):
    add, report = sales
    parts = [{"sku_id": code, "qty": 1, "sale_price": 30, "sale_amount": 30} for code in ("A", "B")]
    await add(1, items=parts, pay_amount=60, payload={
        "items": [{"sku": "KIT", "quantity": 1, "price": "60"}],
        "fulfillment_lines": [{"type": "combine", "sku": "KIT", "quantity": 1}]})
    await add(2, items=parts, pay_amount=60, payload={"items": [
        {"sku": "KIT", "quantity": 0, "price": "60"},
        *[{"sku": code, "bundle": "KIT", "quantity": 1, "price": 30} for code in ("A", "B")]]})
    await add(3, items=parts, pay_amount=60, payload={
        "items": [{"sku": "KIT", "quantity": 10, "price": "500"}],
        "fulfillment_lines": [{"type": "combine", "sku": "KIT", "quantity": 1}]})
    await add(4, items=[dict(i, oi_id=10, combine_sku_id="KIT", combine_sku_qty=1) for i in parts],
              payload={"items": [{"sku": "KIT", "quantity": 2, "price": "10", "amount": "20"},
                                 *[{"sku": c, "bundle": "KIT", "quantity": 1} for c in ("A", "B")]]})
    await add(5, items=parts, payload={"items": [
        {"sku": "KIT", "quantity": 2, "price": "60"},
        *[{"sku": c, "bundle": "KIT", "quantity": 1} for c in ("A", "B")]]})
    await add(6, items=[{"sku_id": "KIT", "qty": 1}], payload={
        "items": [{"sku": "KIT", "quantity": 2, "price": "60"}],
        "fulfillment_lines": [{"type": "combine", "sku": "KIT", "quantity": 2}]})
    d = (await report())["ordinary"]
    p, = d["products"]
    assert p["code"] == "KIT" and p["qty"] == "2" and d["incomplete"]
    assert Decimal(p["amount"]) == Decimal(d["amount"]) == 120


async def test_split_uses_only_visible_child_sales_and_never_component_prices(sales):
    add, report = sales
    for idx in (1, 2):
        await add(idx, payload={"is_split": True, "original_order_id": 999,
                                "items": [{"sku": "SKU-1", "quantity": 4, "price": "98"}]})
    await add(3, items=[{"sku_id": code, "qty": 1, "sale_price": 50, "sale_amount": 50,
                         "combine_sku_id": "KIT", "combine_sku_qty": 1, "oi_id": 40}
                        for code in ("A", "B")])
    data = (await report())["ordinary"]
    p, kit = data["products"]
    assert p["code"] == "SKU-1" and p["qty"] == "4" and Decimal(data["amount"]) == 200
    assert kit["code"] == "KIT" and kit["pending_qty"] == "1" and not kit["prices"]
    assert data["incomplete"]


async def test_cross_period_batches_never_repeat_original_amount(sales):
    add, report = sales
    await add(1, payload={"items": [{"sku": "SKU-1", "quantity": 4, "price": "50"}]})
    await add(2, oid=1, created="2026-12-09 09:00:00")
    first = (await report())["ordinary"]
    second = (await report(start=DAY9, end=DAY9))["ordinary"]
    both = (await report(end=DAY9))["ordinary"]
    assert Decimal(first["amount"]) == Decimal(second["amount"]) == 100
    assert Decimal(both["amount"]) == 200


async def test_permission_date_and_incomplete_order_scope(sales):
    add, report = sales
    await add(1, payload={"items": [{"sku": "SKU-1", "quantity": "4", "price": "123"}]})
    await add(2, oid=1, owner=2)
    await add(3, owner=2, items=[{"sku_id": "OTHER", "qty": 1}])
    with pytest.raises(AppError):
        await report(user=make_user(1, permissions=("customer:view",)))
    with pytest.raises(AppError):
        await report(user=make_user(2, permissions=VIEW))
    with pytest.raises(AppError):
        await report(start=DAY9)
    data = await report(user=make_user(1, permissions=VIEW))
    assert Decimal(data["ordinary"]["amount"]) == 100 and "OTHER" not in str(data)
    assert not (await report(start=DAY9, end=DAY9))["ordinary"]["products"]


async def test_department_does_not_use_order_prices_for_mixed_owners(board, sales):
    db, _ = board
    add, report = sales
    db.add_all([User(id=i, name=str(i), username=str(i), password_hash="x", department_id=10)
                for i in (1, 2)])
    await add(1, payload={"items": [{"sku": "SKU-1", "quantity": 4, "price": "242"}]})
    await add(2, oid=1, owner=2)
    user = make_user(1, permissions=VIEW, data_scope="department")
    user.department_id = 10
    data = await report(user=user)
    assert Decimal(data["ordinary"]["amount"]) == 200


@pytest.mark.parametrize("partial", [True, False])
async def test_unsupported_currency_is_rejected_even_across_periods(sales, partial):
    add, report = sales
    await add(1, payload={"unsupported_currency": True})
    if partial:
        await add(2, oid=1, created="2026-12-09 09:00:00")
    with pytest.raises(AppError, match="人民币"):
        await report()


async def test_sales_stream_preserves_split_groups_prices_and_name_priority(sales, monkeypatch):
    from app.modules.analytics import customer_product_sales as sales_report

    monkeypatch.setattr(sales_report, "_BATCH", 2)
    add, report = sales
    # 倒序读原单，90、80 刚好满一批。80 的第二次出库仍须与第一次一起核对原单。
    await add(1, oid=90, payload={"items": [
        {"sku": "SKU-1", "name": "最早名称", "quantity": 2, "price": 50}]})
    await add(2, oid=80, payload={"items": [
        {"sku": "SKU-1", "name": "拆分产品", "quantity": 4, "price": 27}]})
    await add(3, oid=80)
    await add(4, oid=70, payload={"items": [
        {"sku": "SKU-1", "name": "最新名称", "quantity": 2, "price": 50}]})
    await add(5, oid=60, items=[{"sku_id": "SKU-1", "qty": 2}])
    d = (await report(user=make_user(1, permissions=VIEW)))["ordinary"]
    product, = d["products"]
    assert product["name"] == "最新名称"
    assert product["qty"] == "10" and product["pending_qty"] == "2"
    assert product["prices"] == [{"price": "50", "qty": "4", "amount": "200.00"},
                                 {"price": "27", "qty": "4", "amount": "108.00"}]
    assert Decimal(d["amount"]) == 308 and d["incomplete"]


@pytest.mark.parametrize("currency", ["CNY", "USD"])
async def test_sales_cursor_closes_on_success_and_currency_error(board, sales, monkeypatch, currency):
    _, session = board
    add, report = sales
    await add(1, payload={"currency": currency, "items": [{"sku": "SKU-1", "quantity": 2, "price": 50}]})
    closed = []

    class Cursor:
        async def partitions(self, size):
            assert size > 0
            yield self.rows

        async def close(self):
            closed.append(True)

    async def stream(stmt):
        cursor = Cursor()
        cursor.rows = (await session.execute(stmt)).all()
        # 返回出库商品行和币种，不把整张出库快照及收件资料放进汇总查询。
        assert "raw" not in cursor.rows[0]._mapping
        return cursor

    monkeypatch.setattr(session, "stream", stream, raising=False)
    if currency == "CNY":
        assert Decimal((await report())["ordinary"]["amount"]) == 100
    else:
        with pytest.raises(AppError, match="人民币"):
            await report()
    assert closed == [True]


@pytest.mark.parametrize("other_status,expected", [
    ("SentCancelled", 100), ("Cancelled", 246), ("Delete", 246),
])
async def test_owner_check_retains_original_order_visibility_rules(sales, other_status, expected):
    add, report = sales
    # 已发货后取消的批次不计销量，但已知的另一负责人仍阻止读取整单价格。
    await add(1, payload={"items": [{"sku": "SKU-1", "quantity": 2, "price": 123}]})
    await add(2, oid=1, owner=2, status=other_status)
    data = (await report(user=make_user(1, permissions=VIEW)))["ordinary"]
    assert data["products"][0]["qty"] == "2"
    assert Decimal(data["amount"]) == expected


async def test_single_query_limits_order_payload_to_complete_visible_groups(board, sales, monkeypatch):
    from app.modules.analytics import customer_product_sales as service
    from datetime import timedelta

    _, session = board
    add, report = sales
    await add(1, payload={"items": [{"sku": "SKU-1", "quantity": 4, "price": 123}]})
    await add(2, oid=1, cid=72)
    await add(3, payload={"items": [{"sku": "SKU-1", "quantity": 4, "price": 32}]})
    await add(4, oid=3)
    await add(5, payload={"currency": "USD"})
    await add(6)

    async def excluded(_session):
        return {5}

    looked_up = []

    async def lookup(_session, ids):
        looked_up.extend(ids)
        return {}

    monkeypatch.setattr(service, "excluded_orders", excluded)
    monkeypatch.setattr(service, "lookup", lookup)
    stmt = await service._sales_query(session, 71, None, DAY8, DAY8 + timedelta(days=1))
    rows = (await session.execute(stmt)).all()
    # 另一个客户也有出库的原单不带出价格，已标记刷单的外币原单不参与计算。
    assert {r.o_id for r in rows} == {1, 3, 6}
    assert [r.o_id for r in rows if r[-3] is not None] == [3]
    result = await report()
    assert looked_up == [6]
    assert Decimal(result["ordinary"]["amount"]) == 328


async def test_projection_limits_shipments_before_checking_siblings(board, monkeypatch):
    """防止优化器把整份可见清单放在单批次反连接内侧反复扫描。"""
    from datetime import timedelta
    from unittest.mock import AsyncMock
    from sqlalchemy.dialects import postgresql
    from app.modules.analytics import customer_product_sales as service

    _, session = board
    monkeypatch.setattr(service, "excluded_orders", AsyncMock(return_value=set()))
    stmt = await service._sales_query(session, 71, [1], DAY8, DAY8 + timedelta(days=1), projected=True)
    sql = str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
    # 可见范围内先取出库单，再用全表检查同一原单的其他批次。
    assert sql.index("sales_owner_id IN (1)") < sql.index("OFFSET 0") < sql.index("NOT (EXISTS", sql.index("OFFSET 0"))
    assert "EXCEPT" in sql and "UNION ALL" in sql
