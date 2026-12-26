"""真实 SQL/业务服务的隔离库回归；无生产、模型或通知外发。"""
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import CheckConstraint, MetaData, select
from sqlalchemy.orm import Session

from app.core.audit import AuditLog
from app.core.deps import CurrentUser
from app.core.errors import AppError
from app.core.timebase import BUSINESS_TZ
from app.modules.analytics import jst_goals as goals, planning
from app.modules.analytics.model import SalesTarget
from app.modules.analytics.planning_model import SalesWeekPlan
from app.modules.analytics.planning_schema import GoalSave, PlanAction, PlanGenerate, PlanItem, PlanSave
from app.modules.customer.model import Customer, CustomerFollower
from app.modules.integration.model import ExternalRecord
from app.modules.notification.model import Notification
from app.modules.order.jst_order_store import JstOrder
from app.modules.quote.model import Quote
from app.modules.settings.model import SystemSetting
from app.modules.shipment.model import JstShipment, JstShipmentItem
from app.modules.task.model import Task
from app.modules.user.model import Department, Permission, Role, User, role_permissions, user_roles
from conftest import SyncSessionAsAsync, make_engine

WEEK = date(2026, 12, 14)
NOW = datetime(2026, 12, 14, 8, tzinfo=BUSINESS_TZ)


@pytest.fixture
def bench(monkeypatch):
    monkeypatch.setattr(planning, "today_business", lambda: WEEK)
    from app.core.config import settings
    monkeypatch.setattr(settings, "agent_commentary_enabled", False)
    engine = make_engine()
    for model in (Department, User, Role, Permission, Customer, CustomerFollower, JstShipment, JstShipmentItem,
                  JstOrder, ExternalRecord, Quote, Task, SalesWeekPlan, AuditLog, SystemSetting, Notification):
        model.__table__.create(engine, checkfirst=True)
    for table in (user_roles, role_permissions):
        table.create(engine, checkfirst=True)
    # SQLite 不支持 PG 正则 CHECK；仅复制测试表，不更改生产模型元数据。
    target_table = SalesTarget.__table__.to_metadata(MetaData())
    for constraint in list(target_table.constraints):
        if isinstance(constraint, CheckConstraint) and "~" in str(constraint.sqltext):
            target_table.constraints.remove(constraint)
    target_table.create(engine)
    with Session(engine, expire_on_commit=False) as db:
        db.add_all([Department(id=1, name="一部"), Department(id=2, name="二部")])
        db.add_all([User(id=i, name=f"人员{i}", username=f"person{i}", password_hash="test-only", department_id=1 if i < 4 else 2)
                    for i in range(1, 5)])
        db.add_all([Role(id=1, code="admin", name="管理员", data_scope="all"),
                    Role(id=2, code="salesperson", name="销售", data_scope="self"),
                    Role(id=3, code="sales_manager", name="主管", data_scope="department")])
        permissions = ["customer:view", "task:view", "task:manage", "quote:view"]
        db.add_all([Permission(id=i, code=code, name=code) for i, code in enumerate(permissions, 1)])
        db.flush()
        for uid, rid in ((1, 1), (2, 2), (3, 3), (4, 2)):
            db.execute(user_roles.insert().values(user_id=uid, role_id=rid))
        for rid in (2, 3):
            for pid in range(1, 5):
                db.execute(role_permissions.insert().values(role_id=rid, permission_id=pid))
        db.add_all([Customer(id=10, name="真实候选客户", owner_id=2), Customer(id=20, name="二部客户", owner_id=4)])
        db.commit()
        contexts = {uid: CurrentUser(db.get(User, uid), set(permissions), ["admin" if uid == 1 else "sales_manager" if uid == 3 else "salesperson"],
                                    "all" if uid == 1 else "department" if uid == 3 else "self") for uid in range(1, 5)}
        yield db, SyncSessionAsAsync(db), contexts
    engine.dispose()


