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
