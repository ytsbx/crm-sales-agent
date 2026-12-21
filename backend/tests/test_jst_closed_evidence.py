import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app.modules.order.jst_order_read import parse_page
from app.modules.order.sku_margin import sku_margin
from app.modules.payment.jst_exceptions import save, refund_evidence, zero_evidence
from app.modules.shipment.outbound_cost import fill_missing, needs_cost, reconcile_costs
from app.modules.shipment.service import _board_amounts, upsert_shipment
from app.modules.shipment.model import JstShipment
from scripts import jst_paid_preflight
from test_jst_exception_review import grid, report
from test_shipment_board import board, NOW, _seed
from test_outbound_margin import outbound
from test_supply_retry import daily


@pytest.mark.anyio
async def test_full_refund_once(board):
    db, s = board
    r = await _seed(db, s, 2, o_id=2, shop_name="拼多多", labels="月结（业务用）", pay_amount=None)
    assert r.id not in (await _board_amounts(s, [r]))[0]
    await save(s, 2, "1001", refund_evidence(grid, report))
    db.commit()
    net, _, deductions = await _board_amounts(s, [r])
    assert net == {r.id: 0} and not deductions.get(r.id)
    await _seed(db, s, 3, o_id=2, shop_name="拼多多", labels="月结（业务用）", pay_amount=None)
    assert r.id not in (await _board_amounts(s, [r]))[0]


def parsed(k=1, payment=0, **changes):
    row = dict(o_id=k, so_id="S123", shop_id=1001, type="普通订单", status="Sent",
               pay_amount=0, paid_amount=0,
               pays=[dict(status="Confirmed", amount=payment, is_order_pay=True)])
    row.update(changes)
    return parse_page(dict(code=0, page_index=1, has_next=False, orders=[row]), 1)["items"][0]


@pytest.mark.anyio
async def test_zero_split(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "ops/jst_paid"))
    monkeypatch.setitem(sys.modules, "jst_paid_preflight", jst_paid_preflight)
    from receivable_check import zero_orders
    for bad in (parsed(payment=98), parsed(is_merge=True), parsed(currency="USD"),
                parsed(paid_amount=98), parsed(pays=[dict(amount=0)])):
        assert zero_evidence(bad) is None
    assert zero_evidence(parsed())
    item = parsed(is_split=True)
    for amount in (0, 98):
        parent = parsed(2, status="Split", paid_amount=amount, pays=[])
        sibling = parsed(3, is_split=True, paid_amount=amount, payment=amount)
        for more in (False, True):
            page = dict(items=[parent, sibling, item], has_next=more)
            monkeypatch.setattr(jst_paid_preflight, "read_page", AsyncMock(return_value=page))
            result = await zero_orders({1: item}, {1: ("1001", 0)}, lambda: None)
            assert bool(result) == (amount == 0 and not more)


@pytest.mark.anyio
async def test_closed_free_no_retry(board, daily):
    db, s = board
    from contextlib import asynccontextmanager
    @asynccontextmanager
    async def factory():
        yield s
    await _seed(db, s, 1, o_id=1, so_id="S123", pay_amount="0")
    assert await daily.missing_offline(factory, [1]) == {1}
    await save(s, 1, "1001", zero_evidence(parsed()))
    db.commit()
    assert not await daily.missing_offline(factory, [1])


@pytest.mark.anyio
async def test_zero_cost_recheck(board):
    db, s = board
    await upsert_shipment(s, outbound(1, 0), now=NOW)
    db.commit()
    ship = db.query(JstShipment).one()
    for ref in (outbound(1, None), outbound(2, 0), dict(outbound(1, 0), currency="USD")):
        assert needs_cost(fill_missing(ship.raw, ref, recheck_zero=True))
    changed = outbound(1, 0)
    changed["items"][0]["qty"] = 3
    assert needs_cost(fill_missing(ship.raw, changed, recheck_zero=True))
    await reconcile_costs(s, [outbound(1, 0)])
    db.commit()
    assert needs_cost(ship.raw)
    line = ship.raw["items"][0]
    item = SimpleNamespace(ioi_id=11, sku_id="SKU-1", qty=2, sale_amount=100, line_ok=True)
    legacy = dict(line, _verified_zero_cost=True)
    assert needs_cost(dict(items=[legacy]))
    assert sku_margin(item, {"11": legacy}) == "成本待核实"
    assert sku_margin(item, {"11": legacy}, 0) == "100.0%"
    assert needs_cost(fill_missing(outbound(1, None), ship.raw))
    from app.modules.shipment.outbound_cost import web_totals, verified_web_costs
    expected = await reconcile_costs(s, [outbound(1, 0)])
    proof = verified_web_costs([["1", "95(100-0-5)"]], {1: 100})
    await reconcile_costs(s, [outbound(1, 0)], verified={1: (*expected[1], proof[1])})
    db.commit()
    assert (await web_totals(s, [ship]))[ship.id] == 0
    assert fill_missing(ship.raw, outbound(1, 9), recheck_zero=True)["items"][0]["cost_price"] == 9
    assert fill_missing(outbound(1, 9), outbound(1, 0), recheck_zero=True)["items"][0]["cost_price"] == 9
