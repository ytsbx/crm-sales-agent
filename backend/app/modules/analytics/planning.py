"""基于真实客户的周计划，审批前不创建任务；任务终态也占去重位。"""
from datetime import UTC, date, datetime, timedelta
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select

from app.core.audit import write_audit
from app.core.data_scope import ensure_in_scope
from app.core.deps import CurrentUser
from app.core.errors import AppError, ErrorCode
from app.core.timebase import business_day_end, business_day_start, today_business, to_business
from app.modules.analytics import jst_goals
from app.modules.analytics.model import SalesTarget
from app.modules.analytics.planning_model import SalesWeekPlan
from app.modules.customer.model import Customer, CustomerFollower
from app.modules.customer.visibility import assert_customer_in_scope
from app.modules.quote.model import Quote
from app.modules.task.locking import lock_customers
from app.modules.task.model import Task
from app.modules.task.refs import normalize_task_refs
from app.modules.task.scanning import _advisory_scan_lock
from app.modules.user.model import User
from app.modules.user.service import get_user_roles_and_permissions, resolve_data_scope


def monday(day):
    return day - timedelta(days=day.weekday())


def check_week(day):
    if day != monday(day):
        raise AppError(ErrorCode.PARAM_ERROR, "请选择周一作为周计划起始日", 422)
    if abs((day - monday(today_business())).days) > 370:
        raise AppError(ErrorCode.PARAM_ERROR, "周计划日期超出一年范围", 422)


async def _validate_refs(session, viewer, refs):
    if refs.get("quote_id") and "admin" not in viewer.roles and not viewer.has("quote:view"):
        raise AppError(ErrorCode.FORBIDDEN, "计划员工没有查看关联报价的权限", 403)
    return await normalize_task_refs(session, viewer, refs, strict=True)


async def owner_context(session, actor, owner_id):
    if "admin" not in actor.roles and not {"customer:view", "task:view"}.issubset(actor.permissions):
        raise AppError(ErrorCode.FORBIDDEN, "周计划需客户和任务查看权限", 403)
    if owner_id != actor.id:
        jst_goals.require_manager(actor)
    await ensure_in_scope(session, actor, owner_id=owner_id, label="计划员工")
    person = await session.get(User, owner_id)
    if person is None or person.status != "active":
        raise AppError(ErrorCode.PARAM_ERROR, "计划员工不存在或已停用", 422)
    roles, permissions = await get_user_roles_and_permissions(session, owner_id)
    ctx = CurrentUser(person, permissions, [role.code for role in roles], resolve_data_scope(roles))
    if "admin" not in ctx.roles and not {"customer:view", "task:view"}.issubset(ctx.permissions):
        raise AppError(ErrorCode.FORBIDDEN, "计划员工需具备客户和销售任务查看权限", 403)
    return ctx


async def _target_snapshot(session, actor, owner_id, week):
    # 跨月周保留两个月目标依据，不能把下月行动算在本月目标上。
    periods = sorted({(week + timedelta(days=offset)).strftime("%Y-%m") for offset in range(7)})
    result = {}
    for period in periods:
        row = await jst_goals.person_goal(session, actor, period, owner_id, require_target=True)
        if row is None or row["target_amount"] is None:
            continue
        result[period] = {key: row[key] for key in ("target_id", "target_amount", "updated_at", "known_amount", "complete", "remaining_amount")}
    return result


# 周金额跟随计划版本保存在目标快照中，不参与月度目标校验。
WEEK_AMOUNT = "_weekly_amount"


def _monthly_targets(plan):
    return {k: v for k, v in plan.target_snapshot.items() if k != WEEK_AMOUNT}


def _preserve_week_amount(plan, snapshot):
    if WEEK_AMOUNT in plan.target_snapshot:
        snapshot[WEEK_AMOUNT] = plan.target_snapshot[WEEK_AMOUNT]
    return snapshot


async def targets_changed(session, plan, *, lock=False):
    for period, snapshot in sorted(_monthly_targets(plan).items()):
        stmt = select(SalesTarget).where(SalesTarget.id == snapshot["target_id"]).execution_options(populate_existing=True)
        if lock:
            stmt = stmt.with_for_update()
        target = (await session.scalars(stmt)).first()
        if (target is None or target.deleted_at is not None or target.assess_basis != jst_goals.BASIS
                or target.user_id != plan.owner_id or target.period != period
                or jst_goals.money(target.sales_target) != snapshot["target_amount"]
                or (target.updated_at or target.created_at).isoformat() != snapshot["updated_at"]):
            return True
    return False


