"""Keep the source of an existing quote after CRM removes a current requirement."""

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from starlette.requests import Request

from app.core.errors import AppError
from app.modules.customer.model import Customer
from app.modules.opportunity import router as opportunity
from app.modules.opportunity import service as opportunities
from app.modules.opportunity.model import Opportunity, OpportunityItem, OpportunityStage
from app.modules.opportunity.schema import OpportunityItemUpdate, OpportunityItemsBatch
from app.modules.product.model import Product, Sku
from app.modules.quote import router as quote
from app.modules.quote import service as quotes
from app.modules.quote.model import Quote, QuoteItem, QuoteVersion
from app.modules.quote.schema import QuoteItemInput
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
    with pytest.raises(AppError, match="商机需求.*不存在"):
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
