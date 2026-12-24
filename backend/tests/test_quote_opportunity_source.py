"""Keep the source of an existing quote after CRM removes a current requirement."""

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import text
from starlette.requests import Request

from app.core.errors import AppError
from app.modules.customer import router as customers
from app.modules.customer.model import Customer
from app.modules.customer.schema import CustomerUpdate
from app.modules.inquiry import router as inquiry_router
from app.modules.inquiry.schema import CustomInquiryCreate, CustomInquiryUpdate
from app.modules.opportunity import router as opportunity
from app.modules.opportunity import service as opportunities
from app.modules.opportunity.model import Opportunity, OpportunityItem, OpportunityStage
from app.modules.opportunity.schema import OpportunityItemUpdate, OpportunityItemsBatch
from app.modules.pricing.model import CustomerPriceRule
from app.modules.product.model import Product, Sku
from app.modules.quote import router as quote
from app.modules.quote import service as quotes
from app.modules.quote.model import Quote, QuoteItem, QuoteVersion
from app.modules.quote.schema import QuoteCreate, QuoteItemInput, QuoteVersionUpdate, StockQuoteLine
from tests.conftest import make_user
from tests.test_user_offboarding import accounts  # noqa: F401

ACTOR = make_user(1, roles=("admin",), data_scope="all")
REQUEST = Request({"type": "http", "headers": []})


@pytest.fixture
def source_case(accounts):
    db, session = accounts
    db.add_all([
        Customer(id=1, name="复核客户", owner_id=1),
        Product(id=1, name="复核产品"),
        OpportunityStage(id=1, code="first", name="新询盘"),
    ])
    db.flush()
    db.add_all([
        Opportunity(id=1, customer_id=1, stage_id=1, title="复核商机", owner_id=2),
        Sku(id=1, product_id=1, sku_code="QA-1", name="复核SKU"),
    ])
    db.flush()
    db.add_all([
        OpportunityItem(id=10, opportunity_id=1, sku_id=1, quantity=3, target_price=Decimal("12.3456")),
        OpportunityItem(id=11, opportunity_id=1, sku_id=1, quantity=6),
        Quote(id=20, quote_no="QA-20", customer_id=1, opportunity_id=1, owner_id=1, created_by=1),
    ])
    db.flush()
    db.add(QuoteVersion(id=20, quote_id=20, created_at=datetime.now(UTC), total_amount=Decimal("30")))
    db.flush()
    db.add(QuoteItem(id=20, quote_version_id=20, sku_id=1, opportunity_item_id=10,
                     quantity=3, quoted_price=Decimal("10"), sku_name_snapshot="复核SKU"))
    db.commit()
    return db, session


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["delete", "replace"])
async def test_removal_keeps_quoted_source_out_of_current_items(source_case, mode):
    db, session = source_case
    db.get(Quote, 20).status = "sent"
    db.get(QuoteVersion, 20).sent_at = datetime.now(UTC)
    db.commit()
    if mode == "delete":
        await opportunity.delete_item(10, REQUEST, ACTOR, session)
        assert [row["id"] for row in await opportunities.list_items(session, 1)] == [11]
    else:
        await opportunity.replace_items_batch(1, OpportunityItemsBatch(items=[]), REQUEST, ACTOR, session)
        assert await opportunities.list_items(session, 1) == []
        assert db.get(OpportunityItem, 11) is None
    assert db.get(OpportunityItem, 10).archived_at is not None
    assert 10 not in [row.id for row in await quotes.opportunity_items(session, 1)]
    assert db.get(QuoteVersion, 20).total_amount == Decimal("30")
    with pytest.raises(AppError, match="需求明细不存在"):
        await opportunities.get_visible_item(session, ACTOR, 10)
    result = await quote.get_item_opportunity_source(20, ACTOR, session)
    assert result["data"]["archived"] is True
    assert Decimal(result["data"]["target_price"]) == Decimal("12.3456")
    reader = make_user(1, permissions=("quote:view", "opportunity:view"))
    with pytest.raises(AppError):
        await quote.get_item_opportunity_source(20, reader, session)


