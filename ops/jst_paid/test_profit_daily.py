from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock,patch
import pytest
import profit_daily as daily
import profit_compare as pc
from profit_links import link
import supply_profit as sp


def test_link():
    row=dict(order_id='2',online_order_no='a',status='Sent',distributor_id=1,shop_id='7',
             order_type='补发订单,供销Plus',amount='0',paid_amount='0')
    live=dict(row,service_parent_id='1',service_case_id='3')
    assert link(live,row,'a','7','1')==('1','3')
    for fields in [dict(paid_amount='1'),dict(currency='USD'),dict(service_parent_id='2'),
                   dict(shop_id='8'),dict(distributor_id=4),dict(service_case_id=None),
                   dict(is_split=True),dict(online_order_no='wrong')]:
        assert link(dict(live,**fields),row,'a','7','1') is None


def test_freight_only():
    ship=SimpleNamespace(raw=dict(items=[],freight='13',pay_amount='13'),order_type='普通订单')
    line=dict(sku='GSYP',type='no_deliver',qty='1',price='0',amount='0')
    p=dict(verification_lines=[line],status='Sent',amount='13',paid_amount='13',freight='13')
    ship._sample_freight=pc.sample_freight(ship,p)
    assert ship._sample_freight==13
    for fields in [dict(verification_lines=[]),dict(verification_lines=[dict(line,sku='x')]),
                   dict(verification_lines=[line,line]),dict(paid_amount='0'),dict(freight='14')]:
        assert pc.sample_freight(ship,dict(p,**fields)) is None
    report=dict.fromkeys(sp.FIELDS,'0')
    report.update(oid='1',ref='A',type='普通订单',netSales='13',gross='13',freightIncome='13')
    target=(ship,'线下','T',date.today())
    assert pc.live_report(report,target,False)['freightOnly']
    for field in ['freightIncome','shippedQty','refund','salesCost','gross','shippedCost']:
        with pytest.raises(ValueError):
            pc.live_report(dict(report,**{field:'1'}),target,False)


@pytest.mark.anyio
async def test_recover_queue(tmp_path,monkeypatch):
    monkeypatch.setattr(daily,'RETRY_DIR',tmp_path)
    monkeypatch.setattr(daily,'check_capacity',lambda **kw:None)
    monkeypatch.setattr(daily.asyncio,'create_subprocess_exec',AsyncMock())
    monkeypatch.setattr(daily.asyncio,'sleep',AsyncMock())
    monkeypatch.setattr(daily.pb,'close',AsyncMock())
    reader=AsyncMock(side_effect=[TimeoutError(),[],[],[],[]])
    monkeypatch.setattr(daily.pb,'read',reader)
    save=AsyncMock(side_effect=[ValueError(),{'1'},{'2'}])
    monkeypatch.setattr(daily,'store',save)
    targets={i:(1,'a','YT'+i,date(2026,11,1)) for i in ['1','2']}
    assert await daily.process(None,targets,{})==set()
    assert reader.await_count==4
    assert save.await_count==3


def test_split_preserves_requested_tracking_and_never_uses_partial_amounts():
    batch = dict(start='2026-12-01', end='2026-12-02',
                 orders=[dict(oid=str(i), tracking=f'YT{i}') for i in range(1, 5)])
    parts = daily.split(batch, [dict(oid='3', tracking='wrong', netSales='1')])
    assert parts == [dict(batch, orders=batch['orders'][2:3]),
                     dict(batch, orders=batch['orders'][:2]+batch['orders'][3:])]


def test_single_retry_uses_own_date():
    b=dict(orders=[dict(oid='1')],start='2026-12-01',end='2026-12-20')
    t={'1':(1,'shop','YT',date(2026,12,19))}
    retry=daily.retry_window(b,t)
    assert (retry['start'],retry['end'])==('2026-12-18','2026-12-21')
    assert retry['orders']==b['orders']