def _event(plan, actor, action):
    plan.history = (plan.history or []) + [{"version": plan.version, "status": plan.status,
        "action": action, "operator_id": actor.id, "at": datetime.now(UTC).isoformat(),
        "items": plan.items, "target_snapshot": plan.target_snapshot, "review_note": plan.review_note}]


async def _audit(session, actor, plan, action):
    await write_audit(session, operator_id=actor.id, business_type="sales_week_plan", business_id=plan.id,
        action=action, after={"version": plan.version, "status": plan.status,
            "items": plan.items, "target_snapshot": plan.target_snapshot, "review_note": plan.review_note})


async def load_plan(session, actor, plan_id, *, lock=False):
    stmt = select(SalesWeekPlan).where(SalesWeekPlan.id == plan_id)
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    plan = (await session.scalars(stmt)).first()
    if plan is None:
        raise AppError(ErrorCode.NOT_FOUND, "周计划不存在", 404)
    await owner_context(session, actor, plan.owner_id)
    return plan


def _version(plan, expected):
    if plan.version != expected:
        raise AppError(ErrorCode.VERSION_CONFLICT, "周计划已被修改，请刷新后重试", 409)


async def serialize(session, plan, *, actor=None, include_history=True):
    task_ids = {i["task_id"] for i in plan.items if i.get("task_id")}
    states = dict((await session.execute(select(Task.id, Task.status).where(
        Task.id.in_(task_ids), Task.owner_id == plan.owner_id))).all()) if task_ids else {}
    visible_items = []
    for item in plan.items:
        visible = {**item, "task_status": states.get(item.get("task_id"), "unavailable") if item.get("task_id") else None}
        if actor is not None:
            try:
                if item.get("quote_id") and "admin" not in actor.roles and not actor.has("quote:view"):
                    raise AppError(ErrorCode.FORBIDDEN, "无报价查看权限", 403)
                await normalize_task_refs(session, actor,
                    {"customer_id": item.get("customer_id"), "quote_id": item.get("quote_id")}, strict=True)
            except AppError:
                visible = {"id": item["id"], "title": "关联业务对象已不可见，请主管处理", "reason": "权限或客户归属已变化",
                    "customer_id": None, "quote_id": None, "due_date": item["due_date"],
                    "priority": item["priority"], "action": item["action"], "restricted": True}
        visible_items.append(visible)
    return {"id": plan.id, "owner_id": plan.owner_id, "week_start": plan.week_start.isoformat(),
        "status": plan.status, "version": plan.version,
        "items": visible_items,
        "weekly_amount": plan.target_snapshot.get(WEEK_AMOUNT),
        "target_snapshot": _monthly_targets(plan), "target_changed": await targets_changed(session, plan),
        "generation_note": plan.generation_note, "review_note": plan.review_note,
        "reviewed_by": plan.reviewed_by, "issued_at": plan.issued_at.isoformat() if plan.issued_at else None,
        "history": [{key: event.get(key) for key in ("version", "status", "action", "operator_id", "at")}
                    for event in plan.history] if include_history else [],
        "completed_count": sum(item.get("task_status") == "done" for item in visible_items)}


async def get_week(session, actor, week, *, with_people=False):
    check_week(week)
    await owner_context(session, actor, actor.id)
    scope = await jst_goals.owner_scope(session, actor)
    stmt = select(SalesWeekPlan).where(SalesWeekPlan.week_start == week).order_by(SalesWeekPlan.owner_id)
    if scope is not None:
        stmt = stmt.where(SalesWeekPlan.owner_id.in_(scope))
    plans = list((await session.scalars(stmt)).all())
    items = [await serialize(session, plan, actor=actor) for plan in plans]
    if with_people:
        return {"plans": items, "can_manage": jst_goals.manager(actor),
                "people": await jst_goals.active_people(session, scope)}
    return items


