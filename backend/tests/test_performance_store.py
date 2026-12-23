from datetime import timedelta
from decimal import Decimal

import pytest

from app.modules.analytics import performance_store as store
from app.modules.analytics.performance_snapshot import build
from test_shipment_board import board, _seed, NOW


def test_old_and_new_roots_and_shared_proofs():
    before = {"s:1":["a","o:1"], "s:2":["a","o:2"], "s:3":["a","o:3"],
              "s:4":["a","o:4"], "s:5":["b","o:5"], "o:2":["b","o:1"],
              "e:4":["c","o:4","ref:x"], "e:3":["d","o:3","ref:x"]}
    assert not store.affected(before, before)
    assert store.affected(before, {**before, "o:2":["d","o:3"]}) == {1,2,3,4}
    assert store.affected(before, {k:v for k,v in before.items() if k != "e:4"}) == {3,4}


@pytest.mark.anyio
async def test_restore_reprice_and_cancel(board):
    db, session = board
    a = await _seed(db, session, 1, o_id=1, created="2026-07-01 00:00:00")
    b = await _seed(db, session, 2, o_id=2)
    data = await build(session, NOW)
    keys = {"fees":[], f"s:{a.id}":["a"], f"s:{b.id}":["b"]}
    assert store.unpack(store.pack(data, keys)) == (data, keys)
    assert not store.due(NOW, NOW, data)
    sunday = NOW.replace(day=13, hour=1, minute=19)
    before = sunday - timedelta(seconds=1)
    assert store.reconciliation_window(before) == (sunday - timedelta(weeks=1), sunday)
    assert store.reconciliation_window(sunday) == (sunday, sunday + timedelta(weeks=1))
    assert not store.due(before, NOW, data)
    assert not store.due(before + timedelta(weeks=1), sunday, data)
    assert store.due(sunday + timedelta(weeks=1), sunday, data)
    assert store.reconciliation_window(NOW.replace(year=2027, month=1, day=1))[1] == sunday.replace(
        year=2027, month=1, day=3)
    assert not store.due(before, before - timedelta(hours=1), data)
    assert store.due(sunday, before, data)
    assert store.due(sunday.replace(hour=3), before, data)
    assert not store.due(sunday.replace(hour=8), sunday, data)
    jan = NOW.replace(year=2027, month=1, day=1)
    assert store.due(jan, jan, data)
    a.pay_amount = Decimal("1.2345")
    db.commit()
    changed = await store.reprice(session, data, {a.id}, NOW)
    assert data.net[a.id] == 100 and changed.net[a.id] == Decimal("1.2345")
    assert changed == await build(session, NOW)
    a.status = "Cancelled"
    db.commit()
    assert await store.reprice(session, changed, {a.id}, NOW) == await build(session, NOW)