def shipment(db, io_id, *, owner=2, created="2026-12-14 10:00:00", status="WaitConfirm", amount="100.00", supply=False, oid=None, currency=None):
    row = JstShipment(io_id=io_id, o_id=oid or io_id, shop_id="1", io_date=NOW,
        status=status, order_type="供销Plus" if supply else "普通订单", sales_owner_id=owner,
        pay_amount=Decimal(amount) if amount is not None else None,
        raw={"created": created, "currency": currency})
    db.add(row); db.flush()
    return row


async def goal(bench, *, owner=2, amount="1000", period="2026-12"):
    db, session, users = bench
    await goals.save_goal(session, users[1], GoalSave(period=period, user_id=owner, amount=amount))
    db.commit()


async def draft(bench, owner=2, week=WEEK):
    _, session, users = bench
    return await planning.generate(session, users[1], PlanGenerate(owner_id=owner, week_start=week))


async def submit_issue(bench, plan):
    db, session, users = bench
    await planning.action(session, users[2], plan.id, "submit", PlanAction(expected_version=plan.version))
    await planning.action(session, users[3], plan.id, "issue", PlanAction(expected_version=plan.version))
    db.commit()


@pytest.mark.anyio
async def test_created_month_wait_confirm_void_and_late_confirmation(bench):
    db, session, users = bench
    await goal(bench)
    original = shipment(db, 1)
    shipment(db, 2, created="2026-11-30 23:59:59", amount="70")
    for i, state in enumerate(("Delete", "Cancelled", "SentCancelled"), 3):
        shipment(db, i, status=state, amount="999")
    db.commit()
    data = await goals.overview(session, users[2], "2026-12")
    own = next(row for row in data["rows"] if row["user_id"] == 2)
    assert own["known_amount"] == "100.00" and own["achievement"] == .1
    assert own["shipment_count"] == 1
    original.status, original.io_date = "Confirmed", NOW + timedelta(days=40)
    db.commit()
    assert (await goals.overview(session, users[2], "2026-12"))["rows"][0]["known_amount"] == "100.00"
    original.status = "Cancelled"; db.commit()
    assert (await goals.overview(session, users[2], "2026-12"))["rows"][0]["known_amount"] == "0.00"


@pytest.mark.anyio
async def test_missing_dates_amounts_currency_do_not_become_complete_zero(bench):
    db, session, users = bench
    await goal(bench)
    shipment(db, 1, created=None)
    shipment(db, 2, amount=None)
    shipment(db, 3, amount="999", currency="USD")
    shipment(db, 4, amount="2.67")
    db.commit()
    row = (await goals.overview(session, users[2], "2026-12"))["rows"][0]
    assert row["known_amount"] == "2.67"
    assert row["actual_amount"] is None and row["achievement"] is None and not row["complete"]
    assert (row["missing_date_count"], row["missing_amount_count"], row["unsupported_currency_count"]) == (1, 1, 1)


@pytest.mark.anyio
async def test_supply_separate_first_created_batch_and_scope(bench):
    db, session, users = bench
    shipment(db, 1, supply=True, oid=100, amount="999")
    shipment(db, 2, supply=True, oid=100, amount="999", created="2026-12-15 10:00:00")
    shipment(db, 3, amount="5", owner=None)
    shipment(db, 4, amount="7", owner=4)
    db.add(JstOrder(order_id=100, ordered_at=NOW, synced_at=NOW,
                    payload={"channel": "供销分销", "amount": "88.01", "paid_amount": "12998.70"}))
    db.commit()
    data = await goals.overview(session, users[1], "2026-12")
    assert data["supply"]["known_amount"] == "88.01" and data["supply"]["missing_amount_count"] == 0
    assert data["unassigned"]["known_amount"] == "5.00"
    assert next(row for row in data["rows"] if row["user_id"] is None)["known_amount"] == "12.00"
    restricted = await goals.overview(session, users[2], "2026-12")
    assert restricted["supply"] is None and restricted["unassigned"] is None
    assert not any(row["user_id"] == 4 for row in restricted["rows"])


