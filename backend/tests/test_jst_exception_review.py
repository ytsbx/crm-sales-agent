from types import SimpleNamespace
import pytest
from test_shipment_ledger import ledger, row
from test_jst_receivables import MOMENT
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
