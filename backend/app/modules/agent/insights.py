"""Agent 专用分析（03-API §37 Specialized）。

## 为什么这些接口不等于"调一次大模型"

`/agent/risk-analysis`（回款风险）算的是**逾期金额、逾期天数、集中度**；
`/agent/followup-suggestion`（跟进建议）算的是**多久没联系、有没有逾期任务**。
这些是**确定性的事实**，有标准答案，不该依赖大模型（也不该在
`DEEPSEEK_API_KEY` 没配时整个功能不可用）。

所以这里的口径是：

- **`analysis` 是主体**：本地确定性计算，永远可用，可测试、可复现；
- **`commentary` 是可选增强**：模型配了就给一段叙述，没配就是 `None` 并说明原因
  （生成逻辑见 `commentary.py`，本文件只管算事实）。

这样"回款风险"这种功能在没配模型的部署里照样能报警，
而配了模型的地方多一层人话解释 —— 而不是把核心能力绑在外部服务上。
"""

from datetime import UTC, datetime
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.data_scope import ensure_in_scope, scoped_owner_ids
from app.core.errors import AppError, ErrorCode
from app.core.timebase import today_business, to_business
from app.modules.customer.model import Customer
from app.modules.opportunity.model import Opportunity, OpportunityStage
from app.modules.order.model import SalesOrder
from app.modules.payment import service as payment_service
from app.modules.payment.model import ReceivablePlan
from app.modules.task.model import Task

ZERO = Decimal(0)


def _f(value) -> Decimal | None:
    if value is None:
        return None
    # 批8：HALF_UP 两位口径不变（B16-02），出口保留 Decimal 不再经 float。
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


async def _opportunity_items(session: AsyncSession, opportunity_id: int):
    """取商机需求明细（ORM 对象，不是序列化 dict）。

    调用方要拿 `sku_id` / `quantity` 去核价，dict 形态还得再解一遍字段名，
    直接用 ORM 更直接（`opp_service.list_items` 是给接口返回用的）。
    """
    from app.modules.opportunity.model import OpportunityItem

    return list(
        (
            await session.execute(
                select(OpportunityItem)
                .where(OpportunityItem.opportunity_id == opportunity_id, OpportunityItem.archived_at.is_(None))
                .order_by(OpportunityItem.id.asc())
            )
        ).scalars().all()
    )


async def _visible_order_ids(session: AsyncSession, user) -> list[int] | None:
    """当前用户可见的订单 id；None 表示不限（数据范围 all）。

    应收/回款/订单都没有自己的负责人口径，统一跟着订单的 owner_id 走
    （与 payment 模块一致）。
    """
    owner_ids = await scoped_owner_ids(session, user)
    if owner_ids is None:
        return None
    stmt = select(SalesOrder.id)
    if owner_ids:
        stmt = stmt.where(SalesOrder.owner_id.in_(owner_ids))
    else:
        stmt = stmt.where(SalesOrder.id < 0)
    return list((await session.execute(stmt)).scalars().all())


def _is_overdue(due_at, today) -> bool:
    """这条待办逾期了吗（按**业务日期**比，§9.10）。

    原来写 `due_at.date() < today`：`.date()` 取的是 **UTC** 日期，而 `due_at` 是
    timestamptz（库里存 UTC）。北京时间凌晨那 8 小时里，"今天到期"会被算成
    "昨天到期"，凭空多出一条"有 N 个任务已逾期"的结论。
    """
    if due_at is None:
        return False
    return to_business(due_at).date() < today