@pytest.mark.anyio
async def test_month_query_skips_only_proven_other_months(bench, monkeypatch):
    from sqlalchemy import true

    db, session, users = bench
    outside = ["2026-01-31 23:59:59", "2026-02-28 11:30:00", "2026-04-30 00:00:00",
               "2026-09-29 10:00:00", "2026-11-30 23:59:59", "2027-01-01 00:00:00"]
    legacy = ["2024-02-29 12:00:00", "2026/12/24", "2026-12-01 00:00:00", "2026-12-31 23:59:59"]
    invalid = [None, "", "2026-02-29 01:02:03", "2026-09-31 12:00:00", "2026-08-19 24:00:00",
               "2026-13-01 00:00:00", "2026-02-01 20:60:00", "2026-10-01 10:00:61"]
    for i, stamp in enumerate(outside + legacy + invalid, 1):
        shipment(db, i, created=stamp)
    db.commit()
    ids = set(await session.scalars(select(JstShipment.io_id).where(goals._month_candidates("2026-12"))))
    assert ids == set(range(len(outside) + 1, len(outside + legacy + invalid) + 1))
    periods = ("2026-12", "2024-02", "2026-11")
    result = [await goals.overview(session, users[2], period) for period in periods]
    monkeypatch.setattr(goals, "_month_candidates", lambda _: true())
    for period, actual in zip(periods, result):
        original = await goals.overview(session, users[2], period)
        for key in original.keys() - {"computed_at"}:
            assert actual[key] == original[key]
        assert actual["rows"][0]["missing_date_count"] == len(invalid)


@pytest.mark.anyio
async def test_overview_summary_and_lazy_detail_have_identical_scoped_amounts(bench):
    db, session, users = bench
    for i, stamp in enumerate(("2026-12-01 00:00:00", "2026/12/31 23:59:59", "2026-11-30 23:59:59",
                               "2026-11-31 15:10:00", "2026-12-24"), 1):
        shipment(db, i, owner=2, created=stamp)
    shipment(db, 6, owner=4)
    shipment(db, 7, owner=2, supply=True)
    db.commit()
    for user in users.values():
        full = await goals.overview(session, user, "2026-12")
        summary = await goals.overview(session, user, "2026-12", include_details=False)
        other = await goals.overview(session, user, "2026-12", detail_user_id=4)
        assert summary["details"] == []
        assert other["details"] == [r for r in full["details"] if r["sales_owner_id"] == 4]
        for key in full.keys() - {"details", "computed_at"}:
            assert full[key] == summary[key] == other[key]
        if user.id == 2:
            assert {r["io_id"] for r in full["details"]} == {"1", "2", "5"}
            assert not other["details"] and summary["rows"][0]["missing_date_count"] == 1


@pytest.mark.anyio
async def test_goal_optimistic_lock_legacy_preserved_and_permission(bench):
    db, session, users = bench
    db.add(SalesTarget(period="2026-12", user_id=2, sales_target=Decimal("123"), new_customer_target=3,
                       repeat_customer_target=Decimal("456"), created_at=NOW))
    db.commit()
    row = (await goals.overview(session, users[2], "2026-12"))["rows"][0]
    assert row["legacy_target"] and row["target_amount"] is None
    await goals.save_goal(session, users[1], GoalSave(period="2026-12", user_id=2, amount="1000", expected_updated_at=row["updated_at"]))
    db.commit()
    target = db.scalar(select(SalesTarget))
    assert target.new_customer_target == 3 and target.repeat_customer_target == 456 and target.assess_basis == goals.BASIS
    with pytest.raises(AppError, match="已存在"):
        await goals.save_goal(session, users[1], GoalSave(period="2026-12", user_id=2, amount="2"))
    with pytest.raises(AppError, match="刚被别人改过"):
        await goals.save_goal(session, users[1], GoalSave(period="2026-12", user_id=2, amount="2", expected_updated_at=row["updated_at"]))
    with pytest.raises(AppError):
        await goals.save_goal(session, users[2], GoalSave(period="2026-12", user_id=2, amount="2"))
    with pytest.raises(AppError):
        await goals.save_goal(session, users[3], GoalSave(period="2026-12", user_id=4, amount="2"))


