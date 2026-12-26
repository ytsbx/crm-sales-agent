"""Only the isolated SQLite board fixture is used here."""
from contextlib import asynccontextmanager
from pathlib import Path
import pytest
from test_shipment_board import board, _seed, ExternalRecord, NOW


@pytest.mark.anyio
async def test_only_confirmed_missing_supply_without_aftersale(board, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "ops/jst_paid"))
    from run import split_anchors
    db, session = board

    @asynccontextmanager
    async def factory():
        yield session

    for io in range(1,9):
        row = await _seed(db, session, io, o_id=min(io,7), so_id=None, pay_amount=None,
                          order_type="普通订单,供销Plus" if io != 5 else "补发订单,供销Plus")
        if io == 4:
            row.raw = dict(row.raw, currency="USD")
        if io == 6:
            row.status = 'WaitConfirm'
    for oid, kind in ((2,"order_after_sale"),(3,"supply_order_paid_export")):
        db.add(ExternalRecord(system_type="jushuitan", object_type=kind, order_key=str(oid),
               external_id=str(oid), dedupe_key=str(oid), raw_digest="d", first_seen_at=NOW,
               last_seen_at=NOW))
    db.commit()
    assert set(await split_anchors(factory, range(1,9))) == {1}


@pytest.mark.anyio
async def test_case_review_only_queries_pending_and_retries_missing(board, monkeypatch, tmp_path):
    import json
    from datetime import timedelta
    from app.modules.analytics.performance_store import Store, pack
    from app.modules.analytics.performance_snapshot import Snapshot
    from app.core import timebase
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "ops/jst_paid"))
    import run
    db, session = board
    Store.__table__.create(db.get_bind(), checkfirst=True)
    monkeypatch.setattr(timebase, 'today_business', lambda: NOW.date())
    identity = {}
    for oid in (11,12,13,14):
        row = await _seed(db, session, oid, o_id=oid, order_type='普通订单,供销Plus')
        row.labels = '发货后售后' if oid != 14 else ''
        identity[row.id] = (oid,'2026-12-08','CNY')
    snap = Snapshot(NOW-timedelta(days=2),NOW,NOW,identity,{list(identity)[2]:1},{},{})
    db.add(Store(id=1, payload=pack(snap, {"fees":[], **{f"s:{k}":[] for k in identity}}), updated_at=NOW, verified_at=NOW))
    db.flush()

    @asynccontextmanager
    async def factory():
        yield session

    calls = []
    def fetch(ids):
        calls.append(ids)
        return {ids[0]:[dict(status='待确认')]}
    monkeypatch.setattr(run,'fetch_cases',fetch)
    monkeypatch.setattr(run,'wait_capacity',lambda **k:None)
    for expected in (1,0,0):
        assert await run.review_cases(factory,float('inf'),folder=tmp_path)==expected
    assert calls==[['11','12'],['12']]
    record=json.loads((tmp_path/'supply-case-review.json').read_text())
    assert set(record)=={'11','12'}
