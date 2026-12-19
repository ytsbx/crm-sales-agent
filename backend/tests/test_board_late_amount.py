from decimal import Decimal

import pytest

from app.modules.analytics import performance_snapshot as snap
from app.modules.shipment import service as svc
from test_shipment_board import board, _seed, DAY8, DAY9, NOW


@pytest.mark.anyio
async def test_late_export_and_service_order(board, monkeypatch):
    db, session = board
    missing = await _seed(db, session, 1, o_id=7194597, order_type='供销Plus',
                          created='2026-12-08 10:00:00', pay_amount=None)
    old = await _seed(db, session, 2, o_id=7193515, so_id='S261218090819649',
                      created='2026-12-08 11:00:00', pay_amount='0', items=[])
    assert old.amount_status == svc.AMOUNT_VERIFIED
    old.amount_status = svc.AMOUNT_PENDING
    db.commit()
    data = await snap.build(session, NOW)
    monkeypatch.setattr(snap, '_current', data)
    assert missing.id not in data.net
    async def exported(session, ids):
        return {7194597: (Decimal('97.50'), Decimal('97.50'))}
    monkeypatch.setattr('app.modules.order.jst_paid.exported_supply_totals', exported)
    for _ in range(2):
        await snap.retry_missing(session, data, [missing.id])
    assert data.net[missing.id] == Decimal('97.50')
    result = await svc.daily_board(session, start=DAY8, end=DAY9)
    assert result['items'][0]['counted_review_count'] == 0


@pytest.mark.parametrize('code,due', [('SO123',0),('S123',1),('S123',None),('ABC',0)])
def test_unknown_is_not_zero_service(code,due):
    assert svc.amount_check(dict(so_id=code,pay_amount=due,items=[]))[0] == svc.AMOUNT_PENDING