@pytest.mark.anyio
async def test_draft_review_issue_replay_and_completion_are_separate(bench):
    db, session, users = bench
    await goal(bench)
    plan = await draft(bench)
    db.commit()
    assert len(plan.items) == 1 and plan.items[0]["customer_id"] == 10 and db.query(Task).count() == 0
    assert (await draft(bench)).id == plan.id
    with pytest.raises(AppError):
        await planning.action(session, users[2], plan.id, "issue", PlanAction(expected_version=plan.version))
    await submit_issue(bench, plan)
    task = db.scalar(select(Task))
    assert task.owner_id == 2 and task.source == "agent" and task.opportunity_id is None
    issued = await planning.action(session, users[3], plan.id, "issue", PlanAction(expected_version=1))
    assert issued.id == plan.id and db.query(Task).count() == 1
    task.status = "done"; db.commit()
    assert (await planning.serialize(session, plan))["completed_count"] == 1
    assert (await goals.overview(session, users[2], "2026-12"))["rows"][0]["known_amount"] == "0.00"
    assert db.query(Notification).count() == 1


@pytest.mark.anyio
async def test_return_edit_stale_version_and_no_cross_customer_assignment(bench):
    db, session, users = bench
    await goal(bench)
    plan = await draft(bench)
    form = PlanSave(expected_version=plan.version, items=[PlanItem(**plan.items[0])])
    await planning.save(session, users[2], plan.id, form)
    with pytest.raises(AppError, match="已被修改"):
        await planning.save(session, users[2], plan.id, form)
    await planning.action(session, users[2], plan.id, "submit", PlanAction(expected_version=plan.version))
    with pytest.raises(AppError, match="不能编辑"):
        await planning.save(session, users[2], plan.id, PlanSave(expected_version=plan.version, items=[]))
    await planning.action(session, users[3], plan.id, "return", PlanAction(expected_version=plan.version, note="补充具体行动"))
    bad = PlanItem(**{**plan.items[0], "customer_id": 20})
    with pytest.raises(AppError):
        await planning.save(session, users[3], plan.id, PlanSave(expected_version=plan.version, items=[bad]))
    assert plan.status == "draft" and db.query(Task).count() == 0


@pytest.mark.anyio
async def test_changed_target_blocks_approval_and_updates_after_regeneration(bench):
    db, session, users = bench
    await goal(bench)
    plan = await draft(bench)
    target = db.scalar(select(SalesTarget)); target.sales_target = Decimal("2000"); db.commit()
    assert await planning.targets_changed(session, plan)
    with pytest.raises(AppError, match="月目标已变化"):
        await planning.action(session, users[2], plan.id, "submit", PlanAction(expected_version=plan.version))
    plan = await planning.generate(session, users[2], PlanGenerate(owner_id=2, week_start=WEEK, expected_version=plan.version))
    assert not await planning.targets_changed(session, plan)
    assert plan.target_snapshot["2026-12"]["target_amount"] == "2000.00"


@pytest.mark.anyio
async def test_customer_transfer_blocks_issue_and_rolls_back(bench):
    db, session, users = bench
    await goal(bench)
    plan = await draft(bench)
    await planning.action(session, users[2], plan.id, "submit", PlanAction(expected_version=plan.version))
    db.commit()
    follower = db.scalar(select(CustomerFollower).where(CustomerFollower.customer_id == 10)); follower.deleted_at = NOW
    db.commit()
    with pytest.raises(AppError):
        await planning.action(session, users[3], plan.id, "issue", PlanAction(expected_version=plan.version))
    await session.rollback()
    assert db.query(Task).count() == 0


