"""Real functions + real SQL: allocation authority, consumers, manual intent and accounting."""
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from sqlalchemy import select
from unittest.mock import AsyncMock
import pytest
from sqlalchemy.orm import Session
from starlette.requests import Request
from conftest import make_engine, make_user, SyncSessionAsAsync
from app.core.audit import AuditLog
from app.core.errors import AppError
from app.core.timebase import business_day_start, today_business
from app.modules.customer.model import Customer
from app.modules.order.model import SalesOrder, OrderMilestone, OrderShipmentBatch
from app.modules.order.schema import ShipmentBatchShip
from app.modules.returns.model import SalesReturn
from app.modules.sample.model import SampleRequest, SampleShipment
from app.modules.order import milestones
from app.modules.payment.model import ReceivablePlan, PaymentRecord, PaymentAllocation
from app.modules.payment import service as svc, router
from app.modules.payment.schema import PaymentAllocationUpdate, ReceivableUpdate
from app.modules.quote.model import Quote, QuoteVersion
from app.modules.approval.model import ApprovalInstance
from app.modules.approval import rules_engine
from app.modules.agent import insights, tools
from app.modules.analytics import service as analytics
from app.modules.settings import service as settings_service
from app.modules.settings.model import SystemSetting
from app.modules.task.model import Task
from app.modules.integration.model import ExternalRecord
from app.modules.order.jst_order_store import JstOrder
from app.modules.shipment.model import JstShipment, JstShipmentItem
from app.modules.followup.model import FollowUp
from app.modules.file.model import FileRecord

NOW=datetime.now(UTC)
REQ=Request({'type':'http','headers':[],'client':('127.0.0.1',1)})
USER=make_user(1,data_scope='all',permissions=('payment:view','payment:manage'))
class AsyncSession(SyncSessionAsAsync):
    async def delete(self,obj): self._session.delete(obj)
    async def refresh(self, obj, **kwargs): self._session.refresh(obj, **kwargs)

@pytest.fixture
def case():
    engine=make_engine()
    for model in (ExternalRecord,JstOrder,JstShipment,JstShipmentItem,OrderShipmentBatch,AuditLog,ApprovalInstance,SystemSetting,Task,FollowUp,FileRecord):
        model.__table__.create(engine,checkfirst=True)
    with engine.connect() as conn:
        conn.connection.create_function('timezone',2,lambda tz,val: val)
        conn.connection.create_function('to_char',2,lambda val,fmt: val[:7] if val else None)
    with Session(engine,expire_on_commit=False) as raw:
        raw.add(Customer(id=1,name='隔离客户',owner_id=1))
        raw.add(SalesOrder(id=1,customer_id=1,owner_id=1,order_no='B12',total_amount=D(200)))
        raw.add_all([ReceivablePlan(id=i,order_id=1,plan_name=f'第{i}期',due_date=today_business()-timedelta(days=2),amount=D(100),status='pending',created_at=NOW) for i in (1,2)])
        q=Quote(id=1,quote_no='B12Q',customer_id=1,owner_id=1)
        v=QuoteVersion(id=1,quote_id=1,version_no=1,created_at=NOW,total_amount=D(100),currency='CNY')
        raw.add_all([q,v]);raw.commit()
        yield raw,AsyncSession(raw),q,v
    engine.dispose()

def receipt(raw,amount='200',mode='legacy',status='confirmed',plan_id=1):
    row=PaymentRecord(order_id=1,receivable_plan_id=plan_id,received_date=today_business(),received_amount=D(amount),status=status,allocation_mode=mode,created_at=NOW)
    raw.add(row);raw.flush();return row
async def allocate(raw,s,row):
    await svc.allocate_payment(s,row,operator_id=1)
    for pid in (1,2): await svc.recalc_plan(s,raw.get(ReceivablePlan,pid))
    raw.commit()
async def change(s,payment,allocations):
    return await router.update_payment_allocations(payment.id,PaymentAllocationUpdate(allocations=allocations,reason='财务核实后调整'),REQ,USER,s)