@pytest.mark.anyio
@pytest.mark.parametrize("already_missing", [False, True])
async def test_quote_edit_keeps_existing_source_only(source_case, already_missing):
    db, session = source_case
    if already_missing:
        db.delete(db.get(OpportunityItem, 10))
        db.commit()
    else:
        await opportunity.delete_item(10, REQUEST, ACTOR, session)
    item = QuoteItemInput(sku_id=1, opportunity_item_id=10, quantity=3, quoted_price="15")
    await quote.set_items(20, [item], REQUEST, ACTOR, session)
    assert db.query(QuoteItem).filter_by(quote_version_id=20).one().opportunity_item_id == 10
    db.add(QuoteVersion(id=21, quote_id=20, version_no=2, created_at=datetime.now(UTC)))
    db.commit()
    with pytest.raises(AppError, match="商机流程已停用"):
        await quote.set_items(21, [item], REQUEST, ACTOR, session)


@pytest.mark.anyio
async def test_edit_preserves_quoted_requirement_and_updates_current_list(source_case):
    db, session = source_case
    unchanged = await opportunity.update_item(10, OpportunityItemUpdate(quantity=3), REQUEST, ACTOR, session)
    assert unchanged["data"]["id"] == 10
    assert db.get(OpportunityItem, 10).archived_at is None

    changed = await opportunity.update_item(
        10, OpportunityItemUpdate(quantity="99.125", specification="加厚"), REQUEST, ACTOR, session,
    )
    new_id = changed["data"]["id"]
    assert new_id != 10
    assert changed["data"]["quantity_exact"] == "99.125"
    assert Decimal(changed["data"]["target_price_exact"]) == Decimal("12.3456")
    assert [row["id"] for row in await opportunities.list_items(session, 1)] == [11, new_id]
    original = db.get(OpportunityItem, 10)
    assert original.archived_at is not None
    assert original.quantity == Decimal("3")
    assert original.specification is None
    assert db.get(QuoteItem, 20).opportunity_item_id == 10

    result = await opportunity.update_item(
        new_id, OpportunityItemUpdate(target_price=None), REQUEST, ACTOR, session,
    )
    assert result["data"]["id"] == new_id
    assert result["data"]["target_price"] is None
    assert db.get(OpportunityItem, new_id).archived_at is None


@pytest.mark.anyio
@pytest.mark.parametrize("with_stock_line", [False, True])
async def test_create_quote_directly_for_customer_is_idempotent(source_case, with_stock_line):
    db, session = source_case
    db.execute(text("CREATE UNIQUE INDEX test_number_sequence ON number_sequences (rule_code, period_key)"))
    db.add(CustomerPriceRule(customer_id=1, sku_id=1, min_qty=2, agreed_price=Decimal("17.1255")))
    db.commit()
    payload = QuoteCreate(customer_id=1, request_key="quote-direct-customer",
                          stock_line=StockQuoteLine(sku_id=1, quantity=3) if with_stock_line else None)
    created = await quote.create_quote(payload, REQUEST, ACTOR, session)
    replayed = await quote.create_quote(payload, REQUEST, ACTOR, session)

    assert replayed["data"] == created["data"]
    record = db.get(Quote, created["data"]["quote_id"])
    assert (record.customer_id, record.opportunity_id, record.status) == (1, None, "draft")
    version = db.get(QuoteVersion, created["data"]["version_id"])
    assert version.currency == "CNY"
    items = await quotes.version_items(session, version.id)
    if with_stock_line:
        assert [(item.sku_id, item.quantity, item.quoted_price) for item in items] == [(1, 3, Decimal("17.1255"))]
    else:
        assert not items


@pytest.mark.anyio
async def test_customer_freight_confirmation_changes_only_selected_quote_version(source_case):
    db, session = source_case
    quote_id = 20
    terms = "单笔满 5,000 元包邮"
    customer = await customers.update_customer(1, CustomerUpdate(freight_terms=terms), REQUEST, ACTOR, session)
    assert customer["data"]["freight_terms"] == terms

    version = db.get(QuoteVersion, quote_id)
    assert version.delivery_terms is None
    delivery_terms = f"运费约定：{terms}"
    confirmed = await quote.update_version(version.id, QuoteVersionUpdate(delivery_terms=delivery_terms),
                                           REQUEST, ACTOR, session)
    assert confirmed["data"]["delivery_terms"] == delivery_terms
    assert version.total_amount == Decimal("30")

    await customers.update_customer(1, CustomerUpdate(freight_terms=None), REQUEST, ACTOR, session)
    assert db.get(QuoteVersion, version.id).delivery_terms == delivery_terms