async def _visible_open_tasks(
    session: AsyncSession,
    user,
    *,
    customer_id: int | None = None,
    lead_id: int | None = None,
    opportunity_id: int | None = None,
    limit: int | None = None,
) -> list[Task] | None:
    """某个业务对象下**当前用户看得见**的未办完待办。

    §9.1 复审（第九批复验）：客户摘要 / 跟进建议 / 商机分析原来是各写一遍
    `select(Task).where(<对象>_id == X, status in ...)`，**都只判了 `task:view`、
    没按负责人收范围** —— 于是"业务对象在范围内"又成了一条绕过任务模块的通道：
    只管自己数据的销售，能通过 AI 摘要读到**别人负责**的待办标题，而同一个客户的
    概览页与 `/customers/{id}/tasks` 却正确地什么也不给（同一份响应里自相矛盾）。

    现在三处共用这一份，口径与 `customer/router.py::/customers/{id}/tasks`、
    `customer/service.py::customer_overview` 完全一致（`scoped_owner_ids`）。

    返回 `None` 表示**没有 `task:view` 权限**（"看不到" ≠ "一条都没有"）；
    返回 `[]` 表示有权限、但这个对象名下确实没有你看得见的未办完待办。
    """
    if not ("admin" in getattr(user, "roles", []) or user.has("task:view")):
        return None

    conditions = [Task.status.in_(("pending", "doing"))]
    if customer_id is not None:
        conditions.append(Task.customer_id == customer_id)
    if lead_id is not None:
        conditions.append(Task.lead_id == lead_id)
    if opportunity_id is not None:
        conditions.append(Task.opportunity_id == opportunity_id)

    stmt = select(Task).where(*conditions)
    owner_ids = await scoped_owner_ids(session, user)
    if owner_ids is not None:
        # 范围不是 all 时按负责人收；`[]`（有权限但一个人都看不到）用恒假条件，
        # 不用 `in_([])` —— 后者在不同库上的语义不直观，恒假更直白。
        stmt = stmt.where(Task.owner_id.in_(owner_ids) if owner_ids else Task.id < 0)
    # 排序要可移植：`.nulls_last()` 是 PG 专有写法，本项目 `task/router.py:159`
    # 已经踩过（换库即 500）。改成"先排没有截止时间的、再按时间升序"。
    stmt = stmt.order_by(Task.due_at.is_(None).asc(), Task.due_at.asc())
    if limit is not None:
        stmt = stmt.limit(limit)
    return list((await session.execute(stmt)).scalars().all())


# ---------------------------------------------------------------------------
# 回款风险（03-API §37 POST /agent/risk-analysis）
# ---------------------------------------------------------------------------

