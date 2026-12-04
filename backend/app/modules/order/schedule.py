"""交期变更：受影响面预览 → 责任人确认 → 保留前后版本（方案 :105）。

原文：「客户改交期、样品未通过或生产延期时，展示受影响节点及批次，
责任人确认调整并保留修改前后版本。」

三条纪律：
1. **未确认不动数据**：`preview` 只算不改，确认那一刻才真正落库。
   否则"确认"就只是装饰，跟单人还是事后才发现计划被系统改了。
2. **已发生的事实不动**：已登记实际日期的节点、已发货/已取消的批次都不重排
   ——历史事实不能因为改交期被抹掉，这也是"保留前后版本"的另一半含义。
3. **前后版本存快照**：`affected` 在确认时不回写。再改一次生成新单，旧单永远
   留着它当时的对比；这比"只记最后一次"更能回答"客户问我们什么时候答应的"。
"""

from datetime import UTC, date, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import CurrentUser
from app.core.errors import AppError, ErrorCode
from app.modules.order import milestones as milestones_svc
from app.modules.order.dates import shift_date
from app.modules.order.model import (
    OrderMilestone,
    OrderScheduleChange,
    OrderShipmentBatch,
    SalesOrder,
)


async def _nodes(session: AsyncSession, order_id: int) -> list[OrderMilestone]:
    return list(
        (
            await session.execute(
                select(OrderMilestone)
                .where(OrderMilestone.order_id == order_id)
                .order_by(OrderMilestone.id)
            )
        ).scalars().all()
    )


async def _batches(session: AsyncSession, order_id: int) -> list[OrderShipmentBatch]:
    return list(
        (
            await session.execute(
                select(OrderShipmentBatch)
                .where(
                    OrderShipmentBatch.order_id == order_id,
                    OrderShipmentBatch.status.not_in(("shipped", "cancelled")),
                )
                .order_by(OrderShipmentBatch.batch_no)
            )
        ).scalars().all()
    )


def planning_snapshot(order: SalesOrder) -> dict:
    return {
        "delivery_date": order.delivery_date.isoformat() if order.delivery_date else None,
        "delivery_kind": order.delivery_kind,
        "transit_days": order.transit_days,
        "plan_offsets": order.plan_offsets,
    }


def planning_parameters(order: SalesOrder, new_delivery_date: date, *,
                        delivery_kind: str | None = None, transit_days: int | None = None,
                        plan_offsets: dict | None = None) -> dict:
    kind = delivery_kind or order.delivery_kind
    if kind not in ("shipping", "arrival"):
        raise AppError(ErrorCode.PARAM_ERROR, "请明确客户交期是发货日还是到货日", 422)
    days = transit_days if transit_days is not None else order.transit_days
    if kind == "shipping":
        days = 0
    if days is None or isinstance(days, bool) or not isinstance(days, int) or not 0 <= days <= 365:
        raise AppError(ErrorCode.PARAM_ERROR, "到货日必须填写预计运输天数（0—365）", 422)
    defaults = {key: offset for key, _, offset in milestones_svc.MILESTONE_NODES}
    if plan_offsets is None:
        # 没传新配置时沿用本单当前适用范围的提前天数；老订单 plan_offsets=NULL 即全选。
        current_scope = milestones_svc.effective_scope(order)
        offsets = {
            key: (order.plan_offsets or {}).get(key, defaults[key])
            for key, _label, _offset in milestones_svc.MILESTONE_NODES
            if key in current_scope
        }
    else:
        keys = set(plan_offsets)
        unknown = keys - set(defaults)
        if unknown:
            raise AppError(
                ErrorCode.PARAM_ERROR,
                f"不认识的跟单节点：{', '.join(sorted(unknown))}",
                422,
            )
        if not keys:
            raise AppError(ErrorCode.PARAM_ERROR, "请至少保留一个跟单节点", 422)
        if "first_shipment" not in keys:
            raise AppError(ErrorCode.PARAM_ERROR, "「首批发货」是交期倒排基准，必须保留", 422)
        if any(
            isinstance(v, bool) or not isinstance(v, int) or not -365 <= v <= 365
            for v in plan_offsets.values()
        ):
            raise AppError(
                ErrorCode.PARAM_ERROR,
                "提前天数必须是 -365—365 的整数；只填已勾选节点（负数表示发货后）",
                422,
            )
        offsets = dict(plan_offsets)
    return {"delivery_date": new_delivery_date.isoformat(), "delivery_kind": kind,
            "transit_days": days, "plan_offsets": offsets}