async def _candidates(session, owner, week):
    end = week + timedelta(days=7)
    # 每人只从本人有效跟进客户选，主管看到的其他客户不混入销售员计划。
    customers = list((await session.scalars(select(Customer).join(CustomerFollower,
        CustomerFollower.customer_id == Customer.id).where(CustomerFollower.user_id == owner.id,
        CustomerFollower.deleted_at.is_(None), Customer.deleted_at.is_(None),
        Customer.pool_status == "private", Customer.status == "active").distinct()
        .order_by(Customer.last_followup_at.asc().nullsfirst(), Customer.id).limit(100))).all())
    customer_ids = {customer.id for customer in customers}
    # 已有未完成任务优先复用；不能另外造一条同客户的泛跟进任务。
    existing = list((await session.scalars(select(Task).where(Task.owner_id == owner.id,
        Task.status.in_(("pending", "doing"))).order_by(Task.due_at.asc().nullslast(), Task.id).limit(100))).all())
    covered = {task.customer_id for task in existing if task.customer_id is not None}
    first_day = max(week, today_business())
    if first_day >= end:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "历史周计划只能查看，不能生成待办", 422)
    days = [week + timedelta(days=i) for i in range(5) if week + timedelta(days=i) >= first_day]
    if not days:
        days = [first_day]  # 周末不把任务回填到已过去的工作日。
    candidates = []
    for task in existing:
        if task.due_at is not None and to_business(task.due_at).date() >= end:
            continue
        try:
            await _validate_refs(session, owner, {"customer_id": task.customer_id, "quote_id": task.quote_id})
        except AppError:
            continue
        candidates.append({"candidate": f"task:{task.id}", "title": task.title,
            "customer_id": task.customer_id, "quote_id": task.quote_id,
            "action": "quote_followup" if task.quote_id else "followup" if task.customer_id else "manual",
            "reason": "已有未完成任务，复用原任务，不重复派发", "priority": task.priority,
            "due_date": max(first_day, to_business(task.due_at).date()).isoformat() if task.due_at else days[0].isoformat(),
            "task_id": task.id})
    if "admin" in owner.roles or owner.has("quote:view"):
        quotes = list((await session.scalars(select(Quote).where(Quote.owner_id == owner.id,
            Quote.customer_id.in_(customer_ids), Quote.status == "sent", Quote.deleted_at.is_(None),
            Quote.archived.is_not(True), (Quote.valid_until.is_(None) | (Quote.valid_until >= first_day)))
            .order_by(Quote.updated_at, Quote.id).limit(20))).all())
        for quote in quotes:
            if quote.customer_id in covered:
                continue
            candidates.append({"candidate": f"quote:{quote.id}", "title": f"跟进已发送报价 {quote.quote_no}",
                "customer_id": quote.customer_id, "quote_id": quote.id, "action": "quote_followup",
                "reason": "报价已发送，尚无客户接受结果", "priority": "high", "due_date": days[0].isoformat()})
            covered.add(quote.customer_id)
    for customer in customers:
        if customer.id in covered:
            continue
        if customer.last_followup_at and (today_business() - to_business(customer.last_followup_at).date()).days < 7:
            continue
        day = days[len(candidates) % len(days)]
        candidates.append({"candidate": f"customer:{customer.id}", "title": f"跟进客户：{customer.name}"[:200],
            "customer_id": customer.id, "quote_id": None, "action": "followup", "priority": "normal",
            "due_date": day.isoformat(), "reason": "近期缺少跟进记录，请先核实沟通进展，再确认采购需求"})
        if len(candidates) >= 20:
            break
    return candidates[:50]