@pytest.mark.anyio
async def test_customer_transfer_hides_old_plan_customer_text_from_former_sales(bench):
    db, session, users = bench
    await goal(bench)
    plan = await draft(bench)
    db.commit()
    assert "真实候选客户" in str(await planning.get_week(session, users[2], WEEK))
    follower = db.scalar(select(CustomerFollower).where(CustomerFollower.customer_id == 10))
    follower.deleted_at = NOW; db.commit()
    result = await planning.get_week(session, users[2], WEEK)
    assert "真实候选客户" not in str(result)
    assert result[0]["items"][0]["restricted"] is True


@pytest.mark.anyio
async def test_existing_task_reused_even_if_completed_before_issue(bench):
    db, session, users = bench
    await goal(bench)
    plan = await draft(bench)
    task = Task(title="不同标题", task_type="followup", owner_id=2, customer_id=10, status="done", due_at=NOW)
    db.add(task); db.commit()
    await submit_issue(bench, plan)
    assert db.query(Task).count() == 1 and plan.items[0]["task_id"] == task.id


@pytest.mark.anyio
async def test_transferred_task_no_longer_reports_other_owners_completion(bench):
    db, session, users = bench
    await goal(bench)
    plan = await draft(bench)
    await submit_issue(bench, plan)
    task = db.scalar(select(Task)); task.owner_id = 4; task.status = "done"; db.commit()
    result = (await planning.get_week(session, users[2], WEEK))[0]
    assert result["completed_count"] == 0 and result["items"][0]["task_status"] == "unavailable"


@pytest.mark.anyio
async def test_cross_month_accepts_partial_goals_and_issued_revision_preserves_tasks(bench):
    db, session, users = bench
    await goal(bench)
    week = date(2026, 12, 28)
    plan = await draft(bench, week=week)
    assert set(plan.target_snapshot) == {"2026-12"}
    await goal(bench, period="2027-01")
    plan = await planning.generate(session, users[1], PlanGenerate(owner_id=2, week_start=week, expected_version=plan.version))
    assert set(plan.target_snapshot) == {"2026-12", "2027-01"}
    await submit_issue(bench, plan)
    old_id = plan.items[0]["task_id"]
    await planning.action(session, users[3], plan.id, "revise", PlanAction(expected_version=plan.version))
    altered = {key: value for key, value in plan.items[0].items() if key != "task_id"}
    altered["title"] = "改写历史"
    with pytest.raises(AppError, match="已关联任务"):
        await planning.save(session, users[3], plan.id, PlanSave(expected_version=plan.version, items=[PlanItem(**altered)]))
    await submit_issue(bench, plan)
    assert db.query(Task).count() == 1 and plan.items[0]["task_id"] == old_id


@pytest.mark.anyio
async def test_other_department_invisible(bench):
    _, session, users = bench
    await goal(bench, owner=4)
    await draft(bench, owner=4)
    assert await planning.get_week(session, users[2], WEEK) == []
    assert await planning.get_week(session, users[3], WEEK) == []
    with pytest.raises(AppError):
        await planning.generate(session, users[3], PlanGenerate(owner_id=4, week_start=WEEK))


@pytest.mark.parametrize("payload", [dict(amount="1", currency="USD"), dict(amount="1.001"), dict(amount="-1"),
    dict(amount="1", opportunity_id=1), dict(amount="1", user_id=1, department_id=2)])
def test_goal_input_rejects_unsupported_currency_precision_and_old_flow(payload):
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        GoalSave(period="2026-12", **payload)


@pytest.mark.anyio
async def test_daily_workbench_releases_plan_tasks_by_beijing_day(bench, monkeypatch):
    from app.modules.analytics import service
    monkeypatch.setattr(service, "today_business", lambda: WEEK)
    db, session, users = bench
    for i, offset in enumerate((-1, 0, 1), 1):
        due = datetime.combine(WEEK + timedelta(days=offset), datetime.min.time(), tzinfo=BUSINESS_TZ).replace(hour=23, minute=59)
        db.add(Task(id=i, title=f"周计划{i}", owner_id=2, due_at=due.astimezone(UTC), source_business_type="sales_week_plan"))
    db.add(Task(id=4, title="原有未来手工任务", owner_id=2, due_at=NOW+timedelta(days=5)))
    db.add(Task(id=5, title="别人的任务", owner_id=4, due_at=NOW))
    db.commit()
    rows = await service.my_tasks(session, users[2])
    assert {row["id"] for row in rows} == {1, 2, 4}