def test_cost_gap_guard():
    from profit_links import eligible_cost
    line=dict(ioi_id=11,sku_id='T',qty=1)
    raw=dict(status='Confirmed',io_id=8,o_id=7,shop_id='6',items=[line])
    ship=SimpleNamespace(raw=raw)
    live=dict(raw,items=[dict(line,cost_price='30.50')])
    assert eligible_cost(ship,live)
    for change in [dict(qty=2),dict(ioi_id=12),dict(sku_id='Z'),dict(cost_price=0)]:
        assert not eligible_cost(ship,dict(live,items=[dict(live['items'][0],**change)]))
    for change in [dict(status='Cancelled'),dict(o_id=8),dict(io_id=9),dict(shop_id='7'),dict(currency='USD')]:
        assert not eligible_cost(ship,dict(live,**change))
    assert not eligible_cost(SimpleNamespace(raw=live),live)


@pytest.mark.anyio
async def test_checkpoint_keeps_unfinished_only(tmp_path,monkeypatch):
    monkeypatch.setattr(daily,'RETRY_DIR',tmp_path)
    monkeypatch.setattr(daily,'check_capacity',lambda **kw:None)
    monkeypatch.setattr(daily.asyncio,'create_subprocess_exec',AsyncMock())
    monkeypatch.setattr(daily.asyncio,'sleep',AsyncMock())
    monkeypatch.setattr(daily.pb,'close',AsyncMock())
    monkeypatch.setattr(daily.pb,'read',AsyncMock(return_value=[]))
    monkeypatch.setattr(daily,'store',AsyncMock(side_effect=[{'1'},set()]))
    targets={i:(1,'a','YT'+i,date(2026,11,1)) for i in ['1','2']}
    checkpoint=daily.RetryQueue(tmp_path/'daily')
    try:
        checkpoint.schedule('confirmed',[1,2])
        assert await daily.process(None,targets,{},checkpoint=checkpoint)=={'2'}
    finally:
        checkpoint.close()
    second=daily.RetryQueue(tmp_path/'daily')
    try:
        assert second.data['confirmed']==[2]
    finally:
        second.close()


@pytest.mark.anyio
async def test_load_pause_releases_browser_and_retries_same_batch(tmp_path, monkeypatch):
    import fcntl
    from unittest.mock import Mock
    monkeypatch.setattr(daily, 'RETRY_DIR', tmp_path)
    guard = Mock(side_effect=[daily.HighLoad(), None, None])
    monkeypatch.setattr(daily, 'check_capacity', guard)
    spawn, close = AsyncMock(), AsyncMock()
    monkeypatch.setattr(daily.asyncio, 'create_subprocess_exec', spawn)
    monkeypatch.setattr(daily.pb, 'close', close)
    reader = AsyncMock(side_effect=[daily.HighLoad(), []])
    monkeypatch.setattr(daily.pb, 'read', reader)
    store = AsyncMock(return_value={'1'})
    monkeypatch.setattr(daily, 'store', store)
    waits = []

    async def wait(delay):
        assert spawn.await_count == close.await_count
        with (tmp_path/'writer.lock').open('a') as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        waits.append(delay)

    monkeypatch.setattr(daily.asyncio, 'sleep', wait)
    targets = {'1': (1, 'shop', 'YT', date.today())}
    assert await daily.process(None, targets, {}) == set()
    assert waits == [30, 30] and spawn.await_count == close.await_count == 2
    assert reader.await_args_list[0].args[1] == reader.await_args_list[1].args[1]
    store.assert_awaited_once()
    guard.side_effect = RuntimeError('浏览器内存上限未生效')
    with pytest.raises(RuntimeError, match='内存上限'):
        await daily.process(None, targets, {})
    assert spawn.await_count == 2


@pytest.mark.anyio
async def test_missing_order_rechecked_before_next_page(tmp_path, monkeypatch):
    monkeypatch.setattr(daily, 'RETRY_DIR', tmp_path)
    monkeypatch.setattr(daily, 'check_capacity', lambda **kw: None)
    monkeypatch.setattr(daily.asyncio, 'create_subprocess_exec', AsyncMock())
    monkeypatch.setattr(daily.asyncio, 'sleep', AsyncMock())
    monkeypatch.setattr(daily.pb, 'close', AsyncMock())
    seen = []

    async def read(browser, batch):
        ids = [row['oid'] for row in batch['orders']]
        seen.append(ids)
        return [{'oid': oid} for oid in (ids[:-1] if len(seen) == 1 else ids)]

    async def store(factory, items, sample, batch, rows, captured):
        if len(rows) != len(batch['orders']):
            raise ValueError('incomplete')
        return {row['oid'] for row in rows}

    monkeypatch.setattr(daily.pb, 'read', read)
    monkeypatch.setattr(daily, 'store', store)
    targets = {str(i): (1, 'a', f'YT{i}', date(2026, 11, 1)) for i in range(1, 27)}
    assert await daily.process(None, targets, {}) == set()
    assert seen == [list(targets)[:25], ['25'], list(targets)[:24], ['26']]