async def generate(session, actor, payload):
    check_week(payload.week_start)
    owner = await owner_context(session, actor, payload.owner_id)
    await _advisory_scan_lock(session, f"sales-plan:{owner.id}:{payload.week_start}")
    plan = (await session.scalars(select(SalesWeekPlan).where(SalesWeekPlan.owner_id == owner.id,
        SalesWeekPlan.week_start == payload.week_start).with_for_update().execution_options(populate_existing=True))).first()
    if plan is not None:
        if payload.expected_version is None:
            return plan  # 自动生成/重复点击不覆盖主管已修改的草稿。
        _version(plan, payload.expected_version)
        if plan.status != "draft":
            raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "待审核或已派发计划不能重新生成，请先退回或新建调整版", 409)
    snapshot = await _target_snapshot(session, actor, owner.id, payload.week_start)
    candidates = await _candidates(session, owner, payload.week_start)
    from app.modules.analytics.planning_ai import prioritize
    candidates, note = await prioritize(candidates, snapshot)
    locked_items = [item for item in (plan.items if plan else []) if item.get("task_id")]
    locked_keys = {(i.get("customer_id"), i.get("quote_id"), i["action"]) for i in locked_items}
    items = list(locked_items)
    for candidate in candidates:
        if (candidate.get("customer_id"), candidate.get("quote_id"), candidate["action"]) in locked_keys:
            continue
        identity = candidate.pop("candidate")
        item_id = str(uuid5(NAMESPACE_URL, f"sales-plan:{owner.id}:{payload.week_start}:{identity}"))
        items.append({"id": item_id, **candidate})
    if plan is None:
        plan = SalesWeekPlan(owner_id=owner.id, week_start=payload.week_start, status="draft", version=1,
                             items=[], target_snapshot={}, history=[], created_by=actor.id)
        session.add(plan)
    else:
        _event(plan, actor, "regenerate")
        plan.version += 1
    plan.items, plan.target_snapshot, plan.generation_note = items, _preserve_week_amount(plan, snapshot), note
    await session.flush()
    await _audit(session, actor, plan, "generate")
    return plan


async def save(session, actor, plan_id, payload):
    plan = await load_plan(session, actor, plan_id, lock=True)
    _version(plan, payload.expected_version)
    if plan.status not in ("draft", "pending") or (plan.status == "pending" and not jst_goals.manager(actor)):
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "当前计划不能编辑，请先退回或新建调整版", 409)
    owner = await owner_context(session, actor, plan.owner_id)
    if len({item.id for item in payload.items}) != len(payload.items):
        raise AppError(ErrorCode.PARAM_ERROR, "计划明细编号重复", 422)
    old = {item["id"]: item for item in plan.items}
    items = []
    await lock_customers(session, [item.customer_id for item in payload.items])
    for item in payload.items:
        data = item.model_dump(mode="json")
        if not plan.week_start <= item.due_date < plan.week_start + timedelta(days=7):
            raise AppError(ErrorCode.PARAM_ERROR, "任务日期必须位于本周内", 422)
        prior = old.get(item.id)
        if prior and prior.get("task_id"):
            if any(data.get(key) != prior.get(key) for key in data):
                raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "已关联任务请到销售任务中调整，不能覆盖派发历史", 409)
            items.append(prior)
        else:
            await _validate_refs(session, owner, {"customer_id": item.customer_id, "quote_id": item.quote_id})
            if item.customer_id:
                await assert_customer_in_scope(session, owner, await session.get(Customer, item.customer_id))
            items.append(data)
    if any(item.get("task_id") and item["id"] not in {i.id for i in payload.items} for item in plan.items):
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "已关联任务不能从计划历史中删除", 409)
    _event(plan, actor, "edit")
    if "weekly_amount" in payload.model_fields_set:
        snapshot = _monthly_targets(plan)
        if payload.weekly_amount is not None:
            snapshot[WEEK_AMOUNT] = format(payload.weekly_amount, ".2f")
        plan.target_snapshot = snapshot
    plan.items, plan.version = items, plan.version + 1
    await _audit(session, actor, plan, "edit")
    return plan


async def action(session, actor, plan_id, verb, payload):
    plan = await load_plan(session, actor, plan_id, lock=True)
    if verb == "issue" and plan.status == "issued":
        return plan  # 审核派发重试只返回原任务。
    _version(plan, payload.expected_version)
    if verb == "submit":
        if plan.status != "draft" or not plan.items:
            raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "只有包含任务的草稿可以提交审核", 422)
        if await targets_changed(session, plan, lock=True):
            raise AppError(ErrorCode.VERSION_CONFLICT, "月目标已变化，请重新生成计划依据后提交", 409)
        _event(plan, actor, verb)
        plan.status = "pending"
    elif verb == "return":
        jst_goals.require_manager(actor)
        if plan.status != "pending" or not payload.note.strip():
            raise AppError(ErrorCode.PARAM_ERROR, "请填写退回原因，且只能退回待审核计划", 422)
        _event(plan, actor, verb)
        plan.status, plan.review_note = "draft", payload.note.strip()
    elif verb == "revise":
        jst_goals.require_manager(actor)
        if plan.status != "issued":
            raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "只有已派发计划可以新建调整版", 409)
        _event(plan, actor, verb)
        plan.status = "draft"
        # 已派发明细只读，调整版用于明确增补，不修改完成历史。
        plan.target_snapshot = _preserve_week_amount(plan, await _target_snapshot(session, actor, plan.owner_id, plan.week_start))
    elif verb == "issue":
        jst_goals.require_manager(actor)
        if plan.status != "pending":
            raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "请先提交主管审核再派发", 409)
        if await targets_changed(session, plan, lock=True):
            raise AppError(ErrorCode.VERSION_CONFLICT, "月目标已变化，请退回并更新计划依据，不能按旧目标派发", 409)
        await _issue(session, actor, plan)
        _event(plan, actor, verb)
        plan.status, plan.reviewed_by, plan.issued_at = "issued", actor.id, datetime.now(UTC)
        plan.review_note = payload.note.strip()
    else:
        raise AppError(ErrorCode.PARAM_ERROR, "未知计划操作", 422)
    plan.version += 1
    await session.flush()
    await _audit(session, actor, plan, verb)
    return plan