@pytest.mark.anyio
async def test_postponing_auto_overdue_clears_it_but_manual_mark_is_preserved(case):
    raw, session, _, _ = case
    today = today_business()
    await svc.refresh_overdue_plans(session)
    auto_plan, manual_plan = (raw.get(ReceivablePlan, i) for i in (1, 2))
    assert auto_plan.status == manual_plan.status == "overdue"
    await router.mark_overdue(manual_plan.id, REQ, USER, session)
    for plan in (auto_plan, manual_plan):
        await router.update_receivable(plan.id, ReceivableUpdate(due_date=today + timedelta(days=30)), REQ, USER, session)
    assert auto_plan.status == "pending"
    assert manual_plan.status == "overdue"

    payment = receipt(raw, "200", plan_id=manual_plan.id)
    await allocate(raw, session, payment)
    assert manual_plan.status == "paid"
    assert await session.scalar(select(svc.manual_overdue_action(manual_plan.id))) == "clear_manual_overdue"


@pytest.mark.anyio
async def test_refresh_clears_legacy_future_overdue_only_without_manual_evidence(case):
    raw, session, _, _ = case
    await svc.refresh_overdue_plans(session)
    auto_plan, manual_plan = (raw.get(ReceivablePlan, i) for i in (1, 2))
    await router.mark_overdue(manual_plan.id, REQ, USER, session)
    auto_plan.due_date = manual_plan.due_date = today_business() + timedelta(days=10)
    raw.commit()
    assert await svc.refresh_overdue_plans(session) == 1
    assert (auto_plan.status, manual_plan.status) == ("pending", "overdue")


@pytest.mark.anyio
@pytest.mark.parametrize("baseline", [None, "import", "older_followup"])
async def test_delete_customer_followup_restores_evidence_or_marks_unknown(case, baseline):
    from app.core.audit import write_audit
    from app.modules.followup import router as followup_router

    raw, session, _, _ = case
    imported = NOW - timedelta(days=80)
    customer = raw.get(Customer, 1)
    customer.last_followup_at = NOW
    raw.add_all([
        FollowUp(id=5, customer_id=1, owner_id=1, content="人工跟进", created_at=NOW),
        FollowUp(id=6, customer_id=1, owner_id=1, content="系统留痕", followup_type="系统", created_at=NOW),
    ])
    if baseline == "import":
        await write_audit(
            session, operator_id=1, action="import", business_type="customer", business_id=1,
            after={"last_followup_at": imported},
        )
    elif baseline == "older_followup":
        raw.add(FollowUp(id=7, customer_id=1, owner_id=1, content="更早的跟进", created_at=imported))
    raw.commit()
    await followup_router.delete_followup(5, REQ, USER, session)
    assert raw.get(FollowUp, 5) is None
    assert customer.last_followup_at == (imported if baseline else None)
    assert customer.last_contact_unknown is (baseline is None)

@pytest.mark.anyio
async def test_complete_allocation_all_consumers(case):
    raw,s,q,v=case;p=receipt(raw);await allocate(raw,s,p)
    assert await svc.confirmed_amounts(s,[1,2])=={1:D(100),2:D(100)}
    context=await rules_engine.build_context(s,quote=q,version=v,items=[])
    assert not context['customer_has_overdue']
    assert (await tools.get_receivables_summary(tools.ToolContext(s,USER,1),1))['overdue_count']==0
    assert (await insights.receivable_risk(s,USER,order_id=1))['summary']['overdue_count']==0
    assert (await svc.order_finance_summary(s,1))['overdue_count']==0
    assert (await analytics.receivable_stats(s,USER))['overdue_count']==0
    assert (await analytics.payment_stats(s,USER))['overdue_amount']==0
    dash=await analytics.dashboard_summary(s,USER)
    assert dash['pending_receivable_amount']==0 and dash['pending_unverified']==0
    assert await settings_service.confirmed_not_paid_count(s)==0
    overdue=await router.list_receivables('overdue',1,1,20,USER,s)
    assert overdue['data']['total']==0

@pytest.mark.anyio
@pytest.mark.parametrize("scope", ["self", "all"])
async def test_workbench_counts_only_my_active_tasks_and_refreshes_after_completion(case, scope):
    from app.modules.analytics.router import dashboard_summary

    raw, session, _, _ = case
    user = make_user(1, data_scope=scope, permissions=("customer:view", "task:view"))
    past = NOW - timedelta(days=1)
    overdue = Task(title="逾期", owner_id=1, due_at=past, status="doing")
    raw.add_all([
        overdue, Task(title="无期限", owner_id=1),
        Task(title="未来周计划", owner_id=1, source_business_type="sales_week_plan",
             due_at=NOW + timedelta(days=5)),
        Task(title="同事", owner_id=2, due_at=past),
        Task(title="已完成", owner_id=1, status="done", due_at=past),
        Task(title="已取消", owner_id=1, status="cancelled", due_at=past),
        Task(title="未指派", due_at=past),
    ])
    raw.commit()

    async def counts():
        data = (await dashboard_summary(user=user, session=session, personal_tasks_only=True))["data"]
        assert "todo_count" not in data and "overdue_task_count" not in data
        return data["my_todo_count"], data["my_overdue_task_count"]

    assert await counts() == (3, 1)
    legacy = await analytics.dashboard_summary(session, user)
    # 旧全范围统计未指派的逾期任务，但待办只统计有负责人的任务。
    assert (legacy["todo_count"], legacy["overdue_task_count"]) == ((4, 3) if scope == "all" else (3, 1))
    overdue.status = "done"
    raw.commit()
    assert await counts() == (2, 0)