def test_zero_sample_is_independent_and_preserves_expenses():
    ship=SimpleNamespace(raw=dict(items=[],freight=None,pay_amount='0'),order_type='普通订单')
    line=dict(sku='GSYP',type='no_deliver',qty='40',price='0',amount='0')
    p=dict(verification_lines=[line],status='Sent',amount='0',paid_amount='0',freight=None)
    ship._zero_sample=pc.zero_sample(ship,p)
    assert ship._zero_sample and pc.SAMPLE_KIND != sp.KIND
    for fields in [dict(paid_amount=None),dict(paid_amount='1'),dict(amount='1'),dict(freight='1'),
                   dict(verification_lines=[line,line]),dict(verification_lines=[dict(line,sku='X')]),
                   dict(verification_lines=[dict(line,type='normal')]),dict(payment_conflict=True)]:
        assert not pc.zero_sample(ship,dict(p,**fields))
    target=(ship,'线下','T',date.today())
    report=dict.fromkeys(sp.FIELDS,'0')
    report.update(oid='1',ref='A',type='普通订单',expenses='2.04',operatingProfit='-2.04')
    result=pc.live_report(report,target,False)
    assert result['zeroSample'] and result['expenses']=='2.04' and not result.get('freightOnly')
    with pytest.raises(ValueError):
        pc.live_report(report,target,True)
    for k in ['shippedQty','salesCost','shippedCost','netSales','refund','manualCost','freightIncome']:
        for v in ('1',None):
            with pytest.raises(ValueError):
                pc.live_report(dict(report,**{k:v}),target,False)


def test_internal_id_requires_explicit_no_logistics_and_matching_totals():
    day=date(2026,11,23)
    ship=SimpleNamespace(o_id=301, status='Confirmed',order_type='普通订单',pay_amount=120,
        raw=dict(logistics_company='无需物流',items=[dict(qty=10,cost_price='9',sku_id='A')]))
    p=dict(status='Sent',amount='120')
    assert pc.no_logistics(ship,p)
    for change in [dict(is_split=True),dict(is_merge=True),dict(amount=1),dict(status='Cancelled')]:
        assert not pc.no_logistics(ship,dict(p,**change))
    for change in [dict(logistics_company='顺丰'),dict(l_id='SF123'),dict(items=[])]:
        assert not pc.no_logistics(SimpleNamespace(**dict(vars(ship),raw=dict(ship.raw,**change))),p)
    ship._by_oid=True
    target=(ship,'线下',None,day)
    batch,=pc.lookup_batches({'301':target},{})
    assert batch==dict(byOid=True,start=str(day),end=str(day),orders=[dict(oid='301',offline=True)])
    assert daily.retry_window(batch,{})==batch
    assert pc.evidence_kind(ship)!=sp.KIND
    row=dict.fromkeys(sp.FIELDS,'0')
    row.update(oid='301',ref='Q1',type='普通订单',netSales='120',gross='30',
               salesCost='90',shippedCost='90',shippedQty='10',expenses='4.50',
               operatingProfit='25.50',manualExpense='4.50')
    result=pc.live_report(row,target,False)
    assert result['noLogistics'] and result['manualExpense']=='4.50'
    for key in ['oid','shippedQty','netSales','salesCost','gross','refund','shippedCost','adjustment']:
        with pytest.raises(ValueError):
            pc.live_report(dict(row,**{key:'1'}),target,False)