async def _issue(session, actor, plan):
    owner = await owner_context(session, actor, plan.owner_id)
    await _advisory_scan_lock(session, f"sales-plan-issue:{plan.owner_id}:{plan.week_start}")
    await lock_customers(session, [item.get("customer_id") for item in plan.items])
    issued = []
    created_tasks = []
    for original in plan.items:
        item = dict(original)
        refs, _ = await _validate_refs(session, owner,
            {"customer_id": item.get("customer_id"), "quote_id": item.get("quote_id")})
        if item.get("task_id"):
            task = (await session.scalars(select(Task).where(Task.id == item["task_id"])
                .with_for_update().execution_options(populate_existing=True))).first()
            if (task is None or task.owner_id != owner.id or task.customer_id != refs.get("customer_id")
                    or task.quote_id != refs.get("quote_id")):
                raise AppError(ErrorCode.VERSION_CONFLICT, "关联任务已变化，请刷新核对，不重新派发", 409)
        else:
            # 来源键基于稳定明细，与终态无关。并发由计划行锁+唯一索引兜底。
            key = f"sales-plan:{plan.id}:{item['id']}"
            task = (await session.scalars(select(Task).where(Task.source_key == key)
                .with_for_update().execution_options(populate_existing=True))).first()
            if task is None:
                # 与手工/自动任务按实际业务对象和动作匹配，不按标题；终态也占本周期。
                stmt = select(Task).where(Task.owner_id == owner.id,
                    Task.customer_id == refs.get("customer_id"), Task.quote_id == refs.get("quote_id"),
                    Task.task_type == ("followup" if item["action"] != "manual" else "plan_action"),
                    Task.due_at >= business_day_start(plan.week_start.year, plan.week_start.month, plan.week_start.day),
                    Task.due_at < business_day_start((plan.week_start + timedelta(days=7)).year,
                        (plan.week_start + timedelta(days=7)).month, (plan.week_start + timedelta(days=7)).day))
                if refs.get("customer_id") is not None or refs.get("quote_id") is not None:
                    task = (await session.scalars(stmt.order_by(Task.id).limit(1).with_for_update()
                        .execution_options(populate_existing=True))).first()
            if task is None:
                due = date.fromisoformat(item["due_date"])
                if due < today_business():
                    raise AppError(ErrorCode.PARAM_ERROR, "有待派发任务日期已经过去，请先调整日期", 422)
                task = Task(title=item["title"], owner_id=owner.id,
                    customer_id=refs.get("customer_id"), quote_id=refs.get("quote_id"),
                    task_type="followup" if item["action"] != "manual" else "plan_action",
                    due_at=business_day_end(due), priority=item["priority"], status="pending",
                    source="agent", source_key=key, source_business_type="sales_week_plan", source_business_id=plan.id)
                session.add(task)
                await session.flush()
                from app.modules.task.router import _sync_next_followup
                await _sync_next_followup(session, task)
                created_tasks.append(task)
            item["task_id"] = task.id
        issued.append(item)
    plan.items = issued
    if created_tasks:
        from app.modules.notification.service import notify
        await notify(session, user_id=owner.id, type_="task", title="周计划已确认派发",
            content=f"本次新增 {len(created_tasks)} 项任务，可在每日待办办理。", business_type="task",
            business_id=created_tasks[0].id,
            channel_settings_override={"inapp_enabled": True, "wecom_enabled": False})