@pytest.mark.anyio
async def test_custom_requirement_can_record_and_clear_delivery_date(source_case):
    db, session = source_case
    db.execute(text("CREATE UNIQUE INDEX test_number_sequence ON number_sequences (rule_code, period_key)"))
    payload = CustomInquiryCreate(title="定制外箱", customer_id=1, requested_delivery_date=date(2026, 12, 30))
    created = await inquiry_router.create_inquiry(payload, REQUEST, ACTOR, session)
    row = created["data"]
    assert row["requested_delivery_date"] == "2026-12-30"
    assert row["opportunity_id"] is None
    updated = await inquiry_router.update_inquiry(row["id"], CustomInquiryUpdate(requested_delivery_date=None),
                                                  REQUEST, ACTOR, session)
    assert updated["data"]["requested_delivery_date"] is None


@pytest.mark.anyio
async def test_stock_lines_and_archive(source_case):
    from app.modules.quote.schema import QuoteArchive
    db, session = source_case
    db.execute(text("CREATE UNIQUE INDEX test_number_sequence ON number_sequences (rule_code, period_key)"))
    db.add(Sku(id=2, product_id=1, sku_code="QA-2", name="第二件"))
    db.commit()
    payload = QuoteCreate(customer_id=1, stock_lines=[
        StockQuoteLine(sku_id=1, quantity=3, quoted_price="12.1234"),
        StockQuoteLine(sku_id=2, quantity=2, quoted_price="10")])
    result = (await quote.create_quote(payload, REQUEST, ACTOR, session))["data"]
    items = await quotes.version_items(session, result["version_id"])
    assert [(i.sku_id, i.quoted_price) for i in items] == [(1, Decimal("12.1234")), (2, Decimal("10"))]
    old = db.get(Quote, 20)
    old.status = "declined"
    db.commit()
    ids = [result["quote_id"], 20]
    with pytest.raises(AppError):
        await quote.archive_quotes(QuoteArchive(ids=ids, reason="客户长期未回复"), REQUEST, ACTOR, session)
    new = db.get(Quote, ids[0])
    assert not new.in_archive
    await quote.archive_quotes(QuoteArchive(ids=ids[:1], reason="客户长期未回复"), REQUEST, ACTOR, session)
    assert new.in_archive and new.archive_reason == "客户长期未回复"
    await quote.archive_quotes(QuoteArchive(ids=ids, restore=True), REQUEST, ACTOR, session)
    assert not new.in_archive and not old.in_archive
    assert (old.status, new.status) == ("declined", "draft")


@pytest.mark.anyio
async def test_archive_visibility_and_delete_policy(source_case):
    from app.modules.order.jst_order_store import JstOrder
    from app.modules.quote.schema import QuoteArchive
    db, session = source_case
    row = db.get(Quote, 20)
    row.current_version_id = 20
    db.commit()
    with pytest.raises(AppError):
        await quote.archive_quotes(QuoteArchive(ids=[20], reason="  "), REQUEST, ACTOR, session)
    stranger = make_user(2, permissions=("quote:manage",), data_scope="all")
    with pytest.raises(AppError) as exc:
        await quote.delete_quote(20, REQUEST, stranger, session)
    assert exc.value.http_status == 404  # 其他员工不可见草稿
    await quote.archive_quotes(QuoteArchive(ids=[20], reason="客户觉得价格高"), REQUEST, ACTOR, session)
    async def listing(scope):
        return (await quote.list_quotes(scope=scope, page=1, page_size=20, user=ACTOR, session=session))["data"]["items"]
    assert not await listing("active")
    assert (await listing("history"))[0]["archive_reason"] == "客户觉得价格高"
    with pytest.raises(AppError):
        await quote.delete_quote(20, REQUEST, ACTOR, session)
    await quote.archive_quotes(QuoteArchive(ids=[20], restore=True), REQUEST, ACTOR, session)
    assert len(await listing("active")) == 1
    assert not await listing("history")
    row.status = "approved"
    db.commit()
    with pytest.raises(AppError):
        await quote.delete_quote(20, REQUEST, ACTOR, session)
    row.status = "draft"
    db.add(JstOrder(order_id=7, ordered_at=datetime.now(UTC), synced_at=datetime.now(UTC), payload={}, quote_version_id=20))
    db.commit()
    with pytest.raises(AppError, match="关联订单"):
        await quote.delete_quote(20, REQUEST, ACTOR, session)
    assert row.deleted_at is None