@pytest.mark.anyio
async def test_completed_with_isolated_mismatch(tmp_path, monkeypatch):
    monkeypatch.setattr(daily,'RETRY_DIR',tmp_path)
    monkeypatch.setattr(daily,'check_capacity',lambda **kw:None)
    monkeypatch.setattr(daily.asyncio,'create_subprocess_exec',AsyncMock())
    monkeypatch.setattr(daily.asyncio,'sleep',AsyncMock())
    monkeypatch.setattr(daily.pb,'close',AsyncMock())
    monkeypatch.setattr(daily.pb,'read',AsyncMock(side_effect=[[{'oid':'1'}],[],[]]))
    monkeypatch.setattr(daily,'store',AsyncMock(side_effect=[{'1'}, ValueError(), ValueError()]))
    targets={i:(1,'a','YT'+i,date(2026,11,1)) for i in ['1','2']}
    deferred=set()
    pending=await daily.process(None,targets,{},deferred=deferred)
    assert pending == deferred == {'2'}
    assert daily.daily_success(2,pending,deferred,False)
    assert not daily.daily_success(1,pending,deferred,False)
    assert not daily.daily_success(2,pending,set(),False)
    assert not daily.daily_success(2,pending,deferred,True)
    assert daily.daily_success(0,set(),set(),False)
    assert '下轮重新核验' in next(tmp_path.glob('profit-failures-*')).read_text()


@pytest.mark.anyio
async def test_all_missing_or_interrupted_still_fails(tmp_path,monkeypatch):
    monkeypatch.setattr(daily,'RETRY_DIR',tmp_path)
    monkeypatch.setattr(daily,'check_capacity',lambda **kw:None)
    monkeypatch.setattr(daily.asyncio,'create_subprocess_exec',AsyncMock())
    monkeypatch.setattr(daily.asyncio,'sleep',AsyncMock())
    monkeypatch.setattr(daily.pb,'close',AsyncMock())
    monkeypatch.setattr(daily,'store',AsyncMock(side_effect=ValueError('返回单号不完整')))
    targets={i:(1,'a','YT'+i,date(2026,11,1)) for i in ['1','2']}
    for reader in (AsyncMock(return_value=[]),AsyncMock(side_effect=TimeoutError())):
        monkeypatch.setattr(daily.pb,'read',reader)
        deferred=set()
        pending=await daily.process(None,targets,{},deferred=deferred)
        assert pending == {'1','2'}
        assert not daily.daily_success(2,pending,deferred,False)
        if reader.side_effect:
            assert not deferred


def test_paid_no_delivery_sample_counts_sales_when_source_matches():
    from datetime import UTC, datetime
    from decimal import Decimal
    from app.modules.analytics.profit_source import checked, paid_sample_sale
    ship=SimpleNamespace(o_id=302, io_id=402, so_id='S123', shop_id='1',
                         io_date=datetime(2026,10,18,3,tzinfo=UTC), status='Confirmed',
                         order_type='普通订单', raw=dict(items=[],pay_amount='80'))
    line=dict(sku='GSYP', type='no_deliver', qty='8', price='10', amount='80')
    order=dict(status='Sent', shop_id='1', amount='80', paid_amount='80',
               verification_lines=[line])
    report=dict.fromkeys(sp.FIELDS,'0')
    report.update(oid=str(ship.o_id), ref=ship.so_id, type='普通订单',
                  netSales='80', gross='80', expenses='12', operatingProfit='68')
    ship._paid_sample=paid_sample_sale(ship,order)
    target=(ship,'线下','YT123',date(2026,10,18))
    payload=dict(pc.live_report(report,target,False),outbound=str(ship.io_id),shipmentDay='2026-10-18')
    result=checked(ship,order,payload)
    assert result and result['net']==Decimal(80) and result['cost']==Decimal(0)
    assert result['operatingProfit']==Decimal(68)
    for invalid in (dict(is_split=True),dict(paid_amount='79'),dict(freight='5'),
                    dict(verification_lines=[dict(line,type='normal')]),dict(status='Cancelled')):
        assert checked(ship,dict(order,**invalid),payload) is None
    for invalid in (dict(ref='S999'),dict(shippedQty='1'),dict(refund='1'),dict(freightIncome='80'),
                    dict(salesCost='12'),dict(operatingProfit='80')):
        assert checked(ship,order,dict(payload,**invalid)) is None
