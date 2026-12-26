from run import verified_scope


def test_verified_scope_never_infers_replacement_amount():
    batch = set(range(1, 9))
    amounts = {1: 0, 2: 12, 3: 0, 4: 1, 5: 3, 6: 8, 8: 0}
    dues = {1: 0, 2: 12, 3: 1, 5: 3, 6: 9, 7: 0, 8: None}
    assert verified_scope(batch, batch - {5}, dues, amounts, batch - {6}) == {1, 2, 6}


def test_daily_waits_for_writer(tmp_path, monkeypatch):
    from run import RetryQueue
    import pytest
    first = RetryQueue(tmp_path)
    with pytest.raises(BlockingIOError):
        RetryQueue(tmp_path)
    monkeypatch.setattr('run.time.sleep', lambda _: first.close())
    second = RetryQueue(tmp_path, wait_seconds=5)
    second.close()


def test_trace_only_positive_splits(tmp_path, monkeypatch):
    import asyncio
    from datetime import date
    import json
    import run
    import split_recovery

    calls = []
    async def anchors(factory, ids):
        return {k: dict(shop='1', digest='version', io_id=str(k)) for k in ids}

    def scope(ids, *, split):
        assert split and len(ids) <= 20
        return ids - {29}

    def browser(ids, exporter, owner):
        calls.append(len(ids))
        return {oid: 'shared' for oid in ids if oid != 28}

    monkeypatch.setattr(run, "wait_capacity", lambda **kw: None)
    monkeypatch.setattr(run, "split_anchors", anchors)
    monkeypatch.setattr(run, "pending_web_scope", scope)
    monkeypatch.setattr(split_recovery, "web_hints", browser)
    queue = run.RetryQueue(tmp_path, today=date(2026,12,26))
    try:
        ids = set(range(1,30))
        queue.schedule("confirmed", ids)
        assert asyncio.run(run.trace_missing_splits(None, queue, ids, 0)) == (set(),set())
        splits, saved = asyncio.run(run.trace_missing_splits(None, queue, ids, float("inf")))
        assert splits == ids - {29}
        assert saved == ids - {28,29} and calls == [12,8,8]
        assert set(queue.due("confirmed")) == {28,29}
        assert set(queue.data["confirmed"]) == ids
        files = list((tmp_path / "split-references").glob("*.json"))
        assert len(files) == 27
        for f in files:
            assert f.stat().st_mode & 0o777 == 0o600
            assert json.loads(f.read_text()) == dict(oid=int(f.stem), io_id=f.stem, digest='version',
                                                     shop='1', original='shared')
        anchor = dict(shop='1',io_id='1',digest='version')
        assert run.record_split_ref(tmp_path,1,anchor,'shared')
        assert not run.record_split_ref(tmp_path,1,anchor,'new')
        assert not run.record_split_ref(tmp_path,1,anchor,'a,b')
        assert not run.record_split_ref(tmp_path,1,dict(anchor,digest='changed'),'shared')
    finally:
        queue.close()


def test_split_scope_no_outside_result(monkeypatch):
    import run
    import pytest
    import subprocess
    def probe(args, **kw):
        assert args[-3:] == ["--sent-split", "1", "2"]
        return subprocess.CompletedProcess(args, 0, stdout='["1","3"]')
    monkeypatch.setattr(run.subprocess,"run",probe)
    with pytest.raises(ValueError):
        run.pending_web_scope({1,2},split=True)


def test_split_lookup_discards_replaced_or_cancelled_outbound(tmp_path, monkeypatch):
    import asyncio
    from datetime import date
    from unittest.mock import AsyncMock
    import run
    import split_recovery

    old = {k: dict(shop='1', digest='a', io_id=str(k)) for k in (1,2,3)}
    latest = {1: dict(old[1], digest='b'), 2: dict(old[2], io_id='99')}
    monkeypatch.setattr(run, 'split_anchors', AsyncMock(side_effect=[old, latest]))
    monkeypatch.setattr(run, 'pending_web_scope', lambda ids, split: ids)
    monkeypatch.setattr(run, 'wait_capacity', lambda **kw: None)
    monkeypatch.setattr(split_recovery,'web_hints',lambda *args:{k:'S-1' for k in old})
    q = run.RetryQueue(tmp_path, today=date(2026,12,26))
    try:
        q.schedule('confirmed', set(old))
        assert asyncio.run(run.trace_missing_splits(None,q,set(old),float('inf'))) == (set(old),set())
        assert set(q.due('confirmed')) == set(old)
        assert not (tmp_path / 'split-references').exists()
    finally:
        q.close()


def test_supply_case_observations_preserve_precision_and_reject_cross_order():
    import pytest
    from run import case_rows
    row = ['123','55','拒收退货','待确认','1','13.4150']
    result = case_rows([row, ['124','55','补发','已确认','0','0']], {'55','56'})
    assert list(result) == ['55']
    assert result['55'][0]['amount'] == '13.4150'
    assert result['55'][0]['status'] == '待确认'
    assert len(result['55']) == 2
    for bad in ([],[row,row],[row[:-1]], [row[:-1]+['-1']], [row[:-1]+['USD']],
                [['123','57',*row[2:]]], [row,None]):
        with pytest.raises(ValueError):
            case_rows(bad, {'55','56'})


def test_partner_guard(monkeypatch):
    from types import SimpleNamespace as NS
    import run, json, pytest
    ship = NS(o_id=123, shop_id="45", status="Confirmed", raw_digest="x", raw={},
              labels="", drp_co_id_from="67", order_type="普通订单,供销Plus")
    order = NS(order_id=123, online_order_no="8866", payload=dict(order_type=ship.order_type,
        shop_id="45", distributor_id="89", distributor_name="甲公司", is_split=True,
        status="Sent", channel="供销分销", amount="30.2400", paid_amount="30.24"))
    proof = run.partner_candidate(ship, order, "甲公司")
    assert proof and not run.partner_candidate(ship, order, "乙公司")
    for field in ("is_merge","merged_split","payment_conflict","unsupported_currency"):
        order.payload[field]=True
        assert not run.partner_candidate(ship,order,"甲公司")
        del order.payload[field]
    expected = {"123":proof}
    good = ["123","67","甲公司","30.24",["8866"]]
    def fetch(rows):
        monkeypatch.setattr(run.subprocess,"run",lambda *a,**k:NS(stdout=json.dumps(rows)))
        return run.fetch_partners(expected)
    assert fetch([good]) == expected
    for rows in ([], [good,good], [["124",*good[1:]]], [[*good[:3],"30.23",good[4]]], [[*good[:4],["7788"]]], [["123","68",*good[2:]]]):
        with pytest.raises(ValueError):
            fetch(rows)


def test_zero_cost_export_requires_two_explicit_zeros():
    import asyncio
    from decimal import Decimal
    from unittest.mock import AsyncMock, Mock, patch
    from cost_export import eligible_cny_orders
    from app.main import app
    rows = Mock()
    rows.all.return_value = []
    session = AsyncMock()
    session.execute.return_value = rows
    zero = Decimal('0')
    receipts = {1:(zero, zero), 2:(None, zero), 3:(1, zero), 4:(zero, None), 5:(2, 2)}
    expected = {i: (None, None, zero if i != 5 else 2) for i in receipts}
    with patch('app.modules.order.jst_paid.exported_supply_totals', AsyncMock(return_value=receipts)):
        assert asyncio.run(eligible_cny_orders(session, expected)) == {1, 5}