@pytest.mark.anyio
async def test_batch_delete_preserves_protected_quotes_and_is_atomic(source_case):
    from app.modules.quote.schema import QuoteBatchDelete

    db, session = source_case
    db.add_all([
        Quote(id=21, quote_no="QA-21", customer_id=1, owner_id=1, status="accepted"),
        Quote(id=22, quote_no="QA-22", customer_id=1, owner_id=1, status="draft"),
    ])
    db.commit()
    db.add(QuoteVersion(id=22, quote_id=22, created_at=datetime.now(UTC), sent_at=datetime.now(UTC), total_amount=0))
    db.commit()
    actor = make_user(1, roles=("admin",), permissions=("quote:manage",), data_scope="all")
    rows = (await quote.list_quotes(scope="active", page=1, page_size=20, user=actor, session=session))["data"]["items"]
    assert {row["id"]: row["deletable"] for row in rows} == {20: True, 21: False, 22: False}
    for protected in (21, 22):
        with pytest.raises(AppError, match=f"QA-{protected}"):
            await quote.batch_delete_quotes(QuoteBatchDelete(ids=[20, protected]), REQUEST, actor, session)
        assert db.get(Quote, 20).deleted_at is None
    db.add(Quote(id=23, quote_no="QA-23", customer_id=1, owner_id=1, status="draft"))
    db.commit()
    result = await quote.batch_delete_quotes(QuoteBatchDelete(ids=[23, 20, 20]), REQUEST, actor, session)
    assert result["data"]["deleted_count"] == 2
    assert all(db.get(Quote, qid).deleted_at is not None for qid in (20, 23))
    assert all(db.get(Quote, qid).deleted_at is None for qid in (21, 22))


@pytest.mark.anyio
async def test_new_quote_mixed_lines(source_case):
    from app.modules.dingtalk.model import OaInstance
    db, session = source_case
    db.execute(text("CREATE UNIQUE INDEX test_number_sequence ON number_sequences (rule_code, period_key)"))
    row = (await inquiry_router.create_inquiry(
        CustomInquiryCreate(title="定制外箱", customer_id=1), REQUEST, ACTOR, session))["data"]
    lines = [dict(sku_id=1, quantity=3, quoted_price="12"),
             dict(inquiry_id=row["id"], quantity=2, unit_cost="5", quoted_price="10")]
    for distribution, message in [(True, "分销报价"), (False, "当前版本的询价审批通过后才能填写出厂价")]:
        with pytest.raises(AppError, match=message):
            await quote.create_quote(QuoteCreate(customer_id=1, stock_lines=lines,
                                     distribution_pricing=distribution), REQUEST, ACTOR, session)
        await session.rollback()
    db.add(OaInstance(oa_type="inquiry", provider="self_oa", status="approved",
                      inquiry_id=row["id"], inquiry_version=1, instance_id="test-approved",
                      idempotency_key="mixed", created_at=datetime.now(UTC)))
    db.commit()
    from app.modules.inquiry.schema import CustomInquiryUpdate
    await inquiry_router.update_inquiry(row["id"], CustomInquiryUpdate(factory_prices=[
        {"spec":"标准", "price":"4"}, {"spec":"加大", "price":"5"},
    ]), REQUEST, ACTOR, session)
    lines[1]["spec_snapshot"] = "加大"
    result = (await quote.create_quote(QuoteCreate(customer_id=1, stock_lines=lines),
                                       REQUEST, ACTOR, session))["data"]
    items = await quotes.version_items(session, result["version_id"])
    assert (items[1].spec_snapshot, items[1].cost_snapshot) == ("加大", Decimal("5"))
    assert [(i.sku_id, i.inquiry_id, i.quoted_price) for i in items] == [
        (1, None, Decimal("12")), (None, row["id"], Decimal("10"))]
    lines[1].update(spec_snapshot="标准", unit_cost="4")
    await quote.set_items(result["version_id"], [QuoteItemInput(**line) for line in lines],
                          REQUEST, ACTOR, session)
    updated = await quotes.version_items(session, result["version_id"])
    assert (updated[1].spec_snapshot, updated[1].cost_snapshot, updated[1].profit_snapshot) == (
        "标准", Decimal("4"), Decimal("6"))