@pytest.mark.anyio
async def test_workbench_task_counts_follow_task_permission(case):
    from app.modules.pricing.model import PricePermission
    from app.modules.user.model import Role

    raw, session, _, _ = case
    for model in (Role, PricePermission):
        model.__table__.create(raw.bind, checkfirst=True)
    raw.add(Task(title="本人任务", owner_id=1))
    raw.commit()
    user = make_user(1, data_scope="all", permissions=("customer:view",))
    data = await analytics.dashboard_summary(session, user, personal_tasks_only=True)
    assert {"my_todo_count", "my_overdue_task_count", "todo_count", "overdue_task_count"}.isdisjoint(data)
    admin = make_user(1, data_scope="all", roles=("admin",))
    data = await analytics.dashboard_summary(session, admin, personal_tasks_only=True)
    assert (data["my_todo_count"], data["my_overdue_task_count"]) == (1, 0)


@pytest.mark.anyio
async def test_dashboard_excludes_crm_orders_and_restricts_payment_data(case, monkeypatch):
    monkeypatch.setattr(analytics, "today_business", lambda: datetime(2026, 12, 2).date())
    monkeypatch.setattr(analytics, "now_business", lambda: datetime(2026, 12, 2))
    raw, session, _, _ = case
    assert raw.get(SalesOrder, 1) is not None
    for oid in range(90, 94):
        raw.add(JstShipment(shop_id="7", io_id=oid, o_id=oid, status="Confirmed", io_date=NOW,
                            raw={"created": "2026-12-01 09:00:00"}))
    raw.add(JstOrder(order_id=90, ordered_at=NOW-timedelta(days=35), synced_at=NOW, payload={"amount":"118.25", "paid_amount":"0"}))
    raw.add(JstOrder(order_id=91, ordered_at=NOW, synced_at=NOW, payload={"amount":"2", "paid_amount":"1.10"}))
    raw.add(JstOrder(order_id=92, ordered_at=NOW, synced_at=NOW, payload={"amount":"1"}))
    raw.add(JstOrder(order_id=93, ordered_at=NOW, synced_at=NOW, payload={"amount":"99","currency":"USD"}))
    raw.commit()
    user = make_user(1, data_scope="all", permissions=("order:view", "payment:view"))
    summary = await analytics.dashboard_summary(session, user)
    trend = await analytics.order_payment_trend(session, user)
    assert len(trend) == 6
    assert summary["month_won_amount"] == trend[-1]["order_amount"] == D("121.25")
    assert summary["month_received_amount"] is None and trend[-1]["received_amount"] is None
    assert summary["jst_month"]["count"] == 3
    assert trend[-1]["unverified"] == 1
    assert await analytics.order_payment_trend(session, USER) == []
    view = make_user(1, data_scope="all", permissions=("order:view",))
    assert (await analytics.order_payment_trend(session, view))[-1]["received_amount"] is None
    assert (await analytics.dashboard_summary(session, view))["pending_receivable_amount"] is None


