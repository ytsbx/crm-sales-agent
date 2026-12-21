from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from openpyxl import Workbook

from app.modules.analytics.return_cost import returned_cost
from test_shipment_board import board, NOW


@pytest.fixture
def exporter(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / 'ops/jst_paid'))
    import cost_export
    return cost_export


def items():
    return [dict(sku_id='x', qty=2, sale_amount=40, combine_sku_id='kit', cost_price=4),
            dict(sku_id='y', qty=1, sale_amount=10, combine_sku_id='kit', cost_price=None)]


@pytest.mark.parametrize('fault', ['none', 'partial', 'duplicate', 'wrong_kit', 'defect',
                                    'two_batches', 'wrong_order', 'not_received', 'foreign', 'unknown_cost'])
def test_return_only_complete_kit(fault):
    batch = SimpleNamespace(id=1, o_id=5, status='Confirmed', raw={'items': items()})
    batches = [batch]
    order = dict(items=[dict(sku='kit', quantity=1)])
    lines = [dict(sku='x', received=2, bundle='kit'), dict(sku='y', received=1, bundle='kit')]
    case = dict(goods_status='SELLER_RECEIVED', return_lines=lines)
    costs = {1: Decimal('12')}
    if fault == 'partial':
        lines[0]['received'] = 1
    if fault == 'duplicate':
        lines[1] = lines[0]
    if fault == 'wrong_kit':
        lines[0]['bundle'] = 'another'
    if fault == 'defect':
        lines[0]['defective'] = '1'
    if fault == 'two_batches':
        batches.append(batch)
    if fault == 'wrong_order':
        batch.o_id = 99
    if fault == 'not_received':
        case['goods_status'] = 'PENDING'
    if fault == 'foreign':
        order['currency'] = 'USD'
    if fault == 'unknown_cost':
        costs[1] = None
    before = costs.copy()
    assert returned_cost(batches, [(5, case)], costs, originals={5: order}) == (fault == 'none')
    assert costs == ({1: Decimal(0)} if fault == 'none' else before)


def test_conflicting_return_does_not_apply_first_line():
    ship = SimpleNamespace(id=1, o_id=5, raw={'items':[dict(sku_id='A',qty=1,cost_price=4)]})
    case = dict(goods_status='SELLER_RECEIVED',return_lines=[
        dict(sku='A', received=1),dict(sku='B', received=1)])
    costs = {1: Decimal('4')}
    assert not returned_cost([ship], [(5,case)], costs)
    assert costs == {1: Decimal('4')}


def test_component_export(exporter, tmp_path):
    path = tmp_path / 'cost.xlsx'
    def read(*rows):
        book = Workbook()
        book.active.append(exporter.FIELDS)
        for row in rows:
            book.active.append([5, '1', 50, *row])
        book.save(path)
        return exporter.export_totals(path, {5: (7, 'digest', Decimal(50))},
            [dict(o_id=5, io_id=7, shop_id='1', items=items())], cny_orders={5})
    x = ['', 'x', 2, 40, 4]
    y = ['', 'y', 1, 10, 3]
    assert read(y, x) == {5: Decimal(11)}
    assert not read(x)
    assert not read(x, x, y)
    assert not read(x, ['', 'y', 1, 11, 3])
    assert not read(['', 'kit', 1, 50, 11])
    assert not read(['', 'x', 2, 40, 5], y)
    with pytest.raises(ValueError, match='人民币'):
        read(x, ['USD', *y[1:]])


@pytest.mark.anyio
async def test_receipt_matches_due_only_when_snapshot_missing(board, exporter, monkeypatch):
    from app.modules.order import jst_paid
    from app.modules.order.jst_order_store import JstOrder
    db, session = board
    db.add(JstOrder(order_id=4, ordered_at=NOW, synced_at=NOW,
                    payload=dict(currency='USD', amount=50, unsupported_currency=True)))
    db.commit()
    lookup = AsyncMock(return_value={1: (20, 50), 2: (50, 49), 3: (50, None)})
    monkeypatch.setattr(jst_paid, 'exported_supply_totals', lookup)
    expected = {oid: (oid, 'hash', Decimal(50)) for oid in (1, 2, 3, 4)}
    assert await exporter.eligible_cny_orders(session, expected) == {1}
    lookup.assert_awaited_once_with(session, {1, 2, 3})