async def receivable_risk(session: AsyncSession, user, *, order_id: int | None = None) -> dict:
    """回款风险分析：逾期节点、逾期金额、客户集中度。

    这是**确定性**风险：一个节点过了到期日还没收齐，就是逾期，
    不需要模型判断。模型只负责把它讲成人话。
    """
    today = today_business()
    visible = await _visible_order_ids(session, user)

    stmt = select(ReceivablePlan).join(SalesOrder, SalesOrder.id == ReceivablePlan.order_id).where(
        ReceivablePlan.status != "cancelled", SalesOrder.status != "cancelled"
    )
    if order_id is not None:
        order = await session.get(SalesOrder, order_id)
        if order is None:
            raise AppError(ErrorCode.NOT_FOUND, "订单不存在", 404)
        await ensure_in_scope(session, user, owner_id=order.owner_id, label="订单")
        stmt = stmt.where(ReceivablePlan.order_id == order_id)
    elif visible is not None:
        stmt = stmt.where(ReceivablePlan.order_id.in_(visible))

    plans = (await session.execute(stmt)).scalars().all()

    received_map = await payment_service.confirmed_amounts(session, [p.id for p in plans])
    orders_stmt = select(SalesOrder.id).where(SalesOrder.status != "cancelled")
    if order_id is not None:
        orders_stmt = orders_stmt.where(SalesOrder.id == order_id)
    elif visible is not None:
        orders_stmt = orders_stmt.where(SalesOrder.id.in_(visible))
    order_ids = (await session.execute(orders_stmt)).scalars().all()
    cash = await payment_service.allocation_totals(session, order_ids)
    overdue: list[dict] = []
    upcoming: list[dict] = []
    overdue_amount = ZERO
    open_amount = ZERO

    # 逾期判定走全项目唯一判据（2026-10-13 口径：到期未收齐即逾期，
    # 收过部分款也算）—— 与报表、审批条件同一份逻辑
    from app.modules.payment.service import is_plan_overdue

    for plan in plans:
        received = received_map.get(plan.id, ZERO)
        remaining = (plan.amount or ZERO) - received
        if remaining <= 0:
            continue
        open_amount += remaining
        item = {
            "plan_id": plan.id,
            "order_id": plan.order_id,
            "plan_name": plan.plan_name,
            "due_date": plan.due_date,
            "amount": _f(plan.amount),
            "received_amount": _f(received),
            "remaining_amount": _f(remaining),
        }
        # 逾期判定走全项目唯一判据（2026-10-13 口径：到期未收齐即逾期，
        # 收过部分款也算）—— 与报表、审批条件同一份逻辑
        if is_plan_overdue(
            status=plan.status, balance=remaining, due_date=plan.due_date, today=today
        ):
            item["overdue_days"] = (today - plan.due_date).days
            overdue_amount += remaining
            overdue.append(item)
        else:
            item["days_until_due"] = (plan.due_date - today).days
            upcoming.append(item)

    overdue.sort(key=lambda row: -row["overdue_days"])
    upcoming.sort(key=lambda row: row["days_until_due"])

    # 客户集中度：未收金额里最大的一家占多少 —— 单一客户欠太多本身就是风险
    concentration = None
    if open_amount > 0:
        by_order = {}
        for plan in plans:
            received = received_map.get(plan.id, ZERO)
            remaining = (plan.amount or ZERO) - received
            if remaining > 0:
                by_order[plan.order_id] = by_order.get(plan.order_id, ZERO) + remaining
        if by_order:
            order_ids = list(by_order)
            customer_rows = (
                await session.execute(
                    select(SalesOrder.id, SalesOrder.customer_id).where(
                        SalesOrder.id.in_(order_ids)
                    )
                )
            ).all()
            cust_of = {int(oid): cid for oid, cid in customer_rows}
            by_customer: dict[int, Decimal] = {}
            for oid, amount in by_order.items():
                cid = cust_of.get(oid)
                if cid is not None:
                    by_customer[cid] = by_customer.get(cid, ZERO) + amount
            if by_customer:
                top_cid, top_amount = max(by_customer.items(), key=lambda kv: kv[1])
                name = (
                    await session.execute(
                        select(Customer.name).where(Customer.id == top_cid)
                    )
                ).scalar_one_or_none()
                concentration = {
                    "customer_id": top_cid,
                    "customer_name": name,
                    "amount": _f(top_amount),
                    "ratio": round(float(top_amount / open_amount), 4),
                }

    unallocated_cash = sum((t["unallocated_amount"] for t in cash.values()), ZERO)
    level = "high" if overdue_amount > 0 else ("medium" if open_amount > 0 else "low")
    insights: list[str] = []
    if overdue:
        insights.append(
            f"有 {len(overdue)} 个应收节点已逾期，合计 {_f(overdue_amount)} 元，"
            f"最长逾期 {overdue[0]['overdue_days']} 天"
        )
    if concentration and concentration["ratio"] >= 0.5:
        insights.append(
            f"应收期未结金额的 {concentration['ratio'] * 100:.0f}% 集中在"
            f"「{concentration['customer_name']}」一家，单一客户风险偏高"
        )
    if not overdue and open_amount > 0:
                # ⚠️ 这句原来是「暂逾期记录，未收合计 …」—— 少一个「无」字，
        # 读起来像"暂时逾期了"，意思正好反了（主人 2026-10-13 看界面时发现的）。
        insights.append(f"暂无逾期记录，应收期未结合计 {_f(open_amount)} 元")

    if unallocated_cash > 0:
        insights.append(f"已有 {_f(unallocated_cash)} 元确认到账但待分配；节点未结清不代表客户尚未付款，请先核对分配再催款")
    return {
        "scope": {"order_id": order_id},
        "level": level,
        "level_label": {"high": "高风险", "medium": "关注", "low": "正常"}[level],
        "summary": {
            "overdue_count": len(overdue),
            "overdue_amount": _f(overdue_amount),
            "open_amount": _f(open_amount),
            "received_amount": _f(sum((t["received_amount"] for t in cash.values()), ZERO)),
            "allocated_amount": _f(sum((t["allocated_amount"] for t in cash.values()), ZERO)),
            "unallocated_amount": _f(sum((t["unallocated_amount"] for t in cash.values()), ZERO)),
            "upcoming_count": len(upcoming),
        },
        "overdue": overdue,
        "upcoming": upcoming[:10],
        "concentration": concentration,
        "insights": insights,
        "as_of": today,
    }


# ---------------------------------------------------------------------------
# 客户摘要（03-API §37 POST /agent/customer-summary）
# ---------------------------------------------------------------------------