@pytest.mark.anyio
async def test_dashboard_separates_net_goods_and_freight_by_business_month(case):
    raw, session, _, _ = case
    today = today_business()
    month_start = business_day_start(today.year, today.month, 1).astimezone(UTC)
    last_month = month_start - timedelta(days=1)
    order = raw.get(SalesOrder, 1)
    order.created_at = month_start
    order.sales_owner_id = 1
    order.owner_id = 9
    order.goods_amount = D("1000")
    order.logistics_amount = D("100")
    order.other_charge_amount = D("7")
    order.discount_amount = D("-10")
    order.total_amount = D("1097")
    raw.add(SalesOrder(
        id=2, customer_id=1, owner_id=1, order_no="OLDER", total_amount=D("1100"),
        created_at=last_month,
    ))
    raw.add(SalesOrder(
        id=3, customer_id=1, owner_id=3, order_no="OTHER", total_amount=D("1100"),
        created_at=last_month,
    ))
    OrderShipmentBatch.__table__.create(raw.bind, checkfirst=True)
    raw.add_all([
        OrderShipmentBatch(order_id=1, batch_no=1, status="shipped", actual_ship_date=today,
                           company_freight_amount=ShipmentBatchShip(company_freight_amount="80.13").company_freight_amount,
                           created_at=last_month),
        OrderShipmentBatch(order_id=1, batch_no=2, status="shipped", actual_ship_date=today,
                           company_freight_amount=D("0"), created_at=month_start),
        OrderShipmentBatch(order_id=1, batch_no=3, status="shipped", actual_ship_date=today,
                           created_at=month_start),
        OrderShipmentBatch(order_id=1, batch_no=5, status="shipped", actual_ship_date=today,
                           customer_freight_amount=D("18"), created_at=month_start),
        OrderShipmentBatch(order_id=1, batch_no=4, status="shipped", actual_ship_date=today.replace(day=1) - timedelta(days=1),
                           company_freight_amount=D("500"), created_at=last_month),
    ])
    for i, order_id, status, date, goods, freight in (
        (1, 2, "settled", month_start, "100", "10"),
        (2, 2, "refunded", month_start, "100", "10"),
        (3, 2, "completed", month_start, "300", "30"),
        (4, 2, "voided", month_start, "300", "30"),
        (5, 2, "settled", last_month, "300", "30"),
        (6, 3, "settled", month_start, "300", "30"),
    ):
        raw.add(SalesReturn(
            return_no=f"RET-{i}", order_id=order_id, status=status, reason="隔离回归",
            return_date=last_month.date(), settled_at=date,
            goods_refund_amount=D(goods), freight_refund_amount=D(freight),
            total_amount=D(goods) + D(freight), application_attachment_file_id=1,
        ))
    raw.commit()

    user = make_user(1, permissions=("order:view",))
    summary = await analytics.dashboard_summary(session, user)
    assert summary["month_won_amount"] == 0
    assert summary["month_sales_and_freight"] is None
    assert (await analytics.dashboard_summary(session, USER))["month_sales_and_freight"] is None

    charged = await analytics.dashboard_freight_details(session, user, "order_customer", 1, 20)
    assert charged["total"] == 1
    assert charged["items"][0]["amount"] == "18.00"
    assert charged["items"][0]["document"] is None
    assert charged["items"][0]["href"] is None

    collected = await analytics.dashboard_freight_details(session, user, "order_collected", 1, 20)
    assert collected["total"] == 1
    assert collected["items"][0]["amount"] == "100.00"
    assert collected["items"][0]["href"] is None

    order.owner_id = user.id
    raw.commit()
    collected = await analytics.dashboard_freight_details(session, user, "order_collected", 1, 20)
    assert [(r["document"], r["href"], r["part"], r["amount"]) for r in collected["items"]] == [
        ("B12", "/orders/1", None, "100.00"),
    ]
    batches = await analytics.dashboard_freight_details(session, user, "order_company", 1, 20)
    assert [(r["href"], r["part"], r["amount"]) for r in batches["items"]] == [
        ("/orders/1", 2, "0.00"), ("/orders/1", 1, "80.13"),
    ]
    customer = await analytics.dashboard_freight_details(session, user, "order_customer", 1, 20)
    assert [(r["part"], r["amount"]) for r in customer["items"]] == [(5, "18.00")]
    missing = await analytics.dashboard_freight_details(session, user, "order_unrecorded", 1, 20)
    assert [(r["part"], r["amount"]) for r in missing["items"]] == [(3, None)]

    previous_day = today.replace(day=1) - timedelta(days=1)
    prior = await analytics.freight_details(session, user, "order_company", 1, 20, previous_day, previous_day)
    assert [(r["part"], r["amount"]) for r in prior["items"]] == [(4, "500.00")]
    assert prior["totals"] == [{"currency": "CNY", "amount": "500.00"}]
    combined = await analytics.freight_details(session, user, "order_company", 2, 1, previous_day, today)
    assert combined["total"] == 3
    assert [(r["part"], r["amount"]) for r in combined["items"]] == [(1, "80.13")]
    assert combined["totals"] == [{"currency": "CNY", "amount": "580.13"}]
    missing_report = await analytics.freight_details(session, user, "order_unrecorded", 1, 20, previous_day, today)
    assert missing_report["total"] == 1 and missing_report["totals"] == []

    # 上月最后一笔订单仍在范围内，UTC 上还属于上月的本月首笔订单不得混入。
    older = raw.get(SalesOrder, 2)
    older.created_at = month_start - timedelta(microseconds=1)
    older.goods_amount = D("1080")
    older.logistics_amount = D("20")
    older.other_charge_amount = older.discount_amount = D("0")
    raw.commit()
    charges = await analytics.freight_details(session, user, "order_collected", 1, 20, previous_day, previous_day)
    assert [(r["document"], r["amount"]) for r in charges["items"]] == [("OLDER", "20.00")]
    assert charges["totals"] == [{"currency": "CNY", "amount": "20.00"}]

    net = await analytics.dashboard_freight_details(session, user, "goods_net", 1, 20)
    assert net["total"] == 4
    assert sorted((r["category"], r["amount"], r["document"]) for r in net["items"]) == [
        ("整单优惠", "-10.00", "B12"),
        ("订单货款", "1000.00", "B12"),
        ("货款退款", "-100.00", "RET-1"),
        ("货款退款", "-100.00", "RET-2"),
    ]
    assert sum(D(r["amount"]) for r in net["items"]) == D("790.00")
    refunded = await analytics.dashboard_freight_details(session, user, "goods_refunded", 1, 20)
    assert refunded["total"] == 2
    assert sum(D(r["amount"]) for r in refunded["items"]) == D("200.00")
    with pytest.raises(AppError):
        await analytics.dashboard_freight_details(session, USER, "goods_net", 1, 20)