@pytest.mark.anyio
async def test_issue_failure_is_atomic_and_pending_target_change_blocks_issue(bench):
    db, session, users = bench
    await goal(bench)
    plan = await draft(bench)
    extra = PlanItem(id="manual", title="过期行动", due_date=WEEK-timedelta(days=1))
    # 模拟保存后日期推进：审批端仍要再检查，不能信任旧草稿。
    plan.items = plan.items + [extra.model_dump(mode="json")]
    await planning.action(session, users[2], plan.id, "submit", PlanAction(expected_version=plan.version))
    db.commit()
    with pytest.raises(AppError, match="日期已经过去"):
        await planning.action(session, users[3], plan.id, "issue", PlanAction(expected_version=plan.version))
    await session.rollback()
    assert db.query(Task).count() == 0
    target = db.scalar(select(SalesTarget)); target.sales_target = Decimal("999"); db.commit()
    with pytest.raises(AppError, match="月目标已变化"):
        await planning.action(session, users[3], plan.id, "issue", PlanAction(expected_version=plan.version))


@pytest.mark.anyio
@pytest.mark.parametrize("identity", ["customer:999", "customer:10"])
async def test_ai_only_ranks_actual_candidates_and_cannot_invent_reasons(monkeypatch, identity):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    import openai
    from app.core.config import settings
    from app.modules.analytics.planning_ai import prioritize
    monkeypatch.setattr(settings, "agent_commentary_enabled", True)
    monkeypatch.setattr(settings, "deepseek_api_key", "isolated-never-sent")
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(
        return_value=SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"items":[{"candidate":"customer:999","reason":"编造"}]}'.replace("customer:999", identity)))])))), close=AsyncMock())
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kwargs: client)
    candidates = [{"candidate": "customer:10", "title": "真实客户行动", "reason": "真实数据", "priority": "normal"}]
    result, note = await prioritize(candidates, {})
    assert result[0]["reason"] == "真实数据"
    assert ("暂不可用" in note) == (identity == "customer:999")
    client.close.assert_awaited_once()


@pytest.mark.anyio
async def test_outbound_currency_preserved_and_foreign_source_rejected(bench):
    from app.modules.shipment.jst_outbound_read import parse_page
    from app.modules.shipment.service import upsert_shipment
    payload = {"code": 0, "data": {"page_index": 1, "has_next": False,
        "datas": [{"io_id": 99, "currency": "USD", "items": []}]}}
    parsed = parse_page(payload, 1)
    assert parsed["records"][0]["currency"] == "USD"
    db, session, _ = bench
    with pytest.raises(AppError, match="仅支持人民币"):
        await upsert_shipment(session, parsed["records"][0], now=NOW)
    assert db.query(JstShipment).count() == 0


def test_performance_requires_confirmed_return_not_cash_receipt():
    from app.modules.order.jst_after_sales import performance_refund

    case = dict(status="Confirmed", type="普通退货", refund_amount="644", buyer_received_refund=None)
    for kind in ("普通退货", "拒收退货", "仅退款", "退货退款"):
        assert performance_refund(dict(case, type=kind)) == Decimal("644")
    for change in (dict(type="换货"), dict(type="补发"), dict(type="其它"), dict(status="Cancelled"),
                   dict(status="WaitConfirm"), dict(currency="USD"), dict(refund_amount="NaN"),
                   dict(refund_amount=None), dict(refund_amount="-1"), dict(refund_amount="0")):
        assert performance_refund({**case, **change}) is None