@pytest.mark.anyio
async def test_archive_deletion_preserves_orders_and_checks_all_attempts(source_case):
    from app.core.audit import AuditLog, write_audit
    from app.modules.order.jst_order_store import JstOrder
    from app.modules.quote.jst_order_submit import RESERVED, VERIFIED, CANCELLED
    from app.modules.quote.schema import QuoteArchive, QuoteBatchDelete

    db, session = source_case
    admin = make_user(1, roles=("admin",), permissions=("quote:manage",), data_scope="all")
    sales = make_user(2, roles=("sales",), permissions=("quote:manage",), data_scope="all")
    row = db.get(Quote, 20)
    row.status, row.archived = "accepted", True
    db.add(Quote(id=21, quote_no="QA-21", customer_id=1, owner_id=1, archived=True))
    order = JstOrder(order_id=7, ordered_at=datetime.now(UTC), synced_at=datetime.now(UTC),
                     payload={"status": "Confirmed"}, quote_version_id=20)
    db.add(order)
    db.commit()
    batch = QuoteBatchDelete(ids=[21, 20])
    async def listing():
        return (await quote.list_quotes(scope="history", page=1, page_size=20, user=admin, session=session))["data"]["items"]

    with pytest.raises(AppError, match="管理员"):
        await quote.delete_archived_quotes(batch, REQUEST, sales, session)
    with pytest.raises(AppError, match="QA-20"):
        await quote.delete_archived_quotes(batch, REQUEST, admin, session)
    assert {r["id"]: r["deletable"] for r in await listing()} == {20: False, 21: True}
    order.payload = {"status": "Cancelled"}
    for ref, event in [("a", RESERVED), ("a", VERIFIED), ("a", CANCELLED), ("b", RESERVED), ("b", CANCELLED)]:
        await write_audit(session, operator_id=1, business_type="quote", business_id=20,
                          action=event, after={"so_id": ref, "order_id": "7" if ref == "a" else "8", "version_id": 20})
        db.commit()
        if ref == "b" and event == RESERVED:
            with pytest.raises(AppError, match="QA-20"):
                await quote.delete_archived_quotes(batch, REQUEST, admin, session)
    assert all(r["deletable"] for r in await listing())
    await quote.delete_archived_quotes(batch, REQUEST, admin, session)
    assert not await listing()
    assert db.query(AuditLog).filter_by(action="archive_delete", operator_id=1).count() == 2
    assert (await quotes.get_visible_quote(session, admin, 20)).status == "accepted"
    assert db.get(JstOrder, 7).quote_version_id == 20
    with pytest.raises(AppError, match="已删除"):
        await quote.archive_quotes(QuoteArchive(ids=[20], restore=True), REQUEST, admin, session)


@pytest.mark.anyio
async def test_quote_type_before_pagination_and_archive_filter(source_case):
    db, session = source_case
    db.get(Quote, 20).current_version_id = 20
    for i in (21, 22, 23):
        db.add(Quote(id=i, quote_no=f"QA-{i}", customer_id=1, owner_id=1, created_by=1,
                     current_version_id=i, archived=i > 21))
        db.flush()
        db.add(QuoteVersion(id=i, quote_id=i, created_at=datetime.now(UTC), total_amount=0,
                            distribution_pricing=i % 2 == 1))
    db.commit()
    actor = make_user(1, roles=("admin",), permissions=("quote:manage",), data_scope="all")

    async def check(scope, kind, expected, keyword="QA"):
        result = (await quote.list_quotes(scope=scope, quote_type=kind, keyword=keyword,
                                         page=1, page_size=1, user=actor, session=session))["data"]
        assert result["total"] == len(expected)
        assert [row["id"] for row in result["items"]] == expected[:1]

    await check("active", "ordinary", [20])
    await check("active", "distribution", [21])
    await check("active", "distribution", [], "QA-20")
    await check("history", None, [23, 22])
    await check("history", "ordinary", [22])
    await check("history", "distribution", [23])
    await check(None, None, [23, 22, 21, 20])