@pytest.mark.anyio
async def test_dashboard_sample_freight_uses_actual_shipment_and_scoped_approved_payer(case):
    raw, session, _, _ = case
    today = today_business()
    month_start = business_day_start(today.year, today.month, 1).astimezone(UTC)
    last_month = month_start - timedelta(days=1)
    SampleShipment.__table__.create(raw.bind, checkfirst=True)
    raw.add_all([
        SampleRequest(id=i, owner_id=2 if i == 7 else 1, status="shipped" if i != 6 else "approved",
                      deleted_at=month_start if i == 8 else None)
        for i in range(1, 9)
    ])
    raw.add_all([
        SampleShipment(sample_request_id=i, shipping_fee=D(fee), shipped_at=date)
        for i, fee, date in (
            (1, "80.13", month_start), (2, "25.50", month_start),
            (3, "12.10", month_start), (4, "15.20", month_start),
            (5, "999", last_month), (7, "999", month_start), (8, "999", month_start),
        )
    ])
    raw.add_all([
        ApprovalInstance(
            id=i, definition_id=1, business_id=sample_id, business_type="sample_shipment",
            status=status, summary={"payer": payer, "shipping_fee": "900"}, created_at=last_month,
        )
        for i, sample_id, payer, status in (
            (1, 1, "customer", "approved"), (2, 1, "company", "approved"),
            (3, 2, "customer", "approved"), (4, 4, "company", "rejected"),
            (5, 5, "company", "approved"), (6, 6, "company", "approved"),
            (7, 7, "company", "approved"), (8, 8, "company", "approved"),
        )
    ])
    raw.commit()

    user = make_user(1, permissions=("sample:view",))
    summary = await analytics.dashboard_summary(session, user)
    assert summary["month_sales_and_freight"] is None
    assert summary["month_sample_freight"] == {
        "company": "80.13", "customer": "25.50", "unknown_count": 2,
    }
    assert (await analytics.dashboard_summary(session, USER))["month_sample_freight"] is None

    for kind, expected in (
        ("sample_company", [("/samples/1", "80.13")]),
        ("sample_customer", [("/samples/2", "25.50")]),
        ("sample_unknown", [("/samples/4", "15.20"), ("/samples/3", "12.10")]),
    ):
        details = await analytics.dashboard_freight_details(session, user, kind, 1, 20)
        assert details["total"] == len(expected)
        assert [(r["href"], r["amount"]) for r in details["items"]] == expected

    previous_day = today.replace(day=1) - timedelta(days=1)
    prior = await analytics.freight_details(session, user, "sample_company", 1, 20, previous_day, previous_day)
    assert [(r["href"], r["amount"]) for r in prior["items"]] == [("/samples/5", "999.00")]
    assert prior["totals"] == [{"currency": "CNY", "amount": "999.00"}]
    with pytest.raises(AppError) as error:
        await analytics.freight_details(session, user, "order_company", 1, 20, previous_day, today)
    assert error.value.http_status == 403
    with pytest.raises(AppError) as error:
        await analytics.freight_details(session, user, "sample_company", 1, 20, today, previous_day)
    assert error.value.http_status == 422