@pytest.mark.anyio
async def test_returns_restate_original_month_once_and_reverse(bench):
    from app.modules.order.jst_after_sales import import_after_sales
    from app.modules.shipment.service import _board_amounts

    db, session, users = bench
    first = shipment(db, 11, oid=6406651, status="Confirmed", created="2026-11-01 10:00:00", amount="10000")
    later = shipment(db, 12, oid=6406651, status="Confirmed", created="2026-11-04 10:00:00", amount="5680")
    db.commit()
    case = dict(order_id="6406651", status="Confirmed", type="普通退货", modified_at="2026-12-14 14:03:35")
    cases = [dict(case, case_id="1481284123", refund_amount="644"),
             dict(case, case_id="1481284117", refund_amount="2744"),
             dict(case, case_id="3", type="换货", refund_amount="118")]
    for _ in range(2):
        await import_after_sales(session, cases, captured_at=NOW)
        db.commit()
    async def total(period):
        return (await goals.overview(session, users[2], period))["rows"][0]["known_amount"]

    assert await total("2026-11") == "12292.00"
    assert await total("2026-12") == "0.00"
    assert (await _board_amounts(session, [later]))[0][later.id] == 5680
    assert (await _board_amounts(session, [first]))[0][first.id] == 6612
    assert first.pay_amount == 10000
    await import_after_sales(session, [dict(cases[0], status="Cancelled", modified_at="2026-12-15 11:00:00")],
                             captured_at=NOW)
    await import_after_sales(session, cases, captured_at=NOW)
    db.commit()
    assert await total("2026-11") == "12936.00"


@pytest.mark.anyio
async def test_supply_refunds_on_parent_and_split_children(bench):
    from app.modules.order.jst_after_sales import import_after_sales

    db, session, users = bench
    for child in (701, 702):
        shipment(db, child, oid=child, supply=True, status="Confirmed")
        db.add(JstOrder(order_id=child, ordered_at=NOW, synced_at=NOW, payload={"original_order_id": 700}))
    db.add(JstOrder(order_id=700, ordered_at=NOW, synced_at=NOW,
                    payload={"channel": "供销分销", "amount": "100", "paid_amount": "12998.70"}))
    db.commit()
    await import_after_sales(session, [
        dict(order_id=str(i), case_id=str(i), type="仅退款", status="Confirmed", refund_amount="10")
        for i in (700, 701, 702)], captured_at=NOW)
    db.commit()
    view = await goals.overview(session, users[1], "2026-12")
    assert view["supply"]["known_amount"] == "70.00"


@pytest.mark.anyio
async def test_replacement_shipments_do_not_raise_goals(bench):
    db, session, users = bench
    shipment(db, 10, amount="118")
    shipment(db, 11, amount="118").order_type = "换货订单"
    shipment(db, 12, amount="0").order_type = "补发订单"
    shipment(db, 13, supply=True).order_type = "补发订单,供销Plus"
    db.commit()
    view = await goals.overview(session, users[1], "2026-12")
    assert view["supply"]["shipment_count"] == 0
    assert [item["amount"] for item in view["details"]] == ["118.00"]


@pytest.mark.anyio
async def test_goal_snapshot_miss_reprices_only_related_batches(bench, monkeypatch):
    from app.modules.analytics import performance_snapshot as snap
    from app.modules.shipment import service as shipments

    db, session, users = bench
    shipment(db, 101, oid=500)
    shipment(db, 102, oid=600)
    shipment(db, 103, owner=4)
    db.commit()
    cached = await snap.build(session, NOW)
    shipment(db, 104, oid=500)
    shipment(db, 105, created="2026/12/10")
    shipment(db, 106, created="2026-11-31 11:00:00")
    db.commit()
    baseline = await goals.overview(session, users[2], "2026-12")
    monkeypatch.setattr(snap, "_current", cached)
    calculate = shipments._board_amounts
    seen = []

    async def observe(session, rows):
        seen.extend(row.io_id for row in rows)
        return await calculate(session, rows)

    monkeypatch.setattr(shipments, "_board_amounts", observe)
    result = await goals.overview(session, users[2], "2026-12")
    assert sorted(seen) == [101, 104, 105]
    assert result["rows"] == baseline["rows"]
    assert sorted(result["details"], key=lambda d: d["io_id"]) == sorted(
        baseline["details"], key=lambda d: d["io_id"])
    assert result["rows"][0]["missing_date_count"] == 1