def suggested_ship_date(
    delivery_date: date | None,
    delivery_kind: str | None,
    transit_days: int | None,
) -> date | None:
    """客户交期 → **建议发货日**（全项目唯一一份换算，第九批 §9.8）。

    只有"到货类"交期才需要减运输天数：客户要求 10-20 **到货**、路上 7 天，
    那 10-13 就该发货；"发货类"交期本身就是发货日，不再减。
    没填交期日期或交期类型时返回 None（视为没有交期基准）。

    这三处必须共用它 —— 此前各写一份，而且只有分析那处区分了交期类型，
    于是同一个"最后一批 vs 交期"，订单页算出 -3、分析口径算出 +4：

    - 订单详情的"计划发货日"（`order/service.serialize_order`）
    - 批次交期偏差（`order/service.order_shipments`）
    - 交期分析（`analytics/service.delivery_stats`）
    """
    if delivery_date is None or not delivery_kind:
        return None
    if delivery_kind == "arrival":
        return shift_date(delivery_date, -(transit_days or 0))
    return delivery_date


def shipment_date(config: dict) -> date | None:
    if not config.get("delivery_date") or not config.get("delivery_kind"):
        return None
    return suggested_ship_date(
        date.fromisoformat(config["delivery_date"]),
        config.get("delivery_kind"),
        config.get("transit_days"),
    )


async def lock_order(session: AsyncSession, order: SalesOrder) -> SalesOrder:
    return (await session.execute(select(SalesOrder).where(SalesOrder.id == order.id)
            .with_for_update().execution_options(populate_existing=True))).scalar_one()


async def preview(session: AsyncSession, order: SalesOrder, new_delivery_date: date, *,
                  delivery_kind: str | None = None, transit_days: int | None = None,
                  plan_offsets: dict | None = None) -> dict:
    before = planning_snapshot(order)
    after = planning_parameters(order, new_delivery_date, delivery_kind=delivery_kind,
                                transit_days=transit_days, plan_offsets=plan_offsets)
    old_ship = shipment_date(before)
    new_ship = shipment_date(after)
    delta = (new_ship - old_ship).days if old_ship else None
    offsets = after["plan_offsets"]
    old_offsets = before.get("plan_offsets") or {}
    affected_nodes = []
    rows = await _nodes(session, order.id)
    have = {row.node for row in rows}
    scope = set(offsets)
    for row in rows:
        if row.actual_date is not None or row.skipped_at is not None:
            continue
        # 未勾选的固定节点不参与倒排；动态批次节点没有“适用范围”概念，照旧跟随批次。
        if row.node in milestones_svc.NODE_LABELS and row.node not in scope:
            continue
        offset = offsets.get(row.node)
        if offset is not None and (delta is None or old_offsets.get(row.node) != offset or row.planned_date is None):
            new_planned = shift_date(new_ship, -offset)
        elif row.planned_date is not None and delta is not None:
            new_planned = shift_date(row.planned_date, delta)
        else:
            continue  # 未排期的动态批次不猜日期
        if new_planned != row.planned_date:
            affected_nodes.append({"node": row.node, "label": milestones_svc.node_label(row.node),
                                   "before": row.planned_date.isoformat() if row.planned_date else None,
                                   "after": new_planned.isoformat()})
    # 预览是只读的；即使尚未打开跟单页，也要显示六个建议节点。
    for key, label, _ in milestones_svc.MILESTONE_NODES:
        if key in scope and key not in have:
            affected_nodes.append({"node": key, "label": label, "before": None,
                                   "after": (shift_date(new_ship, -offsets[key])).isoformat()})
    affected_batches = []
    # 旧交期没有可换算的发货日时（delta 为 None），"这批计划日该挪几天"算不出来。
    # 系统不猜（主人拍板）：把这些已排计划日的批次列出来，由计划员逐批改，
    # 提示里给入口，改的时候必须填原因、写审计。
    batches_to_confirm = []
    for batch in await _batches(session, order.id):
        if batch.planned_date is None:
            continue
        if delta is None:
            batches_to_confirm.append({"batch_id": batch.id, "batch_no": batch.batch_no,
                                       "planned_date": batch.planned_date.isoformat()})
            continue
        new_planned = shift_date(batch.planned_date, delta)
        if new_planned != batch.planned_date:
            affected_batches.append({"batch_id": batch.id, "batch_no": batch.batch_no,
                                    "before": batch.planned_date.isoformat(), "after": new_planned.isoformat()})
    return {"order_id": order.id, "order_no": order.order_no,
            "old_delivery_date": before["delivery_date"], "new_delivery_date": after["delivery_date"],
            "old_shipment_date": old_ship.isoformat() if old_ship else None,
            "new_shipment_date": new_ship.isoformat(), "planning": {"before": before, "after": after},
            "shift_days": delta, "nodes": affected_nodes, "batches": affected_batches,
            "batches_to_confirm": batches_to_confirm}