@pytest.mark.anyio
@pytest.mark.parametrize('amounts',[[],[{'plan_id':1,'amount':'50'}]])
async def test_manual_intent_survives_every_sync_and_rebalance(case,amounts):
    raw,s,q,v=case;p=receipt(raw);await allocate(raw,s,p)
    result=await change(s,p,amounts)
    expected=sum((D(x['amount']) for x in amounts),D(0))
    assert p.allocation_mode=='manual'
    for _ in range(2):
        await milestones.sync_payment_milestones(s,1)
        await svc.refresh_overdue_plans(s)
        await svc.rebalance_order_allocations(s,1,operator_id=1)
        await change(s,p,amounts)
    actual=await svc.serialize_allocations(s,p.id)
    assert sum((D(str(x['amount'])) for x in actual),D(0))==expected
    assert result['data']['allocations']==actual
    totals=await svc.order_finance_summary(s,1)
    assert totals['received_amount']==200 and totals['allocated_amount']==float(expected)
    assert totals['unallocated_amount']==float(D(200)-expected) and totals['unreceived_amount']==0
    assert totals['unsettled_plan_amount']==float(D(200)-expected)
    audit=raw.query(AuditLog).filter_by(action='update_allocations').order_by(AuditLog.id.desc()).first()
    # 审计 JSONB 里金额按 Q2 存原值字符串；与序列化结果的 *_exact 逐字相等（比旧 float 断言更严）
    assert audit.after_data['allocations'] == [
        {**row, 'amount': row['amount_exact']} for row in actual
    ]
    # 留出 50 元合法的应收空间，仍验证改高金额时手工分配不会被重排。
    raw.get(SalesOrder, 1).total_amount = D(250)
    raw.commit()
    await router.update_receivable(1,ReceivableUpdate(amount=D(150)),REQ,USER,s)
    assert await svc.serialize_allocations(s,p.id)==actual
    payment=raw.query(OrderMilestone).filter_by(node='payment').first()
    assert payment is None or payment.actual_date is None

@pytest.mark.anyio
async def test_moved_receipt_overdue_refresh_and_details(case):
    raw,s,q,v=case;p=receipt(raw);await allocate(raw,s,p)
    await change(s,p,[{'plan_id':2,'amount':'100'}])
    assert await svc.confirmed_amount(s,1)==0 and await svc.confirmed_amount(s,2)==100
    risk=await insights.receivable_risk(s,USER,order_id=1)
    assert [x['plan_id'] for x in risk['overdue']]==[1]
    raw.get(ReceivablePlan,1).status='pending';raw.flush()
    assert await svc.refresh_overdue_plans(s)==1
    assert raw.get(ReceivablePlan,1).status=='overdue'
    details=(await router.plan_payments(2,USER,s))['data']
    assert len(details)==1 and details[0]['received_amount']==200 and details[0]['plan_allocated_amount']==100
    assert (await rules_engine.build_context(s,quote=q,version=v,items=[]))['customer_has_overdue']


@pytest.mark.anyio
async def test_scheduled_overdue_refresh_locks_only_orders_with_new_overdue_plans(case, monkeypatch):
    raw, session, *_ = case
    today = today_business()
    raw.get(ReceivablePlan, 1).status = "overdue"
    raw.get(ReceivablePlan, 2).due_date = today + timedelta(days=1)
    for order_id in (2, 3):
        raw.add(SalesOrder(id=order_id, customer_id=1, owner_id=1,
                           order_no=f"OVERDUE-{order_id}", total_amount=D(100)))
        raw.add(ReceivablePlan(id=order_id + 1, order_id=order_id, plan_name="全款",
                               due_date=today - timedelta(days=1), amount=D(100),
                               status="pending", created_at=NOW))
    raw.commit()
    locks = AsyncMock(wraps=svc.lock_order)
    commits = AsyncMock(wraps=session.commit)
    monkeypatch.setattr(svc, "lock_order", locks)
    monkeypatch.setattr(session, "commit", commits)

    assert await svc.refresh_overdue_plans(session, commit_per_order=True) == 2
    assert [call.args[1] for call in locks.await_args_list] == [2, 3]
    assert commits.await_count == 2
    assert [raw.get(ReceivablePlan, key).status for key in (1, 2, 3, 4)] == [
        "overdue", "pending", "overdue", "overdue",
    ]
    locks.reset_mock()
    assert await svc.refresh_overdue_plans(session, commit_per_order=True) == 0
    locks.assert_not_awaited()


