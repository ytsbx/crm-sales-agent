from datetime import UTC, datetime
from types import SimpleNamespace
import pytest
from test_shipment_ledger import ledger, row
from test_jst_receivables import MOMENT

MONTHLY_ACTIVE = datetime(2026, 12, 20, 4, tzinfo=UTC)
from app.modules.payment.jst_exceptions import zero_evidence, refund_evidence, save
from app.modules.payment.jst_receivables import list_order_receivables
from app.modules.shipment.service import upsert_shipment
from app.modules.order.jst_order_store import JstOrder
from app.modules.payment.model import PaymentRecord, ReceivablePlan

free = dict(order_type="补发订单", service_parent_id="998", service_case_id="999", status="Sent",
            is_split=False, online_order_no="123", amount="0", paid_amount=None)
grid = dict(ref="11-123", id="2", refunded=True, monthly=True, sent=True, amount="27.36", paid="27.36")
report = ["11-123","2","0","0","0","0","27.36"]


def test_no_inferred_payments():
    for change in (dict(is_split=True),dict(has_merge_or_payment=True),dict(paid_amount="1"),
                   dict(service_case_id=None),dict(currency="USD"),dict(amount=None)):
        assert not zero_evidence({**free, **change})
    assert not refund_evidence(grid, report[:-1]+["26"])
    assert not refund_evidence(dict(grid,id="3"), report)
    assert not refund_evidence(dict(grid,refunded=False), report)
    assert zero_evidence(dict(order_type="普通订单", online_order_no="S123", status="Sent", amount="0",paid_amount="0"))


@pytest.mark.anyio
async def test_review_status(ledger):
    db, session = ledger
    for model in (JstOrder, PaymentRecord, ReceivablePlan):
        model.__table__.create(session.get_bind(),checkfirst=True)
    await upsert_shipment(session,row(1,o_id=1,so_id="123",order_type="补发订单",pay_amount="0"),now=MOMENT)
    await upsert_shipment(session,row(2,o_id=2,shop_name="拼多多",labels="月结（业务用）",pay_amount=None),now=MOMENT)
    db.commit()
    for k,p in [(1,zero_evidence(free)),(2,refund_evidence(grid,report))]:
        assert await save(session,k,"1001",p)==1
        db.commit()
        assert await save(session,k,"1001",p)==0
    async def load(**kw):
        return await list_order_receivables(session,SimpleNamespace(id=99,data_scope='all'),
            order_no=None,page=1,page_size=10,channel="business",**kw)
    result = (await load())['items']
    assert {v['payment_status'] for v in result} == {'无需付款','已全退'}
    assert all(v['received_amount'] is None for v in result)
    assert (await load(ledger_tab='review'))['total']==0
    assert (await load(ledger_tab='monthly'))['total']==0


def test_export_cooldown_retains_queue(monkeypatch, tmp_path):
    import importlib.util
    from datetime import date
    from pathlib import Path
    folder = Path(__file__).resolve().parents[2] / "ops/jst_paid"
    monkeypatch.syspath_prepend(str(folder))
    spec = importlib.util.spec_from_file_location("paid_exception", folder / "run.py")
    daily = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(daily)
    monkeypatch.setattr(daily.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=1,stderr="同条件导出冷却中"))
    q = daily.RetryQueue(tmp_path / 'retry', today=date.today())
    q.schedule("exceptions", [1])
    q.schedule("cost", [2])
    with pytest.raises(daily.ExportCooldown):
        daily.export_batch([2], cost=True)
    q.close()
    q = daily.RetryQueue(tmp_path / 'retry', today=date.today())
    assert q.due("cost")==[2] and q.due("exceptions")==[1]
    q.close()


@pytest.mark.anyio
async def test_paid_splits_stay_out_of_board_and_dedupe(ledger):
    from app.modules.shipment.service import _verified_split_dues, JstShipment
    db, session = ledger
    JstOrder.__table__.create(session.get_bind(), checkfirst=True)
    for oid in (1,2,3,4):
        parent = oid == 3
        kind = '普通订单,供销Plus' if parent else '补发订单,供销Plus'
        data = dict(shop_id='1001',status='Sent',order_type=kind,is_split=not parent,
                    source_group='a' if oid>2 else 'b',amount='10',paid_amount='10')
        if not parent:
            data.update(split_receipt=str(oid),split_tracking=str(oid))
        if oid<3:
            data.update(service_parent_id='55',service_case_id='789')
        db.add(JstOrder(order_id=oid,ordered_at=MOMENT,synced_at=MOMENT,payload=data))
        await upsert_shipment(session,row(oid,o_id=oid,order_type=kind,labels='收费补发',
            pay_amount='10',l_id=str(oid)),now=MOMENT)
    db.commit()
    async def resolve(flag):
        db.commit()
        slips=db.query(JstShipment).all()
        return await _verified_split_dues(session, slips,{j.order_id:j.payload for j in db.query(JstOrder)},
            {s.o_id:s.id for s in slips},{1,2,3,4},receivables=flag)
    assert await resolve(False)=={}
    assert await resolve(True)=={4:10}
    await save(session,55,'1001',dict(status='Cancelled',group='b',amount='20'),'cancelled_replacement')
    assert await resolve(True)=={1:10,2:10,4:10}
    assert await resolve(False)=={}
    j=db.get(JstOrder,1)
    j.payload=dict(j.payload,split_receipt='2')
    assert await resolve(True)=={4:10}
    j.payload=dict(j.payload,split_receipt='1',split_tracking='4')
    assert 1 not in await resolve(True)


@pytest.mark.anyio
async def test_verified_monthly_split_hides_repeated_payment(ledger):
    db, session = ledger
    for model in (JstOrder, PaymentRecord, ReceivablePlan):
        model.__table__.create(session.get_bind(),checkfirst=True)
    for oid in (1,2):
        p = dict(shop_id='1001', status='Sent', is_split=True, monthly_billing=True,
                 amount='36.5', paid_amount='12998.7', sales_review=dict(ref='monthly'),
                 verified_sales=dict(amount='36.50',members=[1,2]))
        db.add(JstOrder(order_id=oid,ordered_at=MONTHLY_ACTIVE,synced_at=MOMENT,payload=p))
        await upsert_shipment(session,row(oid,o_id=oid,order_type='普通订单,供销Plus',pay_amount='36.5'),now=MOMENT)
    db.commit()
    async def load(**kw):
        return await list_order_receivables(session,SimpleNamespace(id=99,data_scope='all'),
            order_no=None,page=1,page_size=10,channel="distribution",**kw)
    result=(await load())['items']
    assert len(result)==2 and all(v['payment_status']=='未结清' and v['amount']=='36.50'
        and v['received_amount'] is None and v['outstanding_amount'] is None for v in result)
    assert (await load(ledger_tab='review'))['total']==0
    obj=db.get(JstOrder,1)
    saved=obj.payload
    for change in [dict(monthly_billing=False),dict(verified_sales=None),dict(amount='999'),dict(is_merge=True)]:
        obj.payload=dict(saved,**change)
        db.commit()
        assert (await load(ledger_tab='review'))['total']==2