async def create_change(
    session: AsyncSession,
    order: SalesOrder,
    *,
    user: CurrentUser,
    new_delivery_date: date,
    reason: str | None,
    delivery_kind: str | None = None, transit_days: int | None = None,
    plan_offsets: dict | None = None,
) -> OrderScheduleChange:
    order = await lock_order(session, order)
    if order.status in ("cancelled", "completed"):
        # B04-05：已完成订单的履约事实（交期、批次计划日、准时率）不得事后改写；
        # 需要纠正填错的完成单，走取消订单（需理由）后重建，不走普通变更入口。
        raise AppError(
            ErrorCode.STATUS_NOT_ALLOWED,
            "订单已完成或已取消，不能再创建或确认交期变更；"
            "如确实需要纠正，请先取消订单并重建（取消需填写理由）",
            422,
        )
    affected = await preview(session, order, new_delivery_date, delivery_kind=delivery_kind,
                             transit_days=transit_days, plan_offsets=plan_offsets)
    if (not affected["nodes"] and not affected["batches"]
            and not affected["batches_to_confirm"]
            and affected["planning"]["before"] == affected["planning"]["after"]):
        raise AppError(
            ErrorCode.PARAM_ERROR,
            "新交期不影响任何节点或批次（可能交期没变，或受影响的都已发生）",
            422,
        )
    # 同一订单**只能有一张待确认的变更单**：两张并存时各自确认会互相覆盖计划日，
    # 而 old_delivery_date 的档案也跟着失真（后者以"前者已改过的交期"为基准）。
    existing_pending = (
        await session.execute(
            select(OrderScheduleChange.id).where(
                OrderScheduleChange.order_id == order.id,
                OrderScheduleChange.status == "pending",
            )
        )
    ).first()
    if existing_pending is not None:
        raise AppError(
            ErrorCode.STATUS_NOT_ALLOWED,
            "该订单已有一张待确认的交期变更单，请先确认或作废它再发起新的",
            409,
        )
    row = OrderScheduleChange(
        order_id=order.id,
        old_delivery_date=order.delivery_date,
        new_delivery_date=new_delivery_date,
        reason=reason,
        affected=affected,
        status="pending",
        owner_id=order.owner_id,
        created_by=user.id,
        created_at=datetime.now(UTC),
    )
    session.add(row)
    await session.flush()
    return row