async def customer_summary(session: AsyncSession, user, *, customer_id: int) -> dict:
    """同一组可核实事实供客户总结和跟进建议使用。"""
    from app.modules.agent.customer_facts import customer_activity
    from app.modules.customer import service as customer_service
    from app.modules.customer.levels import level_label

    customer = await customer_service.get_visible_customer(session, user, customer_id)
    channels = await customer_service.channel_flags(session, customer_id)
    channel = "普通"
    if channels["distribution"]:
        channel = "普通及分销" if channels["ordinary"] else "分销"
    level = level_label(customer.level)
    data = await customer_activity(session, user, customer_id)
    counts = data["counts"]
    today = today_business()
    tasks = await _visible_open_tasks(session, user, customer_id=customer_id)
    if tasks is None:
        data["restricted"].append("tasks")
    overdue = [t for t in tasks or [] if _is_overdue(t.due_at, today)]
    counts["open_tasks"] = len(tasks) if tasks is not None else None
    latest = next(iter(data["recent_followups"]), None)
    last_at = latest["created_at"] if latest else None
    days = (today - to_business(last_at).date()).days if last_at else None
    facts = [f"{channel}客户 · {level}"]
    if counts["orders"] is not None:
        facts.append(f"聚水潭已关联 {counts['orders']} 笔有效订单" if counts["orders"] else "暂未关联聚水潭有效订单")
    if data["recent_orders"]:
        order = data["recent_orders"][0]
        names = "、".join(order["products"])
        facts.append(f"最近可查订单 {order['ordered_on']}" + (f" · 商品包括{names}" if names else ""))
    quotes = data["recent_quotes"]
    if quotes:
        q = quotes[0]
        status = q["status"] + ("（已归档）" if q["archived"] else "")
        if q["status"] == "已发送" and q["valid_until"] and q["valid_until"] < today:
            status += "，已过有效期"
        facts.append(f"可见报价 {counts['quotes']} 份，最近一份{status}")
    elif counts["quotes"] == 0:
        facts.append("当前可见范围内暂无报价")
    if latest:
        facts.append(f"最近一次人工跟进记录在 {to_business(last_at).date()}")
    elif counts["followups"] == 0:
        facts.append("暂无人工跟进记录")

    if overdue:
        facts.append(f"有 {len(overdue)} 项可见任务逾期")
    if data["restricted"]:
        facts.append("分析仅覆盖当前账号有权查看的资料")
    actions = []

    def suggest(action, reason, priority="normal"):
        actions.append({"action": action, "reason": reason, "priority": priority})

    if overdue:
        suggest("先核对逾期任务的处理进度", f"有 {len(overdue)} 项可见任务逾期", "high")
    if latest and latest["next_action"]:
        when = to_business(latest["planned_at"]).date() if latest["planned_at"] else None
        suggest("核对上次约定的下一步", (f"计划于 {when} " if when else "") + latest["next_action"])
    sent = next((q for q in quotes if q["status"] == "已发送" and not q["archived"]
                 and (not q["valid_until"] or q["valid_until"] >= today)), None)
    if sent:
        suggest("确认分销含运单价和适用范围" if sent["distribution"] else "询问客户对报价的反馈",
                f"报价 {sent['quote_no']} 已发送" + (f"，有效期至 {sent['valid_until']}" if sent["valid_until"] else ""))
    if counts["orders"]:
        action = "核对最近订单的交付情况，了解是否需要补货"
        if channels["distribution"] and not channels["ordinary"]:
            action = "核对近期分销商品和含运单价，了解补货需求"
        suggest(action, f"客户已有 {counts['orders']} 笔关联订单")
    if not actions:
        if channels["distribution"] and not channels["ordinary"]:
            suggest("核对分销商品和含运单价", "此客户已关联分销商档案")
        elif days is not None and days >= 14:
            suggest("核对近期沟通情况，再安排回访", f"上次登记人工跟进距今 {days} 天")
        else:
            suggest("核对已有沟通，再确认采购需求", "先了解当前进展，避免重复联系")
    if counts["followups"] == 0:
        suggest("如已沟通，补记结果和下一步", "当前暂无人工跟进记录", "low")

    return {
        **data,
        "customer": {"id": customer_id, "name": customer.name, "short_name": customer.short_name,
                     "region": customer.region, "source": customer.source, "level": level,
                     "channel": channel, "last_followup_at": last_at, "days_since_followup": days},
        "open_tasks": None if tasks is None else [
            {"id": t.id, "title": t.title, "due_at": t.due_at, "overdue": _is_overdue(t.due_at, today)}
            for t in tasks[:10]
        ],
        "overdue_task_count": len(overdue) if tasks is not None else None,
        "insights": facts,
        "next_steps": actions,
        "as_of": today,
    }


async def followup_suggestion(
    session: AsyncSession, user, *, customer_id: int | None = None, lead_id: int | None = None
) -> dict:
    """客户使用档案事实，线索只按可见跟进和任务给建议。"""
    if customer_id is not None:
        summary = await customer_summary(session, user, customer_id=customer_id)
        customer = summary["customer"]
        return {
            "target": {"type": "customer", "id": customer_id, "name": customer["name"]},
            "last_followup_at": customer["last_followup_at"],
            "days_since_followup": customer["days_since_followup"],
            "open_task_count": summary["counts"]["open_tasks"],
            "overdue_task_count": summary["overdue_task_count"],
            "suggestions": summary["next_steps"],
            "insights": summary["insights"], "restricted": summary["restricted"],
            "as_of": summary["as_of"],
        }
    if lead_id is None:
        raise AppError(ErrorCode.REQUIRED_FIELD_MISSING, "至少要提供 customer_id 或 lead_id")
    from app.modules.lead import service as lead_service

    today = today_business()
    lead = await lead_service.get_visible_lead(session, user, lead_id)
    can_follow = "admin" in user.roles or user.has("followup:view")
    last_followup_at = lead.last_followup_at if can_follow else None
    open_tasks = await _visible_open_tasks(session, user, lead_id=lead_id)
    target = {"type": "lead", "id": lead.id, "name": lead.name,
              "status": lead_service.STATUS_LABEL.get(lead.status, "状态待核实")}
    days_since = (today - to_business(last_followup_at).date()).days if last_followup_at else None
    overdue_tasks = [t for t in open_tasks or [] if _is_overdue(t.due_at, today)]
    suggestions = []
    if lead.status == "converted":
        suggestions.append({"action": "到关联客户档案核对后续进展", "reason": "线索已转客户", "priority": "normal"})
    elif lead.status == "invalid":
        suggestions.append({"action": "保留原记录，无需安排联系", "reason": "线索已标记无效", "priority": "low"})
    else:
        if overdue_tasks:
            suggestions.append({"action": "先核对逾期任务", "reason": f"有 {len(overdue_tasks)} 项可见任务逾期",
                                "priority": "high", "task_ids": [t.id for t in overdue_tasks]})
        if days_since is None:
            suggestions.append({"action": "核实沟通进度", "reason": "暂无可见跟进时间，请先核对是否已联系",
                                "priority": "normal"})
        elif days_since >= 14:
            suggestions.append({"action": "核对近期沟通情况，再安排回访",
                                "reason": f"上次登记跟进距今 {days_since} 天",
                                "priority": "high" if days_since >= 30 else "normal"})
        elif not suggestions:
            suggestions.append({"action": "核对上次约定的下一步", "reason": "近期已有跟进记录", "priority": "low"})

    return {
        "target": target,
        "last_followup_at": last_followup_at,
        "days_since_followup": days_since,
        "open_task_count": len(open_tasks) if open_tasks is not None else None,
        "overdue_task_count": len(overdue_tasks) if open_tasks is not None else None,
        "suggestions": suggestions,
        "as_of": today,
    }


# ---------------------------------------------------------------------------
# 商机分析（03-API §37 POST /agent/opportunity-analysis）
# ---------------------------------------------------------------------------

async def opportunity_analysis(session: AsyncSession, user, *, opportunity_id: int) -> dict:
    """商机分析：阶段停留时长、金额、下一步动作、有没有逾期任务。

    "卡了多久"是商机最关键的信号 —— 同一个阶段待太久基本等于要丢单，
    而这是可以从 stage_history 直接算出来的事实。
    """
    from app.modules.opportunity import service as opp_service
    from app.modules.opportunity.model import OpportunityStageHistory

    opportunity = await opp_service.get_visible_opportunity(session, user, opportunity_id)
    today = today_business()

    stage = (
        await session.get(OpportunityStage, opportunity.stage_id)
        if opportunity.stage_id
        else None
    )
    history = (
        await session.execute(
            select(OpportunityStageHistory)
            .where(OpportunityStageHistory.opportunity_id == opportunity_id)
            .order_by(OpportunityStageHistory.id.asc())
        )
    ).scalars().all()

    stage_entered_at = history[-1].entered_at if history else opportunity.created_at
    days_in_stage = (
        (datetime.now(UTC) - stage_entered_at).days if stage_entered_at else None
    )

    # 同 §9.1：只算自己范围内的待办，否则商机分析会泄露别人负责的任务数
    open_tasks = (
        await _visible_open_tasks(session, user, opportunity_id=opportunity_id)
    )
    overdue_tasks = [t for t in open_tasks if _is_overdue(t.due_at, today)] if open_tasks is not None else []

    items = await _opportunity_items(session, opportunity_id)

    insights: list[str] = []
    level = "normal"
    if days_in_stage is not None and days_in_stage >= 30:
        level = "stalled"
        insights.append(f"在「{stage.name if stage else '当前阶段'}」已经停留 {days_in_stage} 天，可能已经停滞")
    elif days_in_stage is not None and days_in_stage >= 14:
        insights.append(f"在当前阶段停留 {days_in_stage} 天，建议推进")
    if overdue_tasks:
        level = "at_risk" if level != "stalled" else level
        insights.append(f"有 {len(overdue_tasks)} 个任务已逾期")
    if not opportunity.next_action:
        insights.append("没有填写下一步动作，建议补充")
    if not items:
        insights.append("还没有需求明细，无法核价")

    return {
        "opportunity": {
            "id": opportunity.id,
            "title": opportunity.title,
            "customer_id": opportunity.customer_id,
            "status": opportunity.status,
            "stage_id": opportunity.stage_id,
            "stage_name": stage.name if stage else None,
            "expected_amount": _f(opportunity.expected_amount),
            "expected_close_date": opportunity.expected_close_date,
            "risk_level": opportunity.risk_level,
            "next_action": opportunity.next_action,
            "owner_id": opportunity.owner_id,
        },
        "days_in_stage": days_in_stage,
        "stage_entered_at": stage_entered_at,
        "stage_history_count": len(history),
        "item_count": len(items),
        "open_task_count": len(open_tasks) if open_tasks is not None else None,
        "overdue_task_count": len(overdue_tasks) if open_tasks is not None else None,
        "level": level,
        "level_label": {
            "normal": "正常推进",
            "stalled": "已停滞",
            "at_risk": "有风险",
        }[level],
        "insights": insights,
        "as_of": today,
    }


# ---------------------------------------------------------------------------
# 核价分析（03-API §37 POST /agent/pricing-analysis）
# ---------------------------------------------------------------------------

async def pricing_analysis(
    session: AsyncSession, user, *, sku_id: int, quantity, customer_id: int | None = None,
    quoted_price: Decimal | None = None,
    logistics_cost: Decimal | None = None,
    target_margin: Decimal | None = None,
    target_profit_amount: Decimal | None = None,
) -> dict:
    """核价分析：把核价结果翻译成"能不能成交、底线在哪"的判断。

    不重复实现算价 —— 直接调 `pricing_service.calculate_price`（与
    报价明细、check-permission 同一份），只在其上做解读。
    """
    # 客户专属价挂在客户上：不校验可见性，任何有 agent:use 的人换个 customer_id
    # 就能读到别人客户的协议价。本文件其它入口都走 get_visible_customer，这里此前漏了。
    if customer_id is not None:
        from app.modules.customer import service as customer_service

        await customer_service.get_visible_customer(session, user, customer_id)

    from app.modules.pricing import service as pricing_service
    # 成本与底价只向获授权角色返回（方案 §4.3/§7）。直接复用价格中心那一份脱敏口径，
    # 不在这里写第二份——写第二份迟早会漏字段或漏一句文案。
    # 放在解读之前：下面的 insights 是照着 result 的数字拼出来的，先脱敏，
    # 那些"低于 X 要审批""公司保护价 X"的句子才会因为值为 None 而自然不再出现
    # （否则等于用自然语言把底价念了一遍，脱敏数字字段也没用）。
    from app.modules.pricing.router import _sanitize_pricing_result

    result = await pricing_service.calculate_price(
        session,
        sku_id=sku_id,
        quantity=quantity,
        customer_id=customer_id,
        quoted_price=quoted_price,
        logistics_cost=logistics_cost,
        target_margin=target_margin,
        target_profit_amount=target_profit_amount if user.has("price:manage") else None,
        role_codes=user.roles,
    )
    result = _sanitize_pricing_result(result, user)

    recommended = result["recommended_price"]
    floor_price = result["minimum_price"]
    protection = result["protection_price"]
    triggers = result["approval_triggers"]

    insights: list[str] = []
    if quoted_price is not None:
        if triggers.get("below_hard_floor"):
            verdict = "低于公司绝对底价，不能提交"
        elif result["approval_required"]:
            verdict = "需要审批"
        else:
            verdict = "本次核价未触发价格审批"
        insights.append(f"拟报价 ¥{quoted_price}：{verdict}。")
    elif recommended is None:
        insights.append("当前没有可展示的建议价，请核对价格规则或联系价格管理员。")
    else:
        insights.append(f"建议报价 ¥{recommended}。")
    reference_range = result["recommended_range"]
    if reference_range and all(price is not None for price in reference_range):
        insights.append(f"参考区间 ¥{reference_range[0]}–¥{reference_range[1]}，仅供试算参考。")
    if floor_price is not None:
        insights.append(f"授权下限 ¥{floor_price}，实际审批结果按当前核价规则判断。")
    if protection is not None:
        insights.append(f"公司保护价 ¥{protection}。")

    return {
        "sku": result["sku"],
        "quantity": result["quantity"],
        "customer_id": result["customer_id"],
        "currency": result["currency"],
        "cost": result["cost"],
        "standard_price": result["standard_price"],
        "quoted_price": quoted_price,
        "recommended_price": recommended,
        "recommended_range": result["recommended_range"],
        "minimum_price": floor_price,
        "protection_price": protection,
        "profit": result["profit"],
        "profit_rate": result["profit_rate"],
        "approval_required": result["approval_required"],
        "below_hard_floor": triggers.get("below_hard_floor", False),
        "insights": insights,
    }


