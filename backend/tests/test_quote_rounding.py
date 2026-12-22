from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from app.modules.order.jst_quotes import _discount_check, priced_quantities
from app.modules.quote import service
from app.modules.quote.router import get_version
from tests.conftest import make_user
from tests.test_quote_sandbox_order import local, source_case, accounts, QuoteItem, QuoteVersion  # noqa: F401


@pytest.mark.anyio
async def test_profit_uses_line_revenue(local):
    db, session, _ = local
    version = db.get(QuoteVersion, 20)
    for item in (db.get(QuoteItem, 20), QuoteItem(
        id=21, quote_version_id=20, sku_id=1, sku_code_snapshot="B", sku_name_snapshot="B"
    )):
        item.quoted_price = D("1.005")
        item.quantity = D(1)
        item.cost_complete_snapshot = item.cost_present_snapshot = True
        item.cost_snapshot = D("0.50")
        db.add(item)
    db.flush()
    await service.recalc_version(session, version)
    db.flush()
    user = make_user(1, roles=["admin"], permissions=["price:manage"], data_scope="all")
    detail = await get_version(20, user, session)
    assert version.subtotal_amount == D("2.02")
    assert detail["data"]["version"]["total_profit"] == D("1.02")


@pytest.mark.parametrize("paid,review", [("5.00", False), ("4.98", True)])
@pytest.mark.parametrize("fees", [{}, {"free_amount": "0"}])
def test_discount_keeps_original_rows(paid, review, fees):
    items = [dict(sku="A", quantity=1, price="1.0049") for _ in range(3)]
    priced = priced_quantities((i["sku"], i["quantity"], i["price"]) for i in items)
    version = SimpleNamespace(discount_amount=0, other_charge_amount=0)
    payload = dict(items=items, amount=paid, freight="2", **fees)
    assert _discount_check(payload, version, priced, True) == (None, review)


@pytest.mark.anyio
@pytest.mark.parametrize("price,qty,count,total", [
    ("1.2345", 2000, 1, "2791.97"), ("9.99", 1, 4, "47.15"),
])
async def test_tax_amount_survives_jst_price_rounding(local, price, qty, count, total):
    from app.modules.quote.jst_order_submit import prepare, _matching_lines
    from tests.test_quote_sandbox_order import ACTOR
    db, session, _ = local
    version = db.get(QuoteVersion, 20)
    version.invoice_type = "normal"
    version.invoice_tax_rate = D(13)
    for index in range(count):
        item = db.get(QuoteItem, 20) if not index else QuoteItem(
            id=20+index, quote_version_id=20, sku_id=1, sku_code_snapshot=str(index))
        item.quoted_price = D(price)
        item.quantity = D(qty)
        db.add(item)
    db.flush()
    await service.recalc_version(session, version)
    db.flush()
    _, data = await prepare(session, ACTOR, 20, 20)
    assert data["pay_amount"] == version.total_amount == D(total)
    assert sum(i["amount"] for i in data["items"]) + data["freight"] == D(total)
    rows = [dict(sku=i["sku_id"], quantity=i["qty"], price=i["price"], amount=i["amount"])
            for i in data["items"]]
    assert _matching_lines(data, rows)
    assert _matching_lines(data, rows, grouped=True)
    rows[0]["amount"] += D("0.01")
    assert not _matching_lines(data, rows)
    assert not _matching_lines(data, rows, grouped=True)
    del rows[0]["amount"]
    assert not _matching_lines(data, rows)


def test_expanded_kit_and_split_preserve_tax_cents():
    from app.modules.quote.jst_order_submit import _matching_lines
    receipt = dict(items=[dict(sku_id='KIT', qty=2000, amount='2789.97', price='1.3950')],
                   bundle_parts={'KIT': {'A': 3}})
    parts = [dict(sku='A', bundle='KIT', quantity=6000, price='0.4650', amount='2789.97')]
    assert _matching_lines(receipt, parts)
    assert not _matching_lines(receipt, [dict(parts[0], price='0.4649')])
    assert not _matching_lines(receipt, [dict(parts[0], amount='2789.98')])
    for sku, bundle, qty, price in [('A', 'KIT', 3000, '0.4650'), ('KIT', None, 1000, '1.3950')]:
        rows = [dict(sku=sku, bundle=bundle, quantity=qty, price=price, amount=a)
                for a in ('1394.98', '1394.99')]
        assert _matching_lines(receipt, rows, grouped=True)
        rows[0]['amount'] = '1394.99'
        assert not _matching_lines(receipt, rows, grouped=True)
        del rows[0]['amount']
        assert not _matching_lines(receipt, rows, grouped=True)


def test_opposite_split_errors_do_not_cancel():
    from app.modules.quote.jst_order_submit import _matching_lines
    receipt = dict(items=[dict(sku_id='A', qty=3, amount='30', price='10')])
    rows = [dict(sku='A', quantity=1, price='10', amount='9.99'),
            dict(sku='A', quantity=2, price='10', amount='20.01')]
    assert not _matching_lines(receipt, rows, grouped=True)