async def confirm_change(
    session: AsyncSession,
    order: SalesOrder,
    change: OrderScheduleChange,
    *,
    user: CurrentUser,
    remark: str | None,
) -> OrderScheduleChange:
    """责任人确认后才真正改动：订单交期、节点计划日、批次计划日。

    ## 授权判据必须在**锁内**重判（第十批审查 ⑤，2026-10-13）

    原来路由是"无锁读订单 → 判可见性/责任人 → 调这里"。看起来没问题，
    但**判据与生效之间可以插进一次"转移负责人"**：真并发实测（6 轮 5 中）
    旧负责人的确认请求先过检查、先拿到订单锁，主管的转移随后提交 ——
    旧负责人照样把交期改掉了，事后看是"一个已经不管这张单的人改了交期"。

    现在：先在锁内**重判数据范围**（`ensure_in_scope`，与
    `order.service.get_visible_order` 同一把尺子），再往下改。
    可见性变了就当场 403，绝不落到写操作上。
    """
    # 行锁：两个人同时点"确认"时，第二个必须等第一个提交完再读状态，
    # 否则两边都读到 pending、都往下走，计划日被写两遍。
    order = await lock_order(session, order)
    if order.status in ("cancelled", "completed"):
        # B04-05：已完成订单的履约事实（交期、批次计划日、准时率）不得事后改写；
        # 需要纠正填错的完成单，走取消订单（需理由）后重建，不走普通变更入口。
        raise AppError(
            ErrorCode.STATUS_NOT_ALLOWED,
            "订单已完成或已取消，不能再创建或确认交期变更；"
            "如确实需要纠正，请先取消订单并重建（取消需填写理由）",
            422,
        )
    # ⚠️ 锁内重判**两道**判据，都挪到写操作**之前**：
    #
    #   ① 数据范围（`ensure_in_scope`）—— 我第一版只补了这一道；
    #   ② **变更单的责任人资格** —— 第二道不能少：主管理论上数据范围是 `all`，
    #      光看范围他永远过得去，于是"转交之后旧责任人仍然确认成功"
    #      （真库实测：顺序场景下就复现了，不必并发）。
    #      路由里那道同样的检查是在**无锁**对象上做的，转交一提交就过期了。
    #
    # 两道判据都读锁内的 `order` / `change`，所以拿到锁之后看到的是最新事实。
    from app.core.data_scope import ensure_in_scope

    await ensure_in_scope(session, user, owner_id=order.owner_id, label="订单")
    locked = (
        await session.execute(
            select(OrderScheduleChange)
            .where(OrderScheduleChange.id == change.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if locked is None:
        raise AppError(ErrorCode.NOT_FOUND, "交期变更单不存在", 404)
    change = locked
    # ② 资格重判：确认人必须是**变更单上记的责任人**（或持有 order:assign 的主管）。
    #    与路由里那条同一口径，区别是这里读的是**锁内刷新后**的变更单 ——
    #    转交一提交，路由那次无锁检查就作废了，只有这里判得住。
    if (
        change.owner_id
        and user.id != change.owner_id
        and not user.has("order:assign")
    ):
        raise AppError(
            ErrorCode.FORBIDDEN,
            "该交期变更单应由责任人确认（当前记录的责任人不是您，可能刚被转交）；"
            "若已交接，请让有「转移订单负责人」权限的主管确认",
            403,
        )
    if change.status != "pending":
        raise AppError(
            ErrorCode.STATUS_NOT_ALLOWED,
            f"该交期变更单已是「{change.status}」，不能重复确认",
            # 第三个参数是 **HTTP 状态码**，不是业务码。这里原先误传了业务码 40002，
            # uvicorn 拿它去查状态行直接 KeyError、连接被掐断——接口 500 都没有，
            # 只有一条 RemoteDisconnected，非常难查。
            422,
        )
    affected = change.affected or {}
    # 以确认这一刻重算一次为准：预览之后可能又有人登记了实际日期/加了批次，
    # 用旧快照去写会覆盖掉那期间的事实
    proposal = affected.get("planning", {})
    if proposal and proposal["before"] != planning_snapshot(order):
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "交期口径已变化，请作废后重新预览", 409)
    config = proposal.get("after", {})
    fresh = await preview(session, order, change.new_delivery_date,
                          delivery_kind=config.get("delivery_kind"), transit_days=config.get("transit_days"),
                          plan_offsets=config.get("plan_offsets"))
    await milestones_svc.ensure_initialized(session, order.id, None, created_by=user.id)
    order.delivery_date = change.new_delivery_date
    new_config = fresh["planning"]["after"]
    order.delivery_kind = new_config["delivery_kind"]
    order.transit_days = new_config["transit_days"]
    order.plan_offsets = new_config["plan_offsets"]

    by_node = {n["node"]: n["after"] for n in fresh["nodes"]}
    nodes = await _nodes(session, order.id)
    for row in nodes:
        if row.node in by_node and by_node[row.node]:
            row.planned_date = date.fromisoformat(by_node[row.node])
    milestones_svc.clear_excluded_plans(nodes, set(new_config["plan_offsets"]))

    by_batch = {b["batch_id"]: b["after"] for b in fresh["batches"]}
    node_by_key = {row.node: row for row in await _nodes(session, order.id)}
    for batch in await _batches(session, order.id):
        after = by_batch.get(batch.id)
        if after:
            batch.planned_date = date.fromisoformat(after)
        # 批次节点是**批次这一份事实的投影**：批次计划日定了，节点计划日必须跟着。
        # 只在节点还没登记实际日期时同步，别覆盖已发生的事实。
        if batch.planned_date is not None:
            node = node_by_key.get(milestones_svc.batch_node_key(batch.batch_no))
            if node is not None and node.actual_date is None:
                node.planned_date = batch.planned_date

    change.status = "confirmed"
    change.confirmed_by = user.id
    change.confirmed_at = datetime.now(UTC)
    change.confirm_remark = remark
    # 完成/跳过可在预览后发生；实际生效版本与原预览分别留存。
    # 快照保持创建时那一版（预览所见），另存"确认时实际生效"的版本，
    # 两者不一致时说明中间有人动过东西，事后能查出来
    change.affected = {**affected, "applied": fresh}
    await session.flush()
    return change


async def cancel_change(
    session: AsyncSession,
    order: SalesOrder,
    change: OrderScheduleChange,
    *,
    user: CurrentUser,
    reason: str | None,
) -> OrderScheduleChange:
    """作废一张待确认的变更单。

    **为什么必须有这条出口**：库上有"一个订单只允许一张 pending"的部分唯一索引。
    没有作废路径的话，一张发起后没人确认的变更单会**永久堵死**该订单之后所有的
    交期变更——除了直接改库没有出路；而错误文案还写着"请先确认或作废它"，
    指的是一条不存在的路。

    作废只改状态与留痕，**不动任何计划日期**——它本来就没生效过。
    """
    order = await lock_order(session, order)
    locked = (
        await session.execute(
            select(OrderScheduleChange)
            .where(OrderScheduleChange.id == change.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if locked is None:
        raise AppError(ErrorCode.NOT_FOUND, "交期变更单不存在", 404)
    change = locked
    if change.status != "pending":
        raise AppError(
            ErrorCode.STATUS_NOT_ALLOWED,
            f"该交期变更单已是「{change.status}」，不能作废",
            422,
        )
    change.status = "cancelled"
    change.cancel_reason = reason
    change.cancelled_by = user.id
    change.cancelled_at = datetime.now(UTC)
    await session.flush()
    return change


def serialize_change(row: OrderScheduleChange, *, names: dict[int, str] | None = None) -> dict:
    names = names or {}
    return {
        "id": row.id,
        "order_id": row.order_id,
        "old_delivery_date": row.old_delivery_date,
        "new_delivery_date": row.new_delivery_date,
        "reason": row.reason,
        "status": row.status,
        "status_label": {
            "pending": "待确认",
            "confirmed": "已确认",
            "cancelled": "已作废",
        }.get(row.status, row.status),
        "cancel_reason": row.cancel_reason,
        "cancelled_by": row.cancelled_by,
        "cancelled_at": row.cancelled_at.isoformat() if row.cancelled_at else None,
        "owner_id": row.owner_id,
        "owner_name": names.get(row.owner_id) if row.owner_id else None,
        "confirmed_by": row.confirmed_by,
        "confirmed_by_name": names.get(row.confirmed_by) if row.confirmed_by else None,
        "confirmed_at": row.confirmed_at.isoformat() if row.confirmed_at else None,
        "confirm_remark": row.confirm_remark,
        "affected": row.affected,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }
