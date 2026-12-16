"""只用内存库，验证成本证据与销售净额的边界。"""
from decimal import Decimal
from types import SimpleNamespace

import pytest
from conftest import make_user
from test_batch7_cost_lifecycle import case, build, USER
from test_shipment_board import board, _seed, row, DAY8, DAY9, NOW

from app.modules.analytics.customer_margin import margin_report
from app.modules.oa.sales_metric import read_sales_metric
from app.modules.oa.source_mapping import MissingEvidence, quote_comparison
from app.modules.quote.model import Quote, QuoteVersion, QuoteItem, QuoteCharge
from app.modules.quote.router import compare_versions
from app.modules.shipment.model import JstFreightBill

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize("cost", ["absent", "partial", "complete"])
async def test_internal_comparison(case, cost):
    db, session, quote, version = case
    item = await build(db, session, version, cost=cost, amount="0")
    db.commit()
    assert bool(item.cost_present_snapshot) == (cost != "absent")
    data = (await compare_versions(quote.id, USER, session))["data"]["versions"][0]
    values = [data[k] for k in ("cost_total", "unit_cost", "avg_cost")]
    assert values == ([0] * 3 if cost == "complete" else [None] * 3)
    assert data["amount_total"] == 100
    for key in ("profit_total", "unit_profit", "margin"):
        assert (data[key] is None) == (cost != "complete")


@pytest.mark.parametrize("missing", [1, 2, None])
async def test_f03e_zero_requires_evidence(board, missing):
    db, session = board
    for model in (Quote, QuoteVersion, QuoteItem, QuoteCharge):
        model.__table__.create(db.get_bind(), checkfirst=True)
    db.add(Quote(id=1, quote_no="Q1", current_version_id=2, owner_id=USER.id, customer_id=1))
    for v in (1, 2):
        db.add(QuoteVersion(id=v, quote_id=1, version_no=v, created_by=USER.id, created_at=NOW))
        db.add(QuoteItem(id=v, quote_version_id=v, sku_id=1, sku_code_snapshot="A",
                         unit_snapshot="件", spec_snapshot="S", cost_present_snapshot=v != missing,
                         cost_complete_snapshot=True, cost_snapshot=0, quantity=2))
    db.commit()
    comparison = (await compare_versions(1, USER, session))["data"]
    delta, = comparison["diffs"]
    assert delta["amount_delta"] == 0
    for key in ("profit_delta", "profit_delta_exact", "margin_delta"):
        if missing:
            assert delta[key] is None
        else:
            assert Decimal(delta[key]) == 0
    args = dict(user=make_user(USER.id, permissions=("quote:view", "price:manage"), data_scope="all"),
                quote_id=1, base_version=1, current_version=2, as_of=NOW, revision=1,
                process_refs={1: "p", 2: "p"})
    if missing:
        with pytest.raises(MissingEvidence):
            await quote_comparison(session, **args)
    else:
        result = await quote_comparison(session, **args)
        assert Decimal(result.base.unit_cost) == Decimal(result.current.unit_cost) == 0


@pytest.mark.parametrize("cost", [None, "0", "10"])
async def test_margin_and_sales_net(board, cost):
    db, session = board
    JstFreightBill.__table__.create(db.get_bind(), checkfirst=True)
    user = SimpleNamespace(data_scope="self", id=8)
    items = row(10)["items"]
    if cost is not None:
        items[0]["cost_price"] = cost
    await _seed(db, session, 10, owner=8, o_id=100, l_id="track", items=items)
    db.add(JstFreightBill(io_id=10, o_id=100, shop_id="1001", tracking="track",
                          amount=5, checked_at=NOW, shipped_on=DAY8.date()))
    db.commit()
    report = await margin_report(session, date_from=DAY8.date(), date_to=DAY8.date(), user=user)
    for key in ("by_customer", "by_owner", "by_shipment"):
        entry, = report[key]
        assert entry["sales"] == 100 and entry["freight"] == 5
        expected = None if cost is None else 2 * int(cost)
        assert entry["cost"] == expected
        assert entry["gross"] == (None if expected is None else 95 - expected)
    metric = await read_sales_metric(
        session, user=user, tenant_id="demo", entity_ref="staff-8", period_start=DAY8.date(),
        period_end=DAY9.date(), rule_version=1, as_of=NOW, result_id="result-1",
        evidence_refs=("fixture-1",))
    assert Decimal(metric.value) == 100
    assert not {"cost", "gross", "net_profit"}.intersection(metric.model_dump())