@pytest.mark.anyio
@pytest.mark.parametrize("amount", [None, "1020.50"])
async def test_independent_week(bench, amount):
    db, session, users = bench
    plan = await draft(bench)
    assert not plan.target_snapshot
    await planning.save(session, users[2], plan.id, PlanSave(
        expected_version=plan.version, weekly_amount=amount,
        items=[PlanItem(id="manual", title="跟进客户", due_date=WEEK)]))
    assert db.query(Task).count() == 0
    await submit_issue(bench, plan)
    result = await planning.serialize(session, plan)
    assert result["weekly_amount"] == amount and result["target_snapshot"] == {}
    assert db.query(Task).count() == 1 and db.query(SalesTarget).count() == 0


@pytest.mark.anyio
async def test_week_amount_survives_refresh_and_can_be_cleared(bench):
    _, session, users = bench
    plan = await draft(bench)
    await planning.save(session, users[2], plan.id, PlanSave(
        expected_version=plan.version, weekly_amount="1234.56", items=[]))
    await goal(bench)
    plan = await planning.generate(session, users[1], PlanGenerate(
        owner_id=2, week_start=WEEK, expected_version=plan.version))
    result = await planning.serialize(session, plan)
    assert result["weekly_amount"] == "1234.56"
    assert set(result["target_snapshot"]) == {"2026-12"}
    await planning.save(session, users[2], plan.id, PlanSave(
        expected_version=plan.version, weekly_amount=None, items=[]))
    assert (await planning.serialize(session, plan))["weekly_amount"] is None


@pytest.mark.parametrize("invalid", ["-1", "0.001", "NaN", "100000000000000"])
def test_invalid_week_amount(invalid):
    with pytest.raises(ValueError):
        PlanSave(expected_version=1, items=[], weekly_amount=invalid)


@pytest.mark.anyio
@pytest.mark.parametrize("archived,days,eligible", [(True, 1, False), (False, -1, False), (False, 0, True)])
async def test_weekly_quote_suggestion_requires_active_quote_at_start(bench, archived, days, eligible):
    db, session, users = bench
    db.add(Quote(id=12, quote_no="Q12", customer_id=10, owner_id=2, status="sent",
                 archived=archived, valid_until=WEEK + timedelta(days=days)))
    db.commit()
    rows = await planning._candidates(session, users[2], WEEK)
    assert any(row.get("quote_id") == 12 for row in rows) is eligible


@pytest.mark.anyio
@pytest.mark.parametrize("status", ["WaitConfirm", "Confirmed"])
async def test_claim_moves_offline_amount_once_on_next_goal_read(bench, status):
    from app.modules.shipment.router import QueueClaim, claim_queue_shipment

    db, session, users = bench
    row = shipment(db, 1001, owner=None, amount="123.45", status=status)
    row.customer_id = 10
    db.commit()

    async def totals():
        data = await goals.overview(session, users[1], "2026-12")
        amounts = {item["user_id"]: item["known_amount"] for item in data["rows"]}
        return amounts[None], amounts[2], (data["unassigned"] or {}).get("known_amount", "0.00")

    assert await totals() == ("123.45", "0.00", "123.45")
    def actor(uid):
        return CurrentUser(db.get(User, uid), {"order:view", "customer:update"}, [], "self")

    body = QueueClaim(kind="owner")
    await claim_queue_shipment(row.id, body, user=actor(2), session=session)
    assert await totals() == ("123.45", "123.45", "0.00")
    for uid in (2, 4):
        with pytest.raises(AppError) as error:
            await claim_queue_shipment(row.id, body, user=actor(uid), session=session)
        assert error.value.http_status in (403, 409)
    assert row.sales_owner_id == 2
    assert await totals() == ("123.45", "123.45", "0.00")