@pytest.mark.anyio
async def test_delete_allocated_target_refused_and_empty_plan_allowed(case):
    raw,s,q,v=case;p=receipt(raw);await allocate(raw,s,p)
    with pytest.raises(AppError) as err: await router.delete_receivable(2,REQ,USER,s)
    assert err.value.http_status==422
    await change(s,p,[{'plan_id':1,'amount':'100'}])
    assert (await router.delete_receivable(2,REQ,USER,s))['code']==0
    assert raw.get(ReceivablePlan,2) is None

@pytest.mark.anyio
@pytest.mark.parametrize('mode,expected',[('legacy',200),('auto',0),('manual',0)])
async def test_missing_rows_only_legacy_falls_back(case,mode,expected):
    raw,s,q,v=case;p=receipt(raw,mode=mode);raw.commit()
    assert await svc.confirmed_amount(s,1)==expected
    before=raw.query(PaymentAllocation).count()
    await milestones.sync_payment_milestones(s,1)
    assert raw.query(PaymentAllocation).count()==before
    detail=await svc.serialize_payment(s,p)
    assert detail['allocated_amount']==expected and detail['unallocated_amount']==200-expected

@pytest.mark.anyio
@pytest.mark.parametrize('status',['pending','rejected'])
async def test_unconfirmed_never_settles_plan(case,status):
    raw,s,q,v=case;p=receipt(raw,status=status)
    raw.add(PaymentAllocation(payment_id=p.id,plan_id=1,amount=D(200),source='manual',created_at=NOW,updated_at=NOW));raw.flush()
    assert await svc.confirmed_amount(s,1)==0
    assert await svc.allocate_payment(s,p,operator_id=1)==0
    assert not await svc.allocation_totals(s,[1])

@pytest.mark.anyio
async def test_cent_tail_and_repeat_allocation(case):
    raw,s,q,v=case
    raw.get(ReceivablePlan,1).amount=D('.01');raw.get(ReceivablePlan,2).amount=D('.02')
    p=receipt(raw,amount='.03');await allocate(raw,s,p)
    for _ in range(3): await svc.allocate_payment(s,p,operator_id=1)
    assert await svc.confirmed_amounts(s,[1,2])=={1:D('.01'),2:D('.02')}
    assert raw.query(PaymentAllocation).count()==2
    assert (await svc.order_finance_summary(s,1))['unallocated_amount']==0

@pytest.mark.anyio
async def test_scope_and_bad_targets_leave_financial_data_unchanged(case):
    raw,s,q,v=case;p=receipt(raw);await allocate(raw,s,p)
    restricted=make_user(2,data_scope='self',permissions=('payment:manage',))
    with pytest.raises(AppError): await router.update_payment_allocations(p.id,PaymentAllocationUpdate(allocations=[],reason='越权'),REQ,restricted,s)
    for target in (999,):
        with pytest.raises(AppError): await change(s,p,[{'plan_id':target,'amount':'100'}])
    with pytest.raises(AppError): await change(s,p,[{'plan_id':1,'amount':'201'}])
    assert p.allocation_mode=='auto' and await svc.confirmed_amount(s,1)==100

@pytest.mark.anyio
async def test_cross_day_and_cancelled_do_not_settle_or_collect(case,monkeypatch):
    raw,s,q,v=case;p=receipt(raw,amount='50');await allocate(raw,s,p)
    today=today_business();plan=raw.get(ReceivablePlan,1);plan.due_date=today;plan.status='partial';raw.flush()
    assert not svc.is_plan_overdue(status=plan.status,balance=D(50),due_date=today,today=today)
    monkeypatch.setattr(svc,'today_business',lambda:today+timedelta(days=1))
    assert await svc.refresh_overdue_plans(s)>=1 and plan.status=='overdue'
    plan.status='cancelled';raw.flush()
    assert not svc.is_plan_overdue(status='cancelled',balance=D(50),due_date=today,today=today+timedelta(days=1))