# ---------------------------------------------------------------------------
# 报价草稿（03-API §37 POST /agent/quote-draft）
# ---------------------------------------------------------------------------

async def quote_draft(
    session: AsyncSession, user, *, opportunity_id: int, customer_id: int | None = None
) -> dict:
    """报价草稿建议：**只给建议，不落库**。

    真正的建单走 `POST /quotes`（或 Agent 的 `create_quote_draft` 工具，
    那条路要用户确认）。这个接口是"先看看会生成什么" ——
    如果它直接建单，用户每点一次就多一张草稿，反而要手工清理。
    """
    from app.modules.opportunity import service as opp_service
    from app.modules.pricing import service as pricing_service

    opportunity = await opp_service.get_visible_opportunity(session, user, opportunity_id)
    # 客户永远跟商机走，忽略外部传入的 customer_id（B16-03：防止用别人的专属价）。
    resolved_customer = opportunity.customer_id
    if resolved_customer:
        from app.modules.customer import service as customer_service

        await customer_service.get_visible_customer(session, user, resolved_customer)

    items = await _opportunity_items(session, opportunity_id)
    lines: list[dict] = []
    warnings: list[str] = []

    for index, item in enumerate(items, start=1):
        if item.sku_id is None:
            # ⚠️ 文案必须给出**能定位到那一行**的信息（2026-10-14 审查修）。
            # 原来写的是 `item.sku_id or '未指定 SKU'` —— 而这条分支的前提就是
            # `sku_id is None`，所以占位符**永远命中**，输出恒为
            # "需求「未指定 SKU」没有对应 SKU"，等于什么都没说；
            # 有用的需求名（`specification`）反而丢了。
            # 这里用行序号（唯一一定存在的信息），再把规格带上。
            where = f"第 {index} 条需求"
            if (item.specification or "").strip():
                where += f"（{item.specification.strip()}）"
            warnings.append(f"{where}没有对应 SKU，已跳过核价")
            continue
        result = await pricing_service.calculate_price(
            session,
            sku_id=item.sku_id,
            quantity=item.quantity or 1,
            customer_id=resolved_customer,
            quoted_price=None,
            role_codes=user.roles,
        )
        from app.modules.pricing.router import _sanitize_pricing_result

        result = _sanitize_pricing_result(result, user)
        price = result["recommended_price"]
        quantity = item.quantity or Decimal(0)
        # 金额也必须从可见价格计算，避免用金额反推出已隐藏的单价。
        amount = (
            (quantity * Decimal(str(price))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if price is not None else None
        )
        lines.append(
            {
                "opportunity_item_id": item.id,
                "sku_id": item.sku_id,
                "sku": result["sku"],
                "quantity": _f(quantity),
                "suggested_price": price,
                "standard_price": result["standard_price"],
                "minimum_price": result["minimum_price"],
                "protection_price": result["protection_price"],
                "amount": amount,
                "approval_required": result["approval_required"],
            }
        )

    amounts = [line["amount"] for line in lines]
    total = None if None in amounts else sum(amounts, Decimal("0.00"))
    if not lines:
        warnings.append("这张商机还没有可报价的明细")

    return {
        "opportunity": {
            "id": opportunity.id,
            "title": opportunity.title,
            "customer_id": resolved_customer,
        },
        "items": lines,
        "item_count": len(lines),
        "suggested_total": total,
        "any_requires_approval": any(line["approval_required"] for line in lines),
        "warnings": warnings,
        # 这句是给界面看的操作提示，业务员会看到它（也会被模型复述），
        # 所以**不能出现接口路径**。2026-10-05 修过一次：原来写的是
        # "确认后用 POST /quotes 生成正式报价单"，于是 AI 叙述的末尾就冒出了这句
        # 接口路径给业务员看。回归套件断言里查的是"未落库"三个字，保留它。
        "note": "这只是草稿建议，未落库；确认无误后可直接生成正式报价单。",
    }


# ---------------------------------------------------------------------------
# 产品推荐（03-API §37 POST /agent/product-recommendation）
# ---------------------------------------------------------------------------

async def product_recommendation(
    session: AsyncSession,
    user,
    *,
    customer_id: int | None = None,
    opportunity_id: int | None = None,
    limit: int = 5,
) -> dict:
    """只从可见聚水潭有效订单推荐当前可用商品，不把旧单价格当作建议价。"""
    from sqlalchemy import func
    from app.modules.customer import service as customer_service
    from app.modules.agent.customer_facts import selectable_code
    from app.modules.customer.stage import historical_orders_stmt
    from app.modules.order.jst_order_read import assigned_orders_stmt
    from app.modules.order.jst_order_store import shipment_order_key
    from app.modules.product.model import Product, Sku
    from app.modules.shipment.model import JstShipment, JstShipmentItem

    if opportunity_id is not None:
        from app.modules.opportunity import service as opp_service
        opportunity = await opp_service.get_visible_opportunity(session, user, opportunity_id)
        if customer_id is not None and opportunity.customer_id != customer_id:
            raise AppError(ErrorCode.PARAM_ERROR, "客户与商机不匹配")
        customer_id = opportunity.customer_id
    if customer_id is None:
        raise AppError(ErrorCode.REQUIRED_FIELD_MISSING, "请选择客户")
    await customer_service.get_visible_customer(session, user, customer_id)
    result = {"customer_id": customer_id, "opportunity_id": opportunity_id, "recommendations": [],
              "count": 0, "note": "推荐依据需要查看订单权限，当前无法按订单推荐商品。"}
    if not ("admin" in user.roles or user.has("order:view")):
        return result
    owners = await scoped_owner_ids(session, user)
    rows = result["recommendations"]
    seen = set()
    for ids, source, label in (([customer_id], "customer_history", "该客户"),
                               (None, "visible_history", "当前可见范围")):
        times = func.count(shipment_order_key().distinct())
        stmt = (historical_orders_stmt(ids, Sku.id, times.label("times"))
                .join(JstShipmentItem, JstShipmentItem.shipment_id == JstShipment.id)
                .join(Sku, Sku.sku_code == JstShipmentItem.sku_id)
                .join(Product, Product.id == Sku.product_id)
                .where(Sku.available_for_sale(), selectable_code(session, Sku),
                       Product.deleted_at.is_(None), Product.status == "active",
                       JstShipmentItem.qty > 0)
                .group_by(Sku.id).order_by(times.desc(), Sku.id))
        if owners is not None:
            stmt = stmt.where(JstShipment.o_id.in_(assigned_orders_stmt(owners)))
        if seen:
            stmt = stmt.where(Sku.id.not_in(seen))
        ranked = stmt.limit(limit - len(rows)).subquery()
        candidates = await session.execute(select(Sku, ranked.c.times).join(
            ranked, ranked.c.id == Sku.id).order_by(ranked.c.times.desc(), Sku.id))
        for sku, count in candidates:
            if not sku.crm_code:
                continue
            seen.add(sku.id)
            rows.append({"sku_id": sku.id, "sku_code": sku.crm_code, "name": sku.name,
                         "specification": sku.specification, "unit": sku.unit, "moq": sku.moq,
                         "order_times": count, "source": source,
                         "reason": f"{label}有 {count} 笔聚水潭有效订单包含该商品"})
            if len(rows) >= limit:
                break
        if len(rows) >= limit:
            break
    result["count"] = len(rows)
    result["note"] = ("推荐依据为该客户可见的聚水潭有效订单，不足时按可见范围内的订单频次补充。"
                      if rows else "暂无可用于推荐的可见订单商品，请先确认客户需求。")
    return result