@pytest.mark.anyio
async def test_maximum_amount_round_trip_is_exact(case):
    raw,s,q,v=case
    maximum=D('99999999999999.99')
    p=receipt(raw,amount=str(maximum),mode='manual')
    # SQLite stores Numeric as binary float; test edits/JSON/SQL Decimal at a representable sum instead.
    # Real Numeric(16,2) persistence and full large-value roundtrip are guarded by the PostgreSQL suite.
    assert PaymentAllocationUpdate(allocations=[{'plan_id':1,'amount':str(maximum)}],reason='金额边界').allocations[0].amount==maximum
    amount=D('100.01')
    p.received_amount=amount
    raw.get(ReceivablePlan,1).amount=amount
    raw.flush()
    await change(s,p,[{'plan_id':1,'amount':'100.01'}])
    item=await svc.serialize_payment(s,p)
    assert item['received_amount_exact']=='100.01'
    assert item['allocations'][0]['amount_exact']=='100.01'
    assert item['allocated_amount_exact']=='100.01' and item['unallocated_amount_exact']=='0.00'


@pytest.mark.anyio
@pytest.mark.parametrize('status,days,expected', [
    ('overdue', 10, 1), ('overdue', 0, 1), ('pending', -2, 1),
    ('pending', 10, 0), ('cancelled', -2, 0),
])
async def test_payment_stats_node_count_matches_shared_rule(case, status, days, expected):
    raw,s,q,v=case
    first=raw.get(ReceivablePlan,1)
    first.due_date=today_business()+timedelta(days=days) if days is not None else None
    first.status=status
    raw.get(ReceivablePlan,2).status='cancelled'
    raw.commit()
    responsible=await analytics.receivable_stats(s,USER)
    aging=await analytics.payment_stats(s,USER)
    assert responsible['overdue_count']==expected
    assert aging['overdue_amount']==100*expected
    assert aging['overdue_node_count']==responsible['overdue_count']


@pytest.mark.anyio
async def test_dashboard_jst_order_month_ignores_crm_children_and_service_orders(case, monkeypatch):
    monkeypatch.setattr(analytics, "today_business", lambda: datetime(2026, 12, 2).date())
    monkeypatch.setattr(analytics, "now_business", lambda: datetime(2026, 12, 2))
    raw, session, _, _ = case
    for oid, fields in enumerate([
        {"amount": "500", "paid_amount": "620"},
        {"amount": "2000", "status": "Split"},
        {"amount": "1000", "original_order_id": 2, "is_split": True},
        {"amount": "500", "order_type": "补发订单,供销Plus"},
        {"amount": "500", "order_type": "换货订单"},
        {"amount": "500", "status": "Cancelled"},
        {"amount": None}, {"amount": "1", "unsupported_currency": True},
        {"amount": "1200"},
    ], 1):
        raw.add(JstOrder(order_id=oid, ordered_at=NOW, synced_at=NOW, payload=fields))
    for i in (1, 2):
        raw.add(JstShipment(shop_id="7", io_id=i, o_id=1, sales_owner_id=1, status="Confirmed", io_date=NOW, raw={"created": "2026-12-01 10:00:00"}))
    raw.commit()
    raw.add(JstShipment(shop_id="7", io_id=12, o_id=9, status="Confirmed", io_date=NOW,
                        raw={"created": "2026-12-02 00:00:00"}))
    raw.commit()
    result = await analytics.dashboard_summary(session, make_user(1, data_scope="all", permissions=("order:view",)))
    assert result["jst_month"] == {"amount": D(500), "count": 1, "missing": 0}
    monkeypatch.setattr(analytics, "today_business", lambda: datetime(2026, 12, 1).date())
    first = await analytics.dashboard_summary(session, make_user(1, data_scope="all", permissions=("order:view",)))
    assert first["jst_month"] == {"amount": 0, "count": 0, "missing": 0}
    originals = await analytics.monthly_jst_orders(session, NOW-timedelta(days=1), NOW+timedelta(days=1), None)
    assert originals == {"amount": D(3700), "count": 3, "missing": 1, "unsupported": 1}
    own = await analytics.monthly_jst_orders(session, NOW-timedelta(days=1), NOW+timedelta(days=1), [1])
    assert own["amount"] == 500 and own["count"] == 1
    assert (await analytics.dashboard_summary(session, USER))["jst_month"] is None
