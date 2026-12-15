"""聚合统计。

两条原则：
1. 工作台与分析页不新建业务表，全部实时聚合现有数据，避免"两份真相"；
2. 能用数据库聚合函数就不用 Python 循环求和。

例外：按月分组的趋势统计**故意**在 Python 里分组。
原因见 `order_payment_trend` 的注释：按月份格式化日期是方言相关的
（PostgreSQL 用 to_char、MySQL 用 DATE_FORMAT），用方言函数会让
「改 MySQL 只换连接串」的承诺（core/config.py）失效。
"""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Literal

from sqlalchemy import Select, and_, case, func, literal, or_, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import AuditLog
from app.core.draft_visibility import draft_reader, draft_scope, private_draft
from app.core.data_scope import scoped_owner_ids
from app.core.deps import CurrentUser
from app.core.errors import AppError, ErrorCode
from app.core.response import page_data, paginate
# 人民币这个字面量全项目只留一处（`core/trade_mode.py`），别在这里再写一遍
from app.core.trade_mode import CNY
from app.modules.approval.model import ApprovalInstance
from app.modules.approval.sample_ship import BUSINESS_TYPE as SAMPLE_SHIP_BUSINESS_TYPE
from app.modules.customer.model import Customer, CustomerFollower
from app.modules.customer import service as customer_service
from app.modules.followup.model import FollowUp
from app.modules.lead.model import Lead
from app.modules.lead.service import STATUS_LABEL as LEAD_STATUS_LABEL
from app.modules.opportunity.model import LossReason, Opportunity, OpportunityStage
from app.modules.opportunity.model import OpportunityStageHistory
from app.modules.order.milestones import node_label
from app.modules.order.model import ORDER_STATUS_LABEL
from app.modules.order.model import (
    OrderMilestone,
    OrderShipmentBatch,
    SalesOrder,
    SalesOrderItem,
)
# 交期换算只有一份（第九批 §9.8）：订单详情、批次指标、这里共用
from app.modules.order.schedule import suggested_ship_date
# 业务时间基准（第九批 §9.10）：归月 / 归年 / "今天"都收在 core/timebase
from app.core.timebase import (
    business_day_start,
    business_month,
    business_year,
    month_key,
    now_business,
    to_business,
    today_business,
)
from app.modules.payment import service as payment_service
from app.modules.payment.service import is_plan_overdue
from app.modules.payment.model import PLAN_STATUS_LABEL as PLAN_LABEL
from app.modules.payment.model import PaymentRecord, ReceivablePlan
from app.modules.product.model import Product, Sku
from app.modules.quote.model import Quote, QuoteItem, QuoteVersion
from app.modules.returns.model import SalesReturn
from app.modules.sample import service as sample_service
from app.modules.sample.model import SampleRequest, SampleShipment
from app.modules.settings import service as settings_service
from app.modules.task.model import Task
from app.modules.user.model import User

ZERO = Decimal(0)


def _customer_stale_clause(stale_date):
    """有效活动均过期且**仍有在途业务**才提醒。

    「在途业务」见 `customer_service.in_flight_business_clause()`：开放商机 /
    已发送或已接受报价 / 在途打样 / 未完成订单 / 未收清应收 / 待处理需求。
    没有在途业务的客户（导入后从没碰过、或业务都结束了）不该被催跟进。
    """
    return and_(
        customer_service.in_flight_business_clause(),
        or_(Customer.last_followup_at.is_(None), Customer.last_followup_at < stale_date),
        or_(Customer.last_progress_at.is_(None), Customer.last_progress_at < stale_date),
        or_(
            Customer.last_followup_at.is_not(None),
            Customer.last_progress_at.is_not(None),
            Customer.created_at < stale_date,
        ),
    )


def _latest_customer_activity(customer: Customer):
    """统一取最近一次有效跟进或业务进展。"""
    return settings_service._last_active_at(customer)


def _f(value) -> Decimal:
    """序列化总闸：保留 Decimal 原值（float→Decimal 专项批6，B17-03）。

    空值给 Decimal(0)（与原 `value or 0` 同语义）；JSON 出口按原值渲染精确数字。
    """
    return value if value is not None else Decimal(0)


def _month_key(value) -> str | None:
    """把一个日期类值折成 `YYYY-MM`（**业务时区**归月，第九批 §9.10）。

    这里此前用的是 `value.astimezone()` —— 跟着**宿主机时区**走，而 SQL 那侧
    `extract` 走的是数据库会话时区，两处基准本来就不同：换了部署环境（例如
    服务器改成 UTC），同一个报表的月份会跟着变。现在统一到
    `core/timebase.month_key`（北京时间），结果与环境无关。
    """
    if value is None:
        return None
    if isinstance(value, datetime) and value.tzinfo is not None:
        return month_key(value)
    return f"{value.year:04d}-{value.month:02d}"


async def _scope_filter(
    stmt: Select, user: CurrentUser, column, session: AsyncSession
) -> Select:
    """按数据范围过滤（统一走 app/core/data_scope.py）。

    `department_and_sub` 会递归到下级部门。
    """
    owner_ids = await scoped_owner_ids(session, user)
    if owner_ids is None:
        return stmt
    return stmt.where(column.in_(owner_ids))


#: 两个归属口径，**同一个页面的「计划 / 实绩 / 差额」必须用同一个**（§4.1.3）。
#: 混用就会出"原负责人负未回款、新负责人看不到剩余额"。
#:
#: - **业绩口径** = `_sales_owner_col()`：签单归属（`sales_owner_id`）。
#:   `CRM完整实现方案.md:61` 明确"交接后**保留历史业绩归属**"——钱算签单人，
#:   离职交接不改它。业绩榜、目标达成、口径页都用它。
#: - **责任口径** = `SalesOrder.owner_id`：当前负责人。**应收/账龄整页用它**
#:   （计划与实收都按它）——那一页回答的是"谁去收这笔钱"，交接后责任跟着接手人走。
#:   页面必须标明这是责任口径，别和业绩榜的实收数对不上时以为是 bug。
def _sales_owner_col():
    """业绩归属列（文档 §3.8 / :61）：签单时那个人。

    `sales_owner_id` 在订单创建时写死，离职交接与手工改负责人都不会动它
    （"交接后保留历史业绩归属"）；`SalesOrder.owner_id` 是**当前负责人**，
    管数据范围与跟进责任（谁看得见这单、谁去催款），交接会改它。

    一句话：**钱算签单人，活干在当前负责人身上**。

    注意别把它用到应收/账龄页——那一页两个数都要按当前负责人（责任口径），
    否则差额 = 计划(现负责人) − 实收(签单人) 会算出负数（§4.1.3 的原缺陷）。

    coalesce 兜底：迁移前的历史订单已由迁移回填，这里防极端空值。
    """
    return func.coalesce(SalesOrder.sales_owner_id, SalesOrder.owner_id)


#: 「含外币、未折算」的提醒语（2026-10-08 与主人确认的口径）。
#:
#: 业务口径本是"只做国内、币种固定人民币"（`trade_mode`），服务层也已经加了闸
#: （`app/core/trade_mode.py`）。可闸只挡得住**新的写入**：历史数据、以及外部
#: 同步（ERP 那侧拒收会让整批失败，所以不拦）都可能带来外币记录。
#:
#: 而汇总处把外币金额与人民币**直接相加**，得到的数字是错的，界面上又完全
#: 看不出来 —— 属于"往漏钱方向错"。折算成人民币要先定汇率口径与换算时点
#: （还没定，所以这一批不做折算），但**说出来**是现在就能做的：
#: 最坏情况是"看得见的不准"，而不是静默的错数。
CURRENCY_NOTE = (
    "系统里存在非人民币的订单、回款或应收金额；下列汇总把它们与人民币直接相加、"
    "未做折算，数字仅供参考"
)


async def currency_note(session: AsyncSession, user: CurrentUser) -> str | None:
    """当前用户在数据范围内有没有外币金额需要点出来（没有则返回 None）。

    ⚠️ **跟着数据范围走**：别人名下有美元单，不该给看不到它的人弹提示。
    ⚠️ 四条 `LIMIT 1` 的存在性查询，命中即止 —— 本项目规模下够用；数据量再上
    一个量级，应该改成在写入时维护一个标记，别再逐次扫表。
    """
    probes: list[tuple[Select, object]] = [
        (
            select(SalesOrder.id).where(SalesOrder.currency != CNY),
            _sales_owner_col(),
        ),
        (
            select(PaymentRecord.id)
            .select_from(PaymentRecord)
            .join(SalesOrder, SalesOrder.id == PaymentRecord.order_id)
            .where(PaymentRecord.currency != CNY),
            _sales_owner_col(),
        ),
        (
            select(ReceivablePlan.id)
            .select_from(ReceivablePlan)
            .join(SalesOrder, SalesOrder.id == ReceivablePlan.order_id)
            .where(ReceivablePlan.currency != CNY),
            _sales_owner_col(),
        ),
        (
            select(Opportunity.id).where(Opportunity.currency != CNY),
            Opportunity.owner_id,
        ),
    ]
    for stmt, owner_col in probes:
        scoped = await _scope_filter(stmt.limit(1), user, owner_col, session)
        if (await session.execute(scoped)).first() is not None:
            return CURRENCY_NOTE
    return None


async def stale_customers(
    session: AsyncSession, user: CurrentUser, *, page: int = 1, page_size: int = 200, mine: bool = False
) -> dict:
    """**待跟进客户清单**（审查指出：工作台报了数却看不到是哪几个）。

    ## 为什么单独做一个接口，而不是给客户列表加筛选

    口径必须与 `/dashboard/summary` 里那个 `stale_customer_count` **完全一致**，
    否则会出现"卡片说 2 个、清单列出 3 个"这种更难查的问题。
    所以这里直接复用同一段条件（同一个 `customer_stale_days` 设置、同一个
    `_scope_filter` 数据范围），只是把 `count` 换成"把行拿出来"。

    冷落判断同时看手工跟进和业务进展两个时钟：报价/打样/下单/回款等业务动作
    也算有效活动，避免当天刚有业务进展的客户仍被列入待跟进清单。
    """
    from app.modules.settings import service as settings_service

    days = int(await settings_service.get_number(session, "customer_stale_days", "days", 30))
    now = datetime.now(UTC)
    stale_date = now - timedelta(days=days)

    stmt = customer_service.build_list_stmt(follower_id=user.id if mine else None).where(
        Customer.deleted_at.is_(None),
        Customer.pool_status == "private",
        _customer_stale_clause(stale_date),
    ).order_by(None).order_by(Customer.last_followup_at.asc().nullsfirst(), Customer.id)
    owner_ids_all = await scoped_owner_ids(session, user)
    from app.modules.customer.visibility import customer_scope_clause_from

    clause = customer_scope_clause_from(owner_ids_all)
    if clause is not None:
        stmt = stmt.where(clause)
    rows, total = await paginate(session, stmt, page, page_size)

    from app.modules.customer.followers import followers_map

    fmap = await followers_map(session, [c.id for c in rows])
    # 联系人（清单上要能直接照着打）
    # 2026-12-08：原来只取 is_primary，而且漏了 deleted_at（会取到已删的联系人）。
    # 主联系人标记在界面上没有入口，新建客户一个都标不上，只认它这一列基本是空的。
    # 现在取该批客户的全部未删除联系人，每家挑一个最该打的：
    #   有手机/座机 → 主联系人 → id 靠前。
    contacts: dict[int, tuple[str | None, str | None]] = {}
    if rows:
        from app.modules.customer.model import Contact

        cand: dict[int, list[tuple[int, int, str | None, str | None]]] = {}
        for cid, cname, cmobile, primary in (
            await session.execute(
                select(
                    Contact.customer_id,
                    Contact.name,
                    Contact.mobile,
                    Contact.is_primary,
                ).where(
                    Contact.customer_id.in_([c.id for c in rows]),
                    Contact.deleted_at.is_(None),
                )
            )
        ).all():
            reachable = 0 if (cmobile or "").strip() else 1
            cand.setdefault(cid, []).append(
                (reachable, 0 if primary else 1, cname, cmobile)
            )
        for cid, items in cand.items():
            items.sort(key=lambda x: (x[0], x[1]))
            _, _, name, phone = items[0]
            contacts[cid] = (name, phone)

    items = []
    for c in rows:
        last = _latest_customer_activity(c)
        if last is not None and last.tzinfo is None:
            last = last.replace(tzinfo=UTC)
        items.append(
            {
                "id": c.id,
                "name": c.name,
                "level": c.level,
                "followers": fmap.get(c.id, []),
                "follower_count": len(fmap.get(c.id, [])),
                "last_followup_at": c.last_followup_at,
                "last_progress_at": c.last_progress_at,
                "last_activity_at": last,
                #: 距上次有效跟进或业务进展的**天数**；都没有时为 None
                "days_since": (now - last).days if last else None,
                "next_followup_at": c.next_followup_at,
                # 电话在**联系人**上（Customer 没有 phone 列 —— 我第一版写错，
                # 接口直接 500；这里取该客户的主联系人）
                "contact_name": contacts.get(c.id, (None, None))[0],
                "contact_phone": contacts.get(c.id, (None, None))[1],
            }
        )
    return {"days": days, "total": total, "items": items, "page": page, "page_size": page_size}


def _complete_order_amounts():
    return and_(
        SalesOrder.goods_amount.is_not(None),
        SalesOrder.logistics_amount.is_not(None),
        SalesOrder.other_charge_amount.is_not(None),
        SalesOrder.discount_amount.is_not(None),
        SalesOrder.goods_amount + SalesOrder.logistics_amount
        + SalesOrder.other_charge_amount + SalesOrder.discount_amount
        == SalesOrder.total_amount,
    )


def _month_order_terms(month_start: datetime):
    return SalesOrder.status != "cancelled", SalesOrder.created_at >= month_start


def _settled_returns(month_start: datetime):
    settled_date = func.coalesce(SalesReturn.refunded_at, SalesReturn.settled_at)
    return (
        select().select_from(SalesReturn)
        .join(SalesOrder, SalesOrder.id == SalesReturn.order_id)
        .where(SalesReturn.status.in_(("settled", "refunded")), settled_date >= month_start)
    )


def _goods_refund_expr():
    """本月已结算退货里，真正冲减「货款」的那一部分。

    新单直接取 `goods_refund_amount`；2026-11-26 前的老单没有拆货款字段
    （`application_attachment_file_id` 为空且货款退款为 0），只能从退款总额
    倒扣已知运费和手工调整。这个口径必须与工作台汇总、明细抽屉共用一份，
    否则同一个「货款退款」会出现两个数。
    """
    return case(
        (
            and_(
                SalesReturn.application_attachment_file_id.is_(None),
                SalesReturn.goods_refund_amount == 0,
            ),
            SalesReturn.total_amount
            - SalesReturn.freight_refund_amount
            - SalesReturn.adjustment_amount,
        ),
        else_=SalesReturn.goods_refund_amount,
    )


def _monthly_shipments(first_of_month: date):
    return (
        select().select_from(OrderShipmentBatch)
        .join(SalesOrder, SalesOrder.id == OrderShipmentBatch.order_id)
        .where(
            OrderShipmentBatch.status == "shipped",
            OrderShipmentBatch.actual_ship_date >= first_of_month,
        )
    )


def _unrecorded_shipment_freight():
    return and_(
        OrderShipmentBatch.company_freight_amount.is_(None),
        OrderShipmentBatch.customer_freight_amount.is_(None),
    )


def _unknown_sample_payer(payer):
    return or_(payer.is_(None), payer.not_in(("company", "customer")))


def _sample_freight(month_start: datetime, now: datetime):
    latest_approved = (
        select(func.max(ApprovalInstance.id))
        .where(
            ApprovalInstance.business_type == SAMPLE_SHIP_BUSINESS_TYPE,
            ApprovalInstance.business_id == SampleShipment.sample_request_id,
            ApprovalInstance.status == "approved",
        )
        .correlate(SampleShipment)
        .scalar_subquery()
    )
    payer = ApprovalInstance.summary["payer"].as_string()
    return (
        select().select_from(SampleShipment)
        .join(SampleRequest, SampleRequest.id == SampleShipment.sample_request_id)
        .outerjoin(ApprovalInstance, ApprovalInstance.id == latest_approved)
        .where(
            SampleRequest.deleted_at.is_(None),
            SampleShipment.shipped_at >= month_start,
            SampleShipment.shipped_at <= now,
        )
    ), payer


FreightReportKind = Literal[
    "order_collected", "order_customer", "order_company", "order_unrecorded",
    "sample_customer", "sample_company", "sample_unknown",
]
FreightKind = Literal[FreightReportKind, "goods_net", "goods_refunded"]


async def _dashboard_goods_details(
    session: AsyncSession, user: CurrentUser, kind: str, page: int, page_size: int
) -> dict:
    """本月货款两个数字的来源清单。

    `goods_net` 不是单一业务表上的一个字段，而是
    「订单货款 + 整单优惠 − 已结算货款退款」三项相加。抽屉里按三项逐笔列，
    行金额相加必须等于工作台上那个净货款；`goods_refunded` 只列退款这一项。

    订单行按「签单人」走数据范围，与 summary 的 `_sales_owner_col()` 同口径；
    退货行也 join 订单后按同一列过滤，避免「汇总看得见、明细看不见」。
    """
    today = today_business()
    month_start = business_day_start(today.year, today.month, 1)
    owners = await scoped_owner_ids(session, user)
    refund_goods = _goods_refund_expr()
    settled_date = func.coalesce(SalesReturn.refunded_at, SalesReturn.settled_at)

    refund_amount = refund_goods if kind == "goods_refunded" else -refund_goods
    refund_rows = (
        select(
            settled_date.label("date"),
            refund_amount.label("amount"),
            SalesReturn.return_no.label("document"),
            SalesOrder.order_no.label("part"),
            SalesOrder.id.label("source_id"),
            SalesOrder.currency.label("currency"),
            SalesOrder.owner_id.label("owner_id"),
            literal("货款退款").label("category"),
        )
        .select_from(SalesReturn)
        .join(SalesOrder, SalesOrder.id == SalesReturn.order_id)
        .where(
            SalesReturn.status.in_(("settled", "refunded")),
            settled_date >= month_start,
            refund_goods != 0,
        )
    )

    parts = [refund_rows]
    if kind == "goods_net":
        def order_rows(amount_col, category: str):
            return (
                select(
                    SalesOrder.created_at.label("date"),
                    amount_col.label("amount"),
                    SalesOrder.order_no.label("document"),
                    literal("").label("part"),
                    SalesOrder.id.label("source_id"),
                    SalesOrder.currency.label("currency"),
                    SalesOrder.owner_id.label("owner_id"),
                    literal(category).label("category"),
                )
                .select_from(SalesOrder)
                .where(
                    *_month_order_terms(month_start),
                    # 金额不完整的订单会让 net_goods 变成「待核实」；那种情况下
                    # 前端也不会给净货款挂入口，这里只列能对账的完整订单。
                    *_complete_order_amounts(),
                )
            )

        parts = [
            order_rows(SalesOrder.goods_amount, "订单货款").where(SalesOrder.goods_amount != 0),
            order_rows(SalesOrder.discount_amount, "整单优惠").where(SalesOrder.discount_amount != 0),
            refund_rows,
        ]

    if owners is not None:
        parts = [part.where(_sales_owner_col().in_(owners)) for part in parts]

    combined = union_all(*parts).subquery("goods_detail")
    total = (
        await session.execute(select(func.count()).select_from(combined))
    ).scalar_one()
    rows = (
        await session.execute(
            select(combined)
            .order_by(
                combined.c.date.desc(),
                combined.c.source_id.desc(),
                combined.c.category,
            )
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).mappings()
    return page_data(
        [
            {
                "date": row["date"].isoformat(),
                "amount": format(row["amount"], ".2f"),
                "currency": row["currency"],
                "document": row["document"],
                "part": row["part"],
                "category": row["category"],
                "href": f"/orders/{row['source_id']}",
            }
            for row in rows
        ],
        total,
        page,
        page_size,
    )


async def dashboard_freight_details(
    session: AsyncSession, user: CurrentUser, kind: FreightKind, page: int, page_size: int
) -> dict:
    if kind in ("goods_net", "goods_refunded"):
        if not user.has("order:view"):
            raise AppError(ErrorCode.FORBIDDEN, "没有查看货款明细的权限", 403)
        return await _dashboard_goods_details(session, user, kind, page, page_size)
    return await freight_details(session, user, kind, page, page_size, today_business().replace(day=1))


async def freight_details(
    session: AsyncSession, user: CurrentUser, kind: FreightReportKind,
    page: int, page_size: int, start: date, end: date | None = None,
) -> dict:
    if end is not None and (start > end or start == date.min or end == date.max):
        raise AppError(ErrorCode.PARAM_ERROR, "请选择有效的运费统计日期范围", 422)
    start_at = business_day_start(start.year, start.month, start.day)
    end_exclusive = end + timedelta(days=1) if end is not None else None
    is_sample = kind.startswith("sample_")
    if not user.has("sample:view" if is_sample else "order:view"):
        raise AppError(ErrorCode.FORBIDDEN, "没有查看该类运费明细的权限", 403)

    owners = None
    if is_sample:
        base, payer = _sample_freight(start_at, datetime.now(UTC))
        party = kind.removeprefix("sample_")
        base = base.where(_unknown_sample_payer(payer) if party == "unknown" else payer == party)
        record_id, date_col = SampleShipment.id, SampleShipment.shipped_at
        stmt = base.with_only_columns(
            date_col.label("date"), SampleShipment.shipping_fee.label("amount"),
            SampleRequest.id.label("source_id"), Customer.name.label("document"),
            SampleShipment.tracking_no.label("part"), literal(CNY).label("currency"),
        ).outerjoin(Customer, Customer.id == SampleRequest.customer_id)
        stmt = await sample_service.apply_data_scope(stmt, user, session)
    else:
        if kind == "order_collected":
            amount = SalesOrder.logistics_amount
            record_id, date_col = SalesOrder.id, SalesOrder.created_at
            base = select().select_from(SalesOrder).where(
                *_month_order_terms(start_at), _complete_order_amounts(), amount != 0,
            )
        else:
            base = _monthly_shipments(start)
            record_id, date_col = OrderShipmentBatch.id, OrderShipmentBatch.actual_ship_date
            if kind == "order_unrecorded":
                amount = OrderShipmentBatch.company_freight_amount
                base = base.where(_unrecorded_shipment_freight())
            else:
                amount = (
                    OrderShipmentBatch.customer_freight_amount
                    if kind == "order_customer" else OrderShipmentBatch.company_freight_amount
                )
                base = base.where(amount.is_not(None))

        stmt = base.with_only_columns(
            date_col.label("date"), amount.label("amount"),
            SalesOrder.id.label("source_id"), SalesOrder.order_no.label("document"),
            SalesOrder.owner_id, SalesOrder.currency,
        )
        if kind != "order_collected":
            stmt = stmt.add_columns(OrderShipmentBatch.batch_no.label("part"))
        owners = await scoped_owner_ids(session, user)
        if owners is not None:
            stmt = stmt.where(_sales_owner_col().in_(owners))

    totals = None
    if end_exclusive is None:
        total = (await session.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one()
    else:
        upper_bound = (
            end_exclusive if kind.startswith("order_") and kind != "order_collected"
            else business_day_start(end_exclusive.year, end_exclusive.month, end_exclusive.day)
        )
        stmt = stmt.where(date_col < upper_bound)
        entries = stmt.subquery()
        grouped = (await session.execute(
            select(entries.c.currency, func.count(), func.sum(entries.c.amount))
            .group_by(entries.c.currency).order_by(entries.c.currency)
        )).all()
        total = sum(count for _, count, _ in grouped)
        totals = [
            {"currency": currency, "amount": format(amount, ".2f")}
            for currency, _, amount in grouped if amount is not None
        ]

    rows = (await session.execute(
        stmt.order_by(date_col.desc(), record_id.desc()).offset((page - 1) * page_size).limit(page_size)
    )).mappings()
    items = []
    for row in rows:
        # 工作台按原签单人统计，订单详情按现负责人授权。转交后仍可对账，单据受现有权限约束。
        visible = is_sample or owners is None or row["owner_id"] in owners
        items.append({
            "date": row["date"].isoformat(),
            "amount": None if row["amount"] is None else format(row["amount"], ".2f"),
            "currency": row.get("currency", CNY),
            "document": row["document"] if visible else None,
            "part": row.get("part") if visible else None,
            "href": f"/{'samples' if is_sample else 'orders'}/{row['source_id']}" if visible else None,
        })
    result = page_data(items, total, page, page_size)
    if totals is not None:
        result["totals"] = totals
    return result


async def monthly_jst_orders(session, start, end, owner_ids):
    """Sum only original orders in the viewer's scope, independent of shipment count."""
    from app.modules.order.jst_order_read import assigned_orders_stmt, service_order_filter
    from app.modules.order.jst_order_store import JstOrder
    from app.modules.order.jst_paid import paid_value

    payload = JstOrder.payload
    stmt = select(payload["amount"].as_string(), payload["unsupported_currency"].as_boolean(),
                  payload["currency"].as_string(), payload["is_split"].as_boolean()).where(
        JstOrder.ordered_at >= start, JstOrder.ordered_at < end,
        func.coalesce(payload["status"].as_string(), "").notin_(("Cancelled", "SentCancelled", "Delete", "Merged")),
        ~service_order_filter(payload["order_type"].as_string()),
        payload["original_order_id"].as_string().is_(None),
    )
    if owner_ids is not None:
        stmt = stmt.where(JstOrder.order_id.in_(assigned_orders_stmt(owner_ids)))
    total = Decimal(0)
    counted = missing = unsupported = 0
    for value, invalid_currency, currency, split_child in (await session.execute(stmt)).all():
        if split_child:
            continue
        if invalid_currency or currency not in (None, "", "CNY"):
            unsupported += 1
            continue
        amount = paid_value(value)
        if amount is None:
            missing += 1
        else:
            total += amount
            counted += 1
    return {"amount": _f(total), "count": counted, "missing": missing, "unsupported": unsupported}


async def dashboard_summary(session: AsyncSession, user: CurrentUser) -> dict:
    now = datetime.now(UTC)
    # "本月"按**业务时区**取（§9.10 复审）：原来用 UTC 月初，北京时间凌晨那 8 小时
    # 会把上个月最后一天的成交算成"本月"。`now` 本身仍用于"已逾期"这类瞬时比较。
    today = today_business()
    month_start = business_day_start(today.year, today.month, 1)

    todo_count = (
        await session.execute(
            await _scope_filter(
                select(func.count(Task.id)).where(
                    Task.status.in_(["pending", "doing"]), Task.owner_id.is_not(None)
                ),
                user,
                Task.owner_id,
                session,
            )
        )
    ).scalar_one()
    overdue_count = (
        await session.execute(
            await _scope_filter(
                select(func.count(Task.id)).where(
                    Task.due_at < now, Task.status.in_(["pending", "doing"])
                ),
                user,
                Task.owner_id,
                session,
            )
        )
    ).scalar_one()

    # 同明细/团队口径：有效活动超过配置阈值；无记录时从建档起算。
    from app.modules.settings import service as settings_service

    stale_days = int(await settings_service.get_number(session, "customer_stale_days", "days", 30))
    stale_date = now - timedelta(days=stale_days)
    _dash_owner_ids = await scoped_owner_ids(session, user)
    from app.modules.customer.visibility import customer_scope_clause_from as _cust_clause

    _stale_stmt = select(func.count(Customer.id)).where(
        Customer.deleted_at.is_(None),
        Customer.pool_status == "private",
        _customer_stale_clause(stale_date),
    )
    _stale_clause = _cust_clause(_dash_owner_ids)
    if _stale_clause is not None:
        _stale_stmt = _stale_stmt.where(_stale_clause)
    stale_customers = (await session.execute(_stale_stmt)).scalar_one()

    open_count, open_amount = 0, 0  # 旧响应字段兼容；商机已停用，不再参与工作台。

    # ⚠️ 口径必须与审批中心「待我审批」列表一致（2026-12-03）：
    # 原来这里数的是「数据范围内所有 pending 审批」，于是财务在自己的工作台
    # 看到「待我审批 3 / 需要你处理」，点进审批中心却是空的——那 3 张报价还停在
    # 主管节点，根本没轮到她。判定统一收到 `approval/pending.py`。
    from app.modules.approval.pending import count_pending_for_me

    pending_approval = await count_pending_for_me(session, user)

    complete_order_amounts = _complete_order_amounts()
    (
        month_won_amount,
        month_order_goods_amount,
        month_order_logistics_amount,
        month_order_other_charge_amount,
        month_order_discount_amount,
        month_order_unverified_count,
    ) = (
        await session.execute(
            await _scope_filter(
                select(
                    func.coalesce(func.sum(SalesOrder.total_amount), 0),
                    func.coalesce(func.sum(case((complete_order_amounts, SalesOrder.goods_amount), else_=0)), 0),
                    func.coalesce(func.sum(case((complete_order_amounts, SalesOrder.logistics_amount), else_=0)), 0),
                    func.coalesce(func.sum(case((complete_order_amounts, SalesOrder.other_charge_amount), else_=0)), 0),
                    func.coalesce(func.sum(case((complete_order_amounts, SalesOrder.discount_amount), else_=0)), 0),
                    func.coalesce(func.sum(case((complete_order_amounts, 0), else_=1)), 0),
                ).where(*_month_order_terms(month_start)),
                user,
                _sales_owner_col(),
                session,
            )
        )
    ).one()

    month_sales_and_freight = None
    jst_month = None
    if user.has("order:view"):
        next_month = today.replace(day=1) + timedelta(days=32)
        jst_month = await monthly_jst_orders(
            session, month_start, business_day_start(next_month.year, next_month.month, 1), _dash_owner_ids,
        )
        # 新单使用登记的货款退款；旧单没有拆分货款字段，从结算总额扣除已知运费。
        refund_goods = _goods_refund_expr()
        refund_query = _settled_returns(month_start).with_only_columns(
            func.coalesce(func.sum(refund_goods), 0),
        )
        unrecorded = _unrecorded_shipment_freight()
        shipment_query = _monthly_shipments(today.replace(day=1)).with_only_columns(
            func.sum(case((~unrecorded, func.coalesce(OrderShipmentBatch.company_freight_amount, 0)))),
            func.sum(case((~unrecorded, func.coalesce(OrderShipmentBatch.customer_freight_amount, 0)))),
            func.count().filter(unrecorded),
        )
        sales_owner = _sales_owner_col()
        goods_refunded = (
            await session.execute(await _scope_filter(refund_query, user, sales_owner, session))
        ).scalar_one()
        company_freight, customer_freight, unrecorded_shipments = (
            await session.execute(await _scope_filter(shipment_query, user, sales_owner, session))
        ).one()
        net_goods = month_order_goods_amount + month_order_discount_amount - goods_refunded
        month_sales_and_freight = {
            "net_goods": None if month_order_unverified_count else format(net_goods, ".2f"),
            "goods_refunded": format(goods_refunded, ".2f"),
            "collected_freight": (
                None if month_order_unverified_count else format(month_order_logistics_amount, ".2f")
            ),
            "customer_freight": None if customer_freight is None else format(customer_freight, ".2f"),
            "company_freight": None if company_freight is None else format(company_freight, ".2f"),
            "unrecorded_shipments": unrecorded_shipments,
        }

    month_sample_freight = None
    if user.has("sample:view"):
        # 寄出记录提供实发日期与金额，审批提供承担方。每条寄出记录只关联一条通过的审批。
        freight_base, payer = _sample_freight(month_start, now)
        freight_query = freight_base.with_only_columns(
            func.coalesce(func.sum(SampleShipment.shipping_fee).filter(payer == "company"), 0),
            func.coalesce(func.sum(SampleShipment.shipping_fee).filter(payer == "customer"), 0),
            func.count().filter(_unknown_sample_payer(payer)),
        )
        company, customer, unknown_count = (
            await session.execute(await sample_service.apply_data_scope(freight_query, user, session))
        ).one()
        month_sample_freight = {
            "company": format(company, ".2f"),
            "customer": format(customer, ".2f"),
            "unknown_count": unknown_count,
        }

    # 待回款 = 未结清节点的（应收金额 − 财务已确认回款）
    paid_sub = payment_service.plan_received_totals()
    pending_receivable = (
        await session.execute(
            await _scope_filter(
                select(
                    func.coalesce(
                        func.sum(case((ReceivablePlan.amount > func.coalesce(paid_sub.c.paid, 0), ReceivablePlan.amount - func.coalesce(paid_sub.c.paid, 0)), else_=0)), 0
                    )
                )
                .select_from(ReceivablePlan)
                .join(SalesOrder, SalesOrder.id == ReceivablePlan.order_id)
                .outerjoin(paid_sub, paid_sub.c.plan_id == ReceivablePlan.id)
                # 待回款 = 还指望收得回来的钱，必须**两道都排除**（N04，2026-10-09 修）：
                #   ① 节点本身已取消（随订单取消，或人工取消）；
                #   ② 订单已取消（节点状态有可能还没同步过来，不能只信节点状态）。
                # 从前只写 `status != "paid"` —— 而取消的节点状态是 `cancelled`、
                # **不是 `paid`**，于是照样被算进待回款：实测取消一笔 4321 元的
                # 应收后，应收模块减了、工作台一分没减。
                .where(
                    ReceivablePlan.status != "cancelled",
                    SalesOrder.status != "cancelled",
                ),
                user,
                SalesOrder.owner_id,
                session,
            )
        )
    ).scalar_one()

    # 本月回款（财务已确认）
    # 归月依据 = **财务确认时间**，与目标页同一口径（返工单第 2 条）。
    # "本月"也交给数据库判（`extract(now())` 与 `extract(confirmed_at)` 同源），
    # 不用 Python 算的月初日期做下界：那要经过 UTC↔会话时区换算，
    # 月初那几个小时会算错月份。
    month_received = (
        await session.execute(
            await _scope_filter(
                select(func.coalesce(func.sum(PaymentRecord.received_amount), 0))
                .select_from(PaymentRecord)
                .join(SalesOrder, SalesOrder.id == PaymentRecord.order_id)
                .where(
                    PaymentRecord.status == "confirmed",
                    PaymentRecord.confirmed_at.is_not(None),
                    business_year(PaymentRecord.confirmed_at)
                    == business_year(func.now()),
                    business_month(PaymentRecord.confirmed_at)
                    == business_month(func.now()),
                ),
                user,
                _sales_owner_col(),
                session,
            )
        )
    ).scalar_one()

    # 本月回款（按**实际到账日**统计）—— 供工作台在"按确认时间"的主数字下补一行小字。
    # 两个数的差 = 上月末到账、本月才确认的那几笔，不是算错（2026-11-21 主人要求显式并列）。
    # ⚠️ `received_date` 是 `date` 列，不能用 `business_month()`（它只给 timestamptz 用，
    # 对 date 再套时区会整月偏移），直接 `extract` 即可。
    month_received_by_arrival = (
        await session.execute(
            await _scope_filter(
                select(func.coalesce(func.sum(PaymentRecord.received_amount), 0))
                .select_from(PaymentRecord)
                .join(SalesOrder, SalesOrder.id == PaymentRecord.order_id)
                .where(
                    PaymentRecord.status == "confirmed",
                    func.extract("year", PaymentRecord.received_date)
                    == func.extract("year", func.now()),
                    func.extract("month", PaymentRecord.received_date)
                    == func.extract("month", func.now()),
                ),
                user,
                _sales_owner_col(),
                session,
            )
        )
    ).scalar_one()

    # 逾期口径（2026-10-13 主人拍板统一）：**到期日已过且没收齐**即逾期，
    # 收过部分款也算。从前这里比的是 `status == "overdue"`，而状态列既会被
    # "收过 1 元"挡住（旧口径），也可能因"时间自己走过、没人写库"而过期没刷新
    # —— 按余额 + 到期日现算才是唯一可靠的判据。
    overdue_receivable = (
        await session.execute(
            # **必须走数据范围**（N05，2026-10-09 修）：这个查询从前是裸的
            # `select(count(id)).where(status == "overdue")`，**没有 `_scope_filter`** ——
            # 而紧挨着的 `pending_receivable` 是有的。实测张三在应收列表里只能看到
            # 1 条逾期，工作台却报 3（全公司数）。
            # 数据范围按**订单负责人**判：应收节点的可见性就等于订单的可见性
            # （与 `payment/service.assert_order_visible` 同一口径），所以 join 订单、
            # 过滤 `SalesOrder.owner_id`。取消的订单不再出现在逾期口径里，
            # 与上面的待回款保持一致。
            await _scope_filter(
                select(func.count(ReceivablePlan.id))
                .select_from(ReceivablePlan)
                .join(SalesOrder, SalesOrder.id == ReceivablePlan.order_id)
                .where(
                    payment_service.plan_overdue_expression(),
                    SalesOrder.status != "cancelled",
                ),
                user,
                SalesOrder.owner_id,
                session,
            )
        )
    ).scalar_one()

    from app.modules.lead.followers import lead_scope_clause

    open_lead_stmt = select(func.count(Lead.id)).where(
        Lead.deleted_at.is_(None),
        Lead.status.in_(["pending", "assigned", "following"]),
    )
    open_lead_clause = lead_scope_clause(
        await scoped_owner_ids(session, user), include_unassigned=user.has("lead:assign")
    )
    if open_lead_clause is not None:
        open_lead_stmt = open_lead_stmt.where(open_lead_clause)
    open_leads = (await session.execute(open_lead_stmt)).scalar_one()

    return {
        "todo_count": int(todo_count),
        "overdue_task_count": int(overdue_count),
        "stale_customer_count": int(stale_customers),
        "stale_customer_days": stale_days,
        "open_opportunity_count": int(open_count),
        "open_opportunity_amount": _f(open_amount),
        "pending_approval_count": int(pending_approval),
        "jst_month": jst_month,
        "month_won_amount": _f(month_won_amount),
        "month_order_goods_amount": _f(month_order_goods_amount),
        "month_order_logistics_amount": _f(month_order_logistics_amount),
        "month_order_other_charge_amount": _f(month_order_other_charge_amount),
        "month_order_discount_amount": _f(month_order_discount_amount),
        "month_order_unverified_count": int(month_order_unverified_count),
        "month_sales_and_freight": month_sales_and_freight,
        "month_sample_freight": month_sample_freight,
        "month_received_amount": _f(month_received),
        "month_received_by_arrival_amount": _f(month_received_by_arrival),
        "pending_receivable_amount": _f(pending_receivable),
        "overdue_receivable_count": int(overdue_receivable),
        "open_lead_count": int(open_leads),
    }


async def order_payment_trend(
    session: AsyncSession, user: CurrentUser, months: int = 6
) -> list[dict]:
    """近 N 个月的订单金额与回款金额，用于工作台趋势图。"""
    months = max(1, min(months, 12))
    # 业务时区的"现在"（第九批 §9.10）：原来取 UTC，月初 0-8 点时序列会差一个月
    now = now_business()
    # 生成月份序列（含本月）
    series: list[str] = []
    year, month = now.year, now.month
    for _ in range(months):
        series.append(f"{year:04d}-{month:02d}")
        month -= 1
        if month == 0:
            month = 12
            year -= 1
    series.reverse()
    # 窗口下界 = 业务时区下第一个月的月初（换算成 UTC 瞬时后再和库里的列比较）。
    # 此前是"UTC 月初再往前多留一天"：因为 Python 侧按宿主机时区归月、SQL 侧按
    # 数据库会话时区，两边差 8 小时，要靠多取一天来兜。第九批 §9.10 把两处
    # 基准统一之后，这个补丁不再需要 —— 边界本身就是精确的。
    start = business_day_start(int(series[0][:4]), int(series[0][5:7]))

    order_rows = (
        await session.execute(
            await _scope_filter(
                select(SalesOrder.created_at, SalesOrder.total_amount).where(
                    SalesOrder.status != "cancelled", SalesOrder.created_at >= start
                ),
                user,
                _sales_owner_col(),
                session,
            )
        )
    ).all()
    payment_rows = (
        await session.execute(
            await _scope_filter(
                # 归月依据 = **财务确认时间**，与目标页、工作台同一口径（返工单第 2 条）
                select(PaymentRecord.confirmed_at, PaymentRecord.received_amount)
                .select_from(PaymentRecord)
                .join(SalesOrder, SalesOrder.id == PaymentRecord.order_id)
                .where(
                    PaymentRecord.status == "confirmed",
                    PaymentRecord.confirmed_at.is_not(None),
                    PaymentRecord.confirmed_at >= start,
                ),
                user,
                _sales_owner_col(),
                session,
            )
        )
    ).all()

    # 在 Python 里按月累加。数据量是「近 N 个月的订单/回款条数」，
    # 比引入方言相关的日期格式化函数更划算（见模块 docstring 的例外说明）。
    orders: dict[str, Decimal] = {}
    for created_at, amount in order_rows:
        key = _month_key(created_at)
        if key:
            orders[key] = orders.get(key, Decimal(0)) + _f(amount)
    payments: dict[str, Decimal] = {}
    for received_date, amount in payment_rows:
        key = _month_key(received_date)
        if key:
            payments[key] = payments.get(key, Decimal(0)) + _f(amount)

    return [
        {
            "month": m,
            "label": f"{int(m[5:7])}月",
            "order_amount": round(orders.get(m, 0.0), 2),
            "received_amount": round(payments.get(m, 0.0), 2),
        }
        for m in series
    ]


async def recent_activities(
    session: AsyncSession, user: CurrentUser, limit: int = 8
) -> list[dict]:
    """团队与业务动态：取最近的操作记录，转成人话。

    必须按数据范围过滤：动态流暴露的是"谁动了什么"的全局审计，
    不加过滤的话 `self` 范围的业务员也能看到全公司（含管理员）的操作。
    口径与列表一致——只展示**数据范围内的人**做出的操作。
    """
    conditions = [
        AuditLog.business_type.is_not(None),
        AuditLog.action.not_in(["login", "logout"]),
        # 登录/登出这类纯会话事件不算业务动态：它们的 business_type 是 "auth"，
        # 只按 action 过滤时「某某 登出」会混进团队动态，一屏八条里两条是登出，
        # 看不出团队今天到底在干什么（2026-11-20 实拍工作台）。
        AuditLog.business_type != "auth",
    ]
    owner_ids = await scoped_owner_ids(session, user)
    if owner_ids is not None:
        conditions.append(AuditLog.operator_id.in_(owner_ids))

    rows = (
        await session.execute(
            select(AuditLog, User.name)
            .outerjoin(User, User.id == AuditLog.operator_id)
            .where(*conditions)
            .order_by(AuditLog.id.desc())
            .limit(limit)
        )
    ).all()
    label = {
        "customer": "客户",
        "contact": "联系人",
        "lead": "线索",
        "opportunity": "商机",
        "quote": "报价单",
        "order": "订单",
        "task": "任务",
        "followup": "跟进",
        "payment": "回款",
        "product": "产品",
        "sku": "SKU",
        "file": "文件",
        "price_rule": "价格规则",
        "product_cost": "成本",
        "customer_price_rule": "客户特殊价",
        "price_permission": "价格权限",
        "setting": "系统配置",
        "logistics_rate": "运费费率",
        # 新增的业务对象（后续补的模块）也要有中文名，否则活动流会显示英文类型
        "receivable_plan": "应收计划",
        "tag": "客户标签",
        "sample": "样品",
        "sample_item": "样品明细",
        "user": "用户",
        "department": "部门",
        "role": "角色",
        "agent_session": "AI 会话",
        "quote_charge": "报价附加费用",
        "quote_item": "报价明细",
        "logistics_quote": "物流试算",
        "auth": "登录",
        # 业务对象名要写全，「更新记录」看不出改的是哪类东西（2026-11-20 实拍动态流）。
        "inquiry": "定制需求",
        "case": "案例",
        "contract": "合同",
        "integration": "企微数据",
    }
    action_label = {
        "create": "新建",
        "update": "更新",
        "delete": "删除",
        "create_version": "新建版本",
        "change_stage": "推进阶段",
        "change_status": "更新状态",
        "create_item": "添加需求明细",
        "update_item": "修改需求明细",
        "delete_item": "删除需求明细",
        "update_version": "修改版本",
        "set_items": "保存报价明细",
        "release_to_pool": "放入公海",
        "claim": "领取",
        "win": "标记成交",
        "lose": "标记失单",
        "send": "发送",
        "accept": "客户接受",
        "submit_approval": "提交审批",
        "approve": "审批通过",
        "reject": "审批拒绝",
        "confirm": "确认回款",
        "transfer": "转移负责人",
        "convert": "线索转化",
        "upload": "上传",
        # 这两个原本漏了：动态流里直接印出英文 action（「revise记录」
        # 「wecom_sync_follow_relations记录」），一眼就是没做完的界面（2026-11-20 实拍）。
        "revise": "修订",
        "wecom_sync_follow_relations": "同步",
    }
    # action 与对象之间要有空格：「更新定制需求」读起来是两个词粘在一起。
    return [
        {
            "id": row.id,
            "operator": name or "系统",
            "title": f"{action_label.get(row.action, row.action)} {label.get(row.business_type or '', '记录')}",
            "business_type": row.business_type,
            "business_id": row.business_id,
            "source": row.source,
            "at": row.created_at,
        }
        for row, name in rows
    ]


async def my_tasks(session: AsyncSession, user: CurrentUser, limit: int = 10) -> list[dict]:
    now = datetime.now(UTC)
    tomorrow = today_business() + timedelta(days=1)
    daily_end = business_day_start(tomorrow.year, tomorrow.month, tomorrow.day)
    rows = (
        await session.execute(
            select(Task)
            .where(Task.owner_id == user.id, Task.status.in_(["pending", "doing"]))
            .where(or_(Task.source_business_type.is_(None), Task.source_business_type != "sales_week_plan",
                       Task.due_at < daily_end))
            # 用 `NULLS LAST` 的可移植写法：先按"有没有到期日"排，再按到期日排。
            # 直接调 .nullslast() 是 PostgreSQL 专有，换库即 500。
            .order_by(Task.due_at.is_(None).asc(), Task.due_at.asc(), Task.id.desc())
            .limit(limit)
        )
    ).scalars().all()
    return [
        {
            "id": task.id,
            "title": task.title,
            "priority": task.priority,
            "due_at": task.due_at,
            "opportunity_id": task.opportunity_id,
            "customer_id": task.customer_id,
            "lead_id": task.lead_id,
            "overdue": bool(
                task.due_at
                and (task.due_at if task.due_at.tzinfo else task.due_at.replace(tzinfo=UTC)) < now
            ),
        }
        for task in rows
    ]


async def risk_opportunities(
    session: AsyncSession, user: CurrentUser, limit: int = 10
) -> list[dict]:
    """风险商机：预计成交日临近，或超过 14 天没更新。"""
    today = today_business()
    from app.modules.settings import service as settings_service

    soon = today + timedelta(
        days=int(
            await settings_service.get_number(session, "opportunity_risk_days", "days", 7)
        )
    )
    #: 念给用户看的"多久没更新"就用这个数（`risk_reason` 里引用），别再写死 14
    stale_days = int(
        await settings_service.get_number(session, "opportunity_stale_days", "days", 14)
    )
    stale = datetime.now(UTC) - timedelta(days=stale_days)
    stmt = await _scope_filter(
        select(Opportunity, OpportunityStage.name, Customer.name)
        .join(OpportunityStage, OpportunityStage.id == Opportunity.stage_id)
        .join(Customer, Customer.id == Opportunity.customer_id)
        .where(
            Opportunity.deleted_at.is_(None),
            Opportunity.status == "open",
            or_(
                Opportunity.expected_close_date <= soon,
                Opportunity.updated_at < stale,
            ),
        )
        .order_by(
            Opportunity.expected_close_date.is_(None).asc(),
            Opportunity.expected_close_date.asc(),
            Opportunity.id.desc(),
        )
        .limit(limit),
        user,
        Opportunity.owner_id,
        session,
    )
    rows = (await session.execute(stmt)).all()
    return [
        {
            "id": opp.id,
            "title": opp.title,
            "customer_name": customer_name,
            "stage_name": stage_name,
            "expected_amount": _f(opp.expected_amount),
            "expected_close_date": opp.expected_close_date,
            "days_left": (opp.expected_close_date - today).days
            if opp.expected_close_date
            else None,
            "stale": bool(opp.updated_at and opp.updated_at < stale),
            # ⚠️ 阈值必须**念出实际用的那个数**（2026-10-14 审查修）：原来写死
            # "超过 14 天没有更新"，而阈值来自可配的 `opportunity_stale_days`
            # （默认 14，管理员能改）。调成 7 天之后，10 天没更新的商机会被标成
            # "超过 14 天" —— 文案与事实不符，用户按它判断紧急程度会被误导。
            "risk_reason": (
                "预计成交日临近"
                if opp.expected_close_date and opp.expected_close_date <= soon
                else f"超过 {stale_days} 天没有更新"
            ),
        }
        for opp, stage_name, customer_name in rows
    ]


async def funnel(session: AsyncSession, user: CurrentUser) -> list[dict]:
    stages = (
        await session.execute(
            # 只统计启用中的阶段：停用阶段（例如被合并掉的「核价」）留着行是为了
            # 历史与审计能解析名称，但**不该再出现在漏斗里**占一根 0 柱
            # （2026-12-03 阶段合并）。
            select(OpportunityStage)
            .where(OpportunityStage.status == "active")
            .order_by(OpportunityStage.sequence.asc())
        )
    ).scalars().all()
    stmt = await _scope_filter(
        select(
            Opportunity.stage_id,
            func.count(Opportunity.id),
            func.coalesce(func.sum(Opportunity.expected_amount), 0),
        )
        .where(Opportunity.deleted_at.is_(None), Opportunity.status == "open")
        .group_by(Opportunity.stage_id),
        user,
        Opportunity.owner_id,
        session,
    )
    rows = (await session.execute(stmt)).all()
    stats = {int(sid): (int(count), _f(amount)) for sid, count, amount in rows}
    return [
        {
            "stage_id": stage.id,
            "stage_name": stage.name,
            "sequence": stage.sequence,
            "count": stats.get(stage.id, (0, 0.0))[0],
            "amount": stats.get(stage.id, (0, 0.0))[1],
        }
        for stage in stages
        # 进行中商机的阶段分布：`status='open'` 已过滤成交商机，这里再把
        # **成交阶段**本身剔掉，否则图上永远挂一根「成交 0」的空柱
        # （2026-11-21 巡检；与工作台「各阶段在谈商机分布」同一口径）。
        if not stage.is_win
    ]


async def opportunity_stats(session: AsyncSession, user: CurrentUser) -> dict:
    won_count = (
        await session.execute(
            await _scope_filter(
                select(func.count(Opportunity.id)).where(
                    Opportunity.status == "win", Opportunity.deleted_at.is_(None)
                ),
                user,
                Opportunity.owner_id,
                session,
            )
        )
    ).scalar_one()
    loss_count = (
        await session.execute(
            await _scope_filter(
                select(func.count(Opportunity.id)).where(
                    Opportunity.status == "loss", Opportunity.deleted_at.is_(None)
                ),
                user,
                Opportunity.owner_id,
                session,
            )
        )
    ).scalar_one()
    settled = int(won_count) + int(loss_count)

    return {
        "won_count": int(won_count),
        "loss_count": int(loss_count),
        "win_rate": round(int(won_count) / settled, 4) if settled else 0,
        "loss_rate": round(int(loss_count) / settled, 4) if settled else 0,
        "funnel": await funnel(session, user),
        "stage_conversion": await stage_conversion(session, user),
        "cycle": await opportunity_cycle(session, user),
    }


async def stage_conversion(session: AsyncSession, user: CurrentUser) -> list[dict]:
    """按阶段统计曾经到达过的商机数。允许跳阶段，每个阶段独立去重。"""
    stages = (
        await session.execute(
            # 停用阶段不进"到达过各阶段"图：它们的名字已经不在任何可选列表里，
            # 再画出来只会让人以为系统里还有这些阶段（2026-12-03 阶段合并）。
            select(OpportunityStage)
            .where(OpportunityStage.status == "active")
            .order_by(OpportunityStage.sequence.asc())
        )
    ).scalars().all()

    stmt = (
        select(OpportunityStageHistory.to_stage_id, OpportunityStageHistory.opportunity_id)
        .join(Opportunity, Opportunity.id == OpportunityStageHistory.opportunity_id)
        .where(Opportunity.deleted_at.is_(None))
        .distinct()
    )
    rows = (
        await session.execute(
            await _scope_filter(stmt, user, Opportunity.owner_id, session)
        )
    ).all()

    reached: dict[int, set[int]] = {}
    for stage_id, opportunity_id in rows:
        reached.setdefault(stage_id, set()).add(opportunity_id)

    result: list[dict] = []
    for stage in stages:
        result.append(
            {
                "stage_id": stage.id,
                "stage_name": stage.name,
                "sequence": stage.sequence,
                "reached_count": len(reached.get(stage.id, ())),
                # 兼容旧客户端；业务允许跳阶段，两个阶段的到达数不能相除。
                "conversion_from_previous": None,
            }
        )
    return result


async def opportunity_cycle(session: AsyncSession, user: CurrentUser) -> dict:
    """PRD §23「商机：周期」。

    成交周期 = 从首次进入阶段历史 到 成交 的天数。
    `opportunity_stage_history.duration_seconds` 记录的是在某一阶段的停留时长，
    这里需要的是整单时长，所以取「最早 entered_at → 最新 entered_at」。
    """
    stmt = (
        select(
            OpportunityStageHistory.opportunity_id,
            func.min(OpportunityStageHistory.entered_at),
            func.max(OpportunityStageHistory.entered_at),
        )
        .join(Opportunity, Opportunity.id == OpportunityStageHistory.opportunity_id)
        .where(Opportunity.deleted_at.is_(None), Opportunity.status == "win")
        .group_by(OpportunityStageHistory.opportunity_id)
    )
    rows = (
        await session.execute(
            await _scope_filter(stmt, user, Opportunity.owner_id, session)
        )
    ).all()

    durations: list[float] = []
    for _, first_at, last_at in rows:
        if first_at is None or last_at is None:
            continue
        days = (last_at - first_at).total_seconds() / 86400
        durations.append(days)

    if not durations:
        # ⚠️ 键必须与非空分支**完全一致**（2026-10-14 审查修）：原来少了 `median_days`，
        # 于是接口形状随"有没有样本"变 —— 前端 TS 把它声明成可选所以现在不炸，
        # 但任何按类型直接读 `cycle["median_days"]` 的调用方会 `KeyError`。
        # 空样本给 `None` 而不是 0：0 天会被读成"当天就成交"。
        return {
            "won_with_history": 0,
            "average_days": None,
            "median_days": None,
            "min_days": None,
            "max_days": None,
        }

    durations.sort()
    mid = len(durations) // 2
    median = (
        durations[mid]
        if len(durations) % 2
        else (durations[mid - 1] + durations[mid]) / 2
    )
    return {
        "won_with_history": len(durations),
        "average_days": round(sum(durations) / len(durations), 1),
        "median_days": round(median, 1),
        "min_days": round(durations[0], 1),
        "max_days": round(durations[-1], 1),
    }


async def quote_stats(session: AsyncSession, user: CurrentUser) -> dict:
    quotes = (
        # ⚠️ 必须排除**软删**的报价（2026-10-14 审查）：原实现只做了数据范围过滤，
        # 于是已删除的报价及其版本仍计入 quote_count / average_versions /
        # accept_rate / approval_rate / average_discount 的分子分母。
        # 同模块的 `product_stats` 明确写了"已删除的报价整单排除"，两处口径本就该一致。
        await session.execute(
            await _scope_filter(
                select(Quote).where(Quote.deleted_at.is_(None), draft_scope(Quote, user.id)),
                user,
                Quote.owner_id,
                session,
            )
        )
    ).scalars().all()
    quote_ids = [quote.id for quote in quotes]
    if not quote_ids:
        return {
            "quote_count": 0,
            "average_versions": 0,
            "average_discount": 0,
            "accept_rate": 0,
            "approval_rate": 0,
            "accepted_count": 0,
            "sent_count": 0,
            "voided_count": 0,
            "approval_required_count": 0,
        }

    version_rows = (
        await session.execute(
            select(
                QuoteVersion.quote_id,
                func.count(QuoteVersion.id),
                func.sum(case((QuoteVersion.approval_required.is_(True), 1), else_=0)),
            )
            .where(QuoteVersion.quote_id.in_(quote_ids))
            .group_by(QuoteVersion.quote_id)
        )
    ).all()
    total_versions = sum(int(count) for _, count, _ in version_rows)
    approval_required = sum(int(flag or 0) for _, _, flag in version_rows)

    average_discount = (
        await session.execute(
            select(
                func.avg(
                    case(
                        (
                            QuoteItem.recommended_price_snapshot > 0,
                            (QuoteItem.recommended_price_snapshot - QuoteItem.quoted_price)
                            / QuoteItem.recommended_price_snapshot,
                        ),
                        else_=None,
                    )
                )
            )
            .join(QuoteVersion, QuoteVersion.id == QuoteItem.quote_version_id)
            .where(QuoteVersion.quote_id.in_(quote_ids))
        )
    ).scalar_one()

    accepted = len([quote for quote in quotes if quote.status == "accepted"])
    # 已作废也属于"发出去了、我方终止"：算进已发送分母，但不混进客户拒绝；
    # 单独给 voided_count，看板可以说明"其中我方作废 N 张"。
    voided = len([quote for quote in quotes if quote.status == "voided"])
    sent = len([
        quote for quote in quotes
        if quote.status in ("sent", "accepted", "declined", "voided")
    ])
    return {
        "quote_count": len(quotes),
        "average_versions": round(total_versions / len(quotes), 2),
        "average_discount": round(float(average_discount or 0), 4),
        "accept_rate": round(accepted / sent, 4) if sent else 0,
        "approval_rate": round(approval_required / total_versions, 4) if total_versions else 0,
        "accepted_count": accepted,
        "sent_count": sent,
        "voided_count": voided,
        "approval_required_count": approval_required,
    }


async def customer_stats(session: AsyncSession, user: CurrentUser) -> dict:
    customer_scope = select(Customer).where(Customer.deleted_at.is_(None))
    _stats_owner_ids = await scoped_owner_ids(session, user)
    from app.modules.customer.visibility import customer_scope_clause_from as _cust_clause2

    _stats_clause = _cust_clause2(_stats_owner_ids)
    if _stats_clause is not None:
        customer_scope = customer_scope.where(_stats_clause)
    customers = (await session.execute(customer_scope)).scalars().all()
    by_source: dict[str, int] = {}
    by_level: dict[str, int] = {}
    for customer in customers:
        source = customer.source or "未填写"
        level = "C" if customer.level == "D" else customer.level or "未分级"
        by_source[source] = by_source.get(source, 0) + 1
        by_level[level] = by_level.get(level, 0) + 1

    now = datetime.now(UTC)
    # "本月新建"同样按业务时区（§9.10 复审）：`created_at.date()` 是 UTC 日期，
    # 拿它跟 UTC 月初比，会把北京时间每月 1 日凌晨建档的客户漏掉。
    month_first = today_business().replace(day=1)
    new_this_month = len(
        [
            c
            for c in customers
            if c.created_at and to_business(c.created_at).date() >= month_first
        ]
    )

    # PRD §23「客户：活跃 / 沉睡」：口径由系统配置决定，不写死天数。
    #   活跃 = 最近 N 天内有跟进或业务进展；沉睡 = 两个时钟都超过 M 天（且不是公海）
    active_days = int(await settings_service.get_number(session, "customer_active_days", "days", 30))
    dormant_days = int(await settings_service.get_number(session, "customer_stale_days", "days", 30))
    active_cutoff = now - timedelta(days=active_days)
    dormant_cutoff = now - timedelta(days=dormant_days)

    active_count = 0
    dormant_count = 0
    for customer in customers:
        last = _latest_customer_activity(customer)
        if last is None:
            continue
        if last.tzinfo is None:
            last = last.replace(tzinfo=UTC)
        if last >= active_cutoff:
            active_count += 1
        elif last < dormant_cutoff:
            dormant_count += 1

    # 按在册客户归属统计其全部有效订单，交接客户后仍保留复购事实。
    repeat_customer_ids = (
        await session.execute(
            select(SalesOrder.customer_id)
            .where(
                SalesOrder.status != "cancelled",
                SalesOrder.customer_id.in_(customer_scope.with_only_columns(Customer.id)),
            )
            .group_by(SalesOrder.customer_id)
            .having(func.count(SalesOrder.id) >= 2)
        )
    ).scalars().all()

    return {
        "total": len(customers),
        "new_this_month": new_this_month,
        "active_count": active_count,
        "dormant_count": dormant_count,
        "repeat_customer_count": len(repeat_customer_ids),
        "active_days": active_days,
        "dormant_days": dormant_days,
        "by_source": [
            {"name": k, "value": v} for k, v in sorted(by_source.items(), key=lambda x: -x[1])
        ],
        "by_level": [{"name": k, "value": v} for k, v in sorted(by_level.items())],
    }


def _product_bucket(sid: int | None, nm: str | None, spec: str | None = None) -> object:
    """产品统计的分组键：有 SKU 按 SKU 归并，无 SKU 的定制项按名称+规格单独成行。"""
    if sid is not None:
        return sid
    return f"n:{nm or '定制项'}|{spec or ''}"


async def product_stats(session: AsyncSession, user: CurrentUser, limit: int = 10) -> list[dict]:
    """PRD §23「产品：询盘 / 报价 / 成交 / 失单 / 利润」。

    ## 口径（写在代码里，避免以后各算各的）

    **这几件事必须分开列，不能合成一个"报价次数"**（issue #12）：从前只有一个
    `quote_times` = 该 SKU 在所有报价明细里的行数，不区分草稿/正式、不排除已删报价，
    也不把同一报价的版本修订归一。实测后果：**只复制一个版本（不发送、不成交），
    统计就从 12 次 / ¥105046 涨到 15 次 / ¥126060** —— 报价改得越多，
    产品看起来越赚钱。

    现在拆成：

    - `inquiry_times`          历史兼容字段，商机停用后固定为 0
    - `quote_draft_times`      草稿：明细落在**未发送**的报价版本里
    - `quote_formal_times`     正式报价：明细落在**已提交审批或已发送**的版本里，
                               并按**报价单去重**（同一报价的 V2/V3 修订不重复计数）
    - `version_revision_times` 版本修订次数：这个 SKU 涉及多少个报价版本
    - `quote_quantity`         报价数量（正式 + 草稿都算，看清"报了多少量"）
    - `won_times` / `lost_times` 历史兼容字段，商机停用后固定为 0
    - `order_won_quantity`     **实际成交数量**：来自 `sales_order_items`（订单事实，
                               不是商机需求行）—— 这才是真卖出去的量
    - `quote_estimated_profit` **报价预估毛利**：每张报价单、每个产品仅取最新正式版本，
                               该版本全部明细的 `profit_snapshot × quantity` 累计。
                               ⚠️ 名字里必须带"报价/预估"：它不是实际利润
                               （未成交、未回款、成本未回流），叫「利润」会被当成真赚到的钱。
                               无 `price:manage` 的操作人不返回（issue #5：知道报价和利润
                               就能反推成本）。
    - 已删除的报价整单排除（从前删除报价后统计仍留着那些数字）
    """
    # 商机已停用：旧响应字段留零，仅按报价和实际订单统计产品表现。
    inquiry: dict[int, int] = {}
    won: dict[int, int] = {}
    lost: dict[int, int] = {}

    # ---- 报价侧：正式 / 草稿 / 版本修订 / 预估毛利（issue #12 拆列）----
    #
    # 「正式」的判据：这一版**已经提交过审批或已经发出**（`submitted_at` / `sent_at`
    # 任一非空）。只看 `approval_status` 不够——被驳回或撤回的版本也是"报出去过"的事实。
    # ⚠️ 已删除的报价整单排除：从前没排除，删掉报价统计里还留着那些数字。
    is_formal = or_(
        QuoteVersion.submitted_at.is_not(None),
        QuoteVersion.sent_at.is_not(None),
    )
    quote_rows = (
        await session.execute(
            await _scope_filter(
                select(
                    QuoteItem.sku_id,
                    Quote.id.label("quote_id"),
                    QuoteVersion.id.label("version_id"),
                    QuoteVersion.version_no.label("version_no"),
                    is_formal.label("is_formal"),
                    QuoteItem.quantity,
                    # 定制项（无 SKU）在库里只有明细快照名，要一起取回来：
                    # 否则这些明细会被聚成"未命名产品"，明明有名字却显示成无名。
                    QuoteItem.sku_name_snapshot,
                    QuoteItem.spec_snapshot,
                    # 预估毛利只在正式版本上累计（草稿的报价还没对外，不该算进"报价毛利"）
                    func.coalesce(QuoteItem.profit_snapshot * QuoteItem.quantity, 0).label(
                        "profit"
                    ),
                )
                .join(QuoteVersion, QuoteVersion.id == QuoteItem.quote_version_id)
                .join(Quote, Quote.id == QuoteVersion.quote_id)
                .where(
                    Quote.deleted_at.is_(None),
                    draft_scope(Quote, user.id),
                    or_(~private_draft(QuoteVersion), draft_reader(QuoteVersion, user.id)),
                ),
                user,
                Quote.owner_id,
                session,
            )
        )
    ).all()
    quoted: dict[int, dict] = {}
    # 同一报价单的 V1/V2 是修订，不是两次独立报价；正式毛利只取该报价单该产品的最新正式版本。
    latest_formal: dict[tuple[int | None, int], int] = {}
    # 无 SKU 的定制项**不能都塞进同一个"None 桶"**：它们的产品完全不同
    # （中空板箱、纸托、围板箱、家电外箱…），混成一行会把"防静电周转箱"当代表，
    # 其余产品全被算到它头上（2026-11-21 巡检实测）。用快照名当分组键，
    # 每个定制项单独成行；有 SKU 的仍按 SKU 归并。分组键抽成模块级 `_product_bucket`，
    # 避免嵌套函数把 `product_stats` 的聚合代码切成两段、让软删静态检查误报。

    name_fallback: dict[object, tuple] = {}
    for row in quote_rows:
        sku_id, quote_id, version_id, version_no, formal, quantity, q_name, q_spec, profit = row
        bid = _product_bucket(sku_id, q_name, q_spec)
        if sku_id is None and (q_name or q_spec):
            name_fallback.setdefault(bid, (q_name, q_spec))
        if formal:
            latest_formal[(bid, quote_id)] = max(
                latest_formal.get((bid, quote_id), 0), version_no or 0
            )

    for row in quote_rows:
        sku_id, quote_id, version_id, version_no, formal, quantity, q_name, q_spec, profit = row
        bid = _product_bucket(sku_id, q_name, q_spec)
        acc = quoted.setdefault(
            bid,
            {
                "draft_times": 0,
                "formal_times": 0,
                "quantity": Decimal(0),
                "versions": set(),
                "formal_quotes": set(),
                "profit": Decimal(0),
            },
        )
        acc["versions"].add(version_id)
        if formal:
            acc["formal_times"] += 1
            acc["formal_quotes"].add(quote_id)
            if (version_no or 0) == latest_formal[(bid, quote_id)]:
                acc["profit"] += profit if profit is not None else Decimal(0)
        else:
            acc["draft_times"] += 1
        acc["quantity"] += quantity if quantity is not None else Decimal(0)

    # ---- 实际成交数量：来自订单事实（不是商机需求行）----
    order_rows = (
        await session.execute(
            await _scope_filter(
                select(
                    SalesOrderItem.sku_id,
                    func.coalesce(func.sum(SalesOrderItem.quantity), 0),
                )
                .join(SalesOrder, SalesOrder.id == SalesOrderItem.order_id)
                # ⚠️ 排除**已取消**订单（2026-10-14 审查修）：取消只把订单状态改成
                # `cancelled`、**不删明细**，所以取消单的行一直躺在 `sales_order_items` 里。
                # 同模块另外 15 处统计（签单额、交期、应收、回款…）一律"取消单不计"，
                # 只有这一处漏了 —— 于是 `order_won_quantity`（注释自称"这才是真卖出去的量"）
                # 虚高，与同页"成交（商机事实）"以及订单页的数字互相矛盾。
                .where(
                    SalesOrderItem.sku_id.is_not(None),
                    SalesOrder.status != "cancelled",
                )
                .group_by(SalesOrderItem.sku_id),
                user,
                SalesOrder.owner_id,
                session,
            )
        )
    ).all()
    order_won = {int(sku_id): _f(qty) for sku_id, qty in order_rows}

    # 手工历史订单可能没有询价/报价记录，订单事实本身也必须出现在产品统计。
    sku_ids = set(inquiry) | set(quoted) | set(order_won)
    if not sku_ids:
        return []

    # `quoted` 的键可能是 int（有 SKU）或 "n:名称"（无 SKU 的定制项），
    # 查 SKU 主数据只取 int 的那部分。
    int_ids = [sid for sid in sku_ids if isinstance(sid, int)]
    meta_rows = []
    if int_ids:
        meta_rows = (
            await session.execute(
                select(Sku.id, Sku.sku_code, Sku.specification, Product.name)
                .join(Product, Product.id == Sku.product_id)
                .where(Sku.id.in_(int_ids))
            )
        ).all()
    meta = {row[0]: row[1:] for row in meta_rows}

    # 成本口径字段按权限（与查价/报价详情同判据，issue #5）
    can_see_cost = user.has("price:manage")
    empty = {
        "draft_times": 0, "formal_times": 0, "quantity": Decimal(0),
        "versions": set(), "formal_quotes": set(), "profit": Decimal(0),
    }
    items = []
    for bid in sku_ids:
        sid: int | None
        if isinstance(bid, int):
            code, spec, product_name = meta.get(bid, (None, None, None))
            sid = bid
        else:
            # 定制项：名称/规格取明细快照；产品名留空（没有主数据可挂）
            fb_name, fb_spec = name_fallback.get(bid, (None, None))
            code, spec, product_name = fb_name, fb_spec, None
            sid = None
        acc = quoted.get(bid, empty)
        items.append(
            {
                "sku_id": sid,
                "sku_code": code,
                "specification": spec,
                "product_name": product_name,
                # 需求热度（客户问过）
                "inquiry_times": inquiry.get(bid, 0),
                # 报价侧：草稿与正式分开；正式按**报价单**去重
                "quote_draft_times": acc["draft_times"],
                "quote_formal_times": len(acc["formal_quotes"]),
                "version_revision_times": len(acc["versions"]),
                "quote_quantity": round(acc["quantity"], 2),
                # 成交（商机事实）与实际卖出的量（订单事实）
                "won_times": won.get(bid, 0),
                "lost_times": lost.get(bid, 0),
                "order_won_quantity": order_won.get(bid, Decimal(0)),
                # 报价预估毛利 —— 不是实际利润。无权限者为 None
                "quote_estimated_profit": (
                    round(acc["profit"], 2) if can_see_cost else None
                ),
            }
        )
    items.sort(
        key=lambda x: (-x["quote_formal_times"], -x["quote_draft_times"], -x["inquiry_times"])
    )
    return items[:limit]


async def sales_user_stats(
    session: AsyncSession, user: CurrentUser, limit: int = 20
) -> list[dict]:
    """PRD §23「人员：客户数 / 跟进数 / 商机数 / 报价数 / 成交额 / 回款额」。

    可见范围：管理员/财务看到全部人员；其余角色只看得到数据范围内的
    负责人（原实现无过滤，业务员能看到全公司的成交额与回款额）。

    在职口径（2026-10-04 定）：**不按在职过滤**，与应收/实收统一。销售离职后
    他谈下的单子的业绩仍算他的（文档 :61 签单归属），底层欠款也还得有人收——
    只把离职的人从榜单抹掉，会让"客户数/成交额/回款额"三处口径打架。
    """
    stmt = select(
        User.id,
        User.name,
        # 客户数：每个有效跟进人各算一次，只算私海客户
        select(func.count(CustomerFollower.id))
        .join(Customer, Customer.id == CustomerFollower.customer_id)
        .where(
            CustomerFollower.user_id == User.id,
            CustomerFollower.deleted_at.is_(None),
            Customer.deleted_at.is_(None),
            Customer.pool_status == "private",
        )
        .scalar_subquery(),
        literal(0),  # 历史兼容字段，不再统计商机工作量。
        # ⚠️ 报价这一列原来漏了 `deleted_at`（2026-10-14 审查修）：同一个 stmt 里
        # `customer_count` / `opportunity_count` 都带了，只有它没带 —— 人员榜的
        # "报价数"于是把已删除的报价算成业绩过程量。
        select(func.count(Quote.id))
        .where(Quote.owner_id == User.id, Quote.deleted_at.is_(None), draft_scope(Quote, user.id))
        .scalar_subquery(),
        # 签单额按**签单归属**（不是当前负责人）：销售离职交接后，
        # 他谈下来的单子仍算他的成绩（文档 :61「交接后保留历史业绩归属」）
        select(func.coalesce(func.sum(SalesOrder.total_amount), 0))
        .where(_sales_owner_col() == User.id, SalesOrder.status != "cancelled")
        .scalar_subquery(),
        # 跟进数
        select(func.count(FollowUp.id))
        .where(FollowUp.owner_id == User.id)
        .scalar_subquery(),
        # 回款额（业绩口径，方案 §3.8）：只算财务已确认的，且按**订单负责人**归属——
        # "谁的单，回款就算谁的业绩"。此前按 confirmed_by（财务确认人）聚合，
        # 结果是财务成了收钱最多的人、销售回款业绩全零，还会被直接当成
        # 业务员目标完成额（文档点名"不能直接用作业务员目标完成额"）。
        # 财务自己确认了多少，在「回款中心」按确认人单独看得到，不受影响。
        select(func.coalesce(func.sum(PaymentRecord.received_amount), 0))
        .join(SalesOrder, SalesOrder.id == PaymentRecord.order_id)
        .where(PaymentRecord.status == "confirmed", _sales_owner_col() == User.id)
        .scalar_subquery(),
    )

    owner_ids = await scoped_owner_ids(session, user)
    if owner_ids is not None:
        stmt = stmt.where(User.id.in_(owner_ids))

    rows = (await session.execute(stmt.order_by(User.id.asc()).limit(limit))).all()
    return [
        {
            "user_id": uid,
            "name": name,
            "customer_count": int(customers),
            "opportunity_count": int(opportunities),
            "quote_count": int(quotes),
            "order_amount": _f(order_amount),
            "order_amount_exact": str(order_amount or 0),
            "followup_count": int(followups),
            "received_amount": _f(received),
            "received_amount_exact": str(received or 0),
        }
        for uid, name, customers, opportunities, quotes, order_amount, followups, received in rows
    ]


async def _plan_balances(session: AsyncSession, plans: list[ReceivablePlan]) -> dict[int, Decimal]:
    """按节点扣除已确认回款，供应收汇总和账龄页共用。"""
    if not plans:
        return {}
    received = await payment_service.confirmed_amounts(session, [p.id for p in plans])
    return {p.id: max(Decimal(p.amount or ZERO) - received.get(p.id, ZERO), ZERO)
            for p in plans if p.status != "cancelled"}



def _plan_overdue(plan: ReceivablePlan, balance: Decimal, today: date) -> bool:
    """应收节点是否逾期 —— 委托给**全项目唯一判据**（payment 模块）。

    ⚠️ 别再在这里写第二份公式：2026-10-13 主人拍板把口径统一成
    "到期日已过且没收齐即逾期"（收过部分款也算），改口径只改 `is_plan_overdue` 一处。
    本函数保留只是为了让既有调用点少改动。
    """

    return is_plan_overdue(
        status=plan.status, balance=balance, due_date=plan.due_date, today=today
    )


async def receivable_stats(session: AsyncSession, user: CurrentUser) -> dict:
    """应收与回款汇总——**责任口径**页：计划、实收、未回款全部按当前负责人。

    为什么这一页不用业绩口径：它回答的是"**谁去收这笔钱**"。客户交接后责任跟着
    接手人走，所以计划额与实收都按 `SalesOrder.owner_id`。

    原缺陷（§4.1.3）：计划额按当前负责人、实收按签单归属（`sales_owner_id`），
    客户一交接，实收落在原负责人、计划落在新负责人 —— 原负责人算出"负未回款"，
    新负责人又看不到剩余额。**差额 = 计划 − 实收，两边必须同源**。

    注意：这里不再出现"同一页两列口径不同不是 bug"那种说法——那正是这条缺陷。
    业绩口径（钱算签单人）在业绩榜 / 目标 / 口径页，见 `_sales_owner_col()`。
    """
    plans = (
        await session.execute(
            await _scope_filter(
                select(ReceivablePlan)
                .join(SalesOrder, SalesOrder.id == ReceivablePlan.order_id)
                .where(SalesOrder.status != "cancelled"),
                user,
                SalesOrder.owner_id,
                session,
            )
        )
    ).scalars().all()
    plan_amount = sum((plan.amount for plan in plans if plan.status != "cancelled"), ZERO)
    by_status: dict[str, int] = {}
    for plan in plans:
        by_status[plan.status] = by_status.get(plan.status, 0) + 1
    order_ids = (await session.execute(await _scope_filter(select(SalesOrder.id).where(
        SalesOrder.status != "cancelled"), user, SalesOrder.owner_id, session))).scalars().all()
    cash = await payment_service.allocation_totals(session, order_ids)
    allocated = sum((t["allocated_amount"] for t in cash.values()), ZERO)
    unallocated = sum((t["unallocated_amount"] for t in cash.values()), ZERO)
    balances = await _plan_balances(session, plans)
    today = today_business()
    return {
        "plan_amount": _f(plan_amount),
        "received_amount": _f(sum((t["received_amount"] for t in cash.values()), ZERO)),
        "allocated_amount": _f(allocated),
        "unallocated_amount": _f(unallocated),
        "unsettled_plan_amount": _f(sum(balances.values(), ZERO)),
        # B17-P1（用户已确认）：待回款按节点扣已确认、单节点不为负，与 unsettled 同口径。
        # 旧"总计划-总实收"在预收/超收时为负，且 A 节点超收会抵掉 B 节点欠款；
        # 预收/超收改由 unallocated_amount 单独体现，欠账最多为 0。
        "unreceived_amount": _f(sum(balances.values(), ZERO)),
        "overdue_count": sum(_plan_overdue(p, balances.get(p.id, ZERO), today) for p in plans),
        "by_status": [
            {"name": PLAN_LABEL.get(k, k), "value": v} for k, v in by_status.items()
        ],
    }


async def loss_reason_stats(session: AsyncSession, user: CurrentUser) -> list[dict]:
    rows = (
        await session.execute(
            await _scope_filter(
                select(LossReason.name, func.count(Opportunity.id))
                .join(Opportunity, Opportunity.loss_reason_id == LossReason.id)
                .where(Opportunity.status == "loss", Opportunity.deleted_at.is_(None))
                .group_by(LossReason.name),
                user,
                Opportunity.owner_id,
                session,
            )
        )
    ).all()
    result = [{"name": name, "value": int(count)} for name, count in rows]
    result.sort(key=lambda x: -x["value"])
    return result


# ================================================================== 新增分析维度
# 03-API §35 里列出但此前缺失的三个整接口：leads / pricing / payments

#: 企微来源不进线索分析（2026-12-05 主人口径）。企微好友本质是通讯录，
#: 不是市场线索；混进来会把真实线索的转化率拉到很低，也看不出业务好坏。
WECOM_LEAD_SOURCES = ("企业微信", "企微添加")


async def lead_stats(session: AsyncSession, user: CurrentUser) -> dict:
    """线索分析：来源分布、状态分布、转化率、无效原因。

    线索池里 owner_id 为空的（未分配）也算进总量，否则管理员看到的
    "待分配线索"会凭空消失；但已分配的按数据范围过滤。

    企微来源（企业微信/企微添加）整条线不计入本页任何数字 —— 总数、来源、
    状态、转化率、废弃原因全部排除；企微这条线看客户中心，不拿它评线索转化。

    不统计"平均转化天数"（2026-11-21 主人明确：这个不需要统计）：
    `leads` 没有 converted_at 列，只能从审计日志里反推，口径不可靠。
    """
    from app.modules.lead.followers import lead_scope_clause

    owner_ids = await scoped_owner_ids(session, user)
    scope = [
        or_(Lead.source.is_(None), Lead.source.not_in(WECOM_LEAD_SOURCES)),
    ]
    clause = lead_scope_clause(owner_ids, include_unassigned=user.has("lead:assign"))
    if clause is not None:
        scope.append(clause)
    leads = (await session.execute(
        select(Lead.source, Lead.status).where(Lead.deleted_at.is_(None), *scope)
    )).all()

    by_source: dict[str, int] = {}
    by_status: dict[str, int] = {}
    for source, status in leads:
        source = source or "未填写"
        by_source[source] = by_source.get(source, 0) + 1
        by_status[status] = by_status.get(status, 0) + 1

    # 废弃会移入回收站。只在这项统计保留它；普通删除不改变状态。
    reason = func.coalesce(func.nullif(func.trim(Lead.invalid_reason), ""), "未填写").label("reason")
    reason_count = func.count(Lead.id)
    invalid_reasons = (await session.execute(
        select(reason, reason_count)
        .where(Lead.status == "invalid", *scope)
        .group_by(reason)
        .order_by(reason_count.desc(), reason)
    )).all()

    total = len(leads)
    converted = by_status.get("converted", 0)
    return {
        "total": total,
        "converted_count": converted,
        "conversion_rate": round(converted / total, 4) if total else 0,
        "by_source": [
            {"name": k, "value": v} for k, v in sorted(by_source.items(), key=lambda x: -x[1])
        ],
        "by_status": [
            {"name": LEAD_STATUS_LABEL.get(k, k), "value": v}
            for k, v in sorted(by_status.items(), key=lambda x: -x[1])
        ],
        "invalid_reasons": [
            {"name": k, "value": v}
            for k, v in invalid_reasons
        ],
    }


async def pricing_stats(session: AsyncSession, user: CurrentUser) -> dict:
    """价格与核价分析：低价审批率、让价幅度、按客户等级的报价水平。

    让价 = (建议价快照 - 实际报价) / 建议价快照。
    这是"业务实际让了多少"，不是"折扣权限"——两者口径不同，别混用。
    """
    stmt = (
        select(QuoteItem, QuoteVersion, Customer.level)
        .join(QuoteVersion, QuoteVersion.id == QuoteItem.quote_version_id)
        .join(Quote, Quote.id == QuoteVersion.quote_id)
        .outerjoin(Customer, Customer.id == Quote.customer_id)
        .where(Quote.deleted_at.is_(None), draft_scope(Quote, user.id),
               or_(~private_draft(QuoteVersion), draft_reader(QuoteVersion, user.id)))
    )
    rows = (
        await session.execute(await _scope_filter(stmt, user, Quote.owner_id, session))
    ).all()

    total_items = len(rows)
    discounted: list[float] = []
    need_approval = 0
    by_level: dict[str, list[Decimal]] = {}

    for item, _version, level in rows:
        if item.approval_required:
            need_approval += 1
        quoted_price = item.quoted_price
        by_level.setdefault("C" if level == "D" else level or "未分级", []).append(quoted_price)
        recommended = item.recommended_price_snapshot
        if recommended and recommended > 0:
            # 折扣率是比率（Q3）：Decimal 计算、float 输出
            discounted.append(float((recommended - quoted_price) / recommended))

    return {
        "item_count": total_items,
        "approval_required_count": need_approval,
        "low_price_approval_rate": (
            round(need_approval / total_items, 4) if total_items else 0
        ),
        "average_discount_rate": (
            round(sum(discounted) / len(discounted), 4) if discounted else 0
        ),
        "max_discount_rate": round(max(discounted), 4) if discounted else 0,
        "average_quoted_price_by_level": [
            {
                "level": level,
                "item_count": len(prices),
                "average_price": round(sum(prices) / len(prices), 2),
            }
            for level, prices in sorted(by_level.items())
        ],
    }


async def payment_stats(session: AsyncSession, user: CurrentUser) -> dict:
    """回款分析：应收状态分布、逾期账龄分布、回款方式分布。

    账龄按「今天 - 应收日期」分档，只统计还没结清的节点。
    """
    plans = (
        await session.execute(
            await _scope_filter(
                select(ReceivablePlan)
                .join(SalesOrder, SalesOrder.id == ReceivablePlan.order_id)
                .where(SalesOrder.status != "cancelled"),
                user,
                SalesOrder.owner_id,
                session,
            )
        )
    ).scalars().all()

    today = today_business()
    buckets = {"未到期": 0, "1-30 天": 0, "31-60 天": 0, "61-90 天": 0, "90 天以上": 0}
    balances = await _plan_balances(session, plans)
    overdue_amount = ZERO
    overdue_node_count = 0
    for plan in plans:
        balance = balances.get(plan.id, ZERO)
        if balance <= ZERO:
            continue
        if plan.due_date is None:
            continue
        # ⚠️ 逾期判定走**全项目唯一判据**（2026-10-14 审查修）。
        #
        # 原实现只按"到期日已过"分档，**完全忽略 `status == "overdue"`**：
        # 而 `POST /receivables/{id}/mark-overdue` 允许把**未到期**的节点人工标成
        # 逾期（只挡 `paid`/`cancelled`）。于是同一个节点：应收列表、工作台
        # `overdue_receivable_count`、`/analytics/receivables` 都算逾期，
        # **只有这里算"未到期"** —— 账龄页的 `overdue_node_count` /
        # `overdue_amount` 少一笔。`is_plan_overdue` 的 docstring 自己写着
        # "改口径时**只改这一处**"。
        #
        # 分档仍按 `due_date` 算天数（账龄本来就要天数），但"算不算逾期"用统一判据。
        if not is_plan_overdue(
            status=plan.status, balance=balance, due_date=plan.due_date, today=today
        ):
            buckets["未到期"] += 1
            continue
        overdue_amount += balance
        overdue_node_count += 1
        overdue_days = (today - plan.due_date).days if plan.due_date else 0
        if plan.due_date is None or overdue_days <= 0:
            # 人工标了逾期，但到期日还没到（或恰好是今天）——
            # 计入逾期节点数与金额，但不属于按逾期天数划分的区间
            pass
        elif overdue_days <= 30:
            buckets["1-30 天"] += 1
        elif overdue_days <= 60:
            buckets["31-60 天"] += 1
        elif overdue_days <= 90:
            buckets["61-90 天"] += 1
        else:
            buckets["90 天以上"] += 1

    method_stmt = (
        select(PaymentRecord.payment_method, func.coalesce(func.sum(PaymentRecord.received_amount), 0))
        .select_from(PaymentRecord)
        .join(SalesOrder, SalesOrder.id == PaymentRecord.order_id)
        .where(PaymentRecord.status == "confirmed")
        .group_by(PaymentRecord.payment_method)
    )
    method_rows = (
        await session.execute(
            await _scope_filter(method_stmt, user, SalesOrder.owner_id, session)
        )
    ).all()

    return {
        "plan_count": len(plans),
        "overdue_node_count": overdue_node_count,
        "overdue_amount": _f(overdue_amount.quantize(Decimal("0.01"))),
        "aging": [{"name": k, "value": v} for k, v in buckets.items()],
        "by_payment_method": [
            {"name": method or "未填写", "value": _f(amount)} for method, amount in method_rows
        ],
    }


# ================================================================== 交期与履约
# 文档 §3.5 / 场景13。跟单里程碑（order_milestones）与发货批次
# （order_shipment_batches）此前**只有写入、没有读取**——跟单员登记的实际日期
# 没有任何页面消费，"我们有多少单按期交的"系统答不出来。这一节把交期接进分析层。
#
# 口径显式定义在这里，前端文案按这里的说法写，避免出现"看板说没有、提醒说逾期"：
#
# - **准时**：首批发货实际日期 ≤ 明确交期类型后的计划发货日（到货日减运输天数）。
#   首批发货日期 = 该订单已发货批次里 `actual_ship_date` 的最小值，与里程碑
#   `first_shipment` 节点同源。**没填交期的订单不进准时率分母**——判不了，
#   既不能算准时也不能算延迟；这类单量单独报（`undated_delivered_count`）。
# - **延迟天数**：首批发货日期 − 交期；平均/最大只对延迟单取。
# - **逾期节点**：与 `milestones.notify_overdue_milestones`（销售每天收到的逾期
#   提醒）**同一口径**——未取消订单里计划日已过、实际日期未登记的节点。两处口径
#   若不同，就会出现"提醒说逾期、看板说没有"。
# - **在跟风险单**：未完成未取消、且尚无任何已发货批次，交期已过（已超期未发）
#   或 7 天内到期（临近）。
# - 数据范围按**当前负责人**（`owner_id`）过滤：交期是"活"，谁接手谁盯，与应收/
#   账龄同口径；业绩类指标才按签单归属（文档 §3.8）。
#
# 窗口：准时率与趋势只看**近 12 个月**内的首批发货（再往前的单参考价值低，且会
# 把趋势压平）；在跟风险看的是当前未完成的单，不受窗口限制。

#: 还在跟的订单状态（未完成、未取消）——交期风险只看这些
OPEN_ORDER_STATUSES: tuple[str, ...] = ("pending", "in_production", "shipped")

#: 「临近交期」预警窗口（天）
DUE_SOON_DAYS = 7

#: 准时率与趋势的回看窗口（月）
DELIVERY_WINDOW_MONTHS = 12


def _delivery_month_series(today: date) -> list[str]:
    """近 N 个月（含本月）的月份键，升序。与 order_payment_trend 同一套做法。"""
    series: list[str] = []
    year, month = today.year, today.month
    for _ in range(DELIVERY_WINDOW_MONTHS):
        series.append(f"{year:04d}-{month:02d}")
        month -= 1
        if month == 0:
            month = 12
            year -= 1
    series.reverse()
    return series


async def delivery_stats(
    session: AsyncSession, user: CurrentUser, risk_limit: int = 20
) -> dict:
    """交期履约：准时交付率、延迟天数、逾期节点分布、在跟风险单。"""
    today = today_business()
    risk_limit = max(1, min(risk_limit, 100))

    order_rows = (
        await session.execute(
            await _scope_filter(
                select(
                    SalesOrder.id,
                    SalesOrder.order_no,
                    SalesOrder.customer_id,
                    SalesOrder.owner_id,
                    SalesOrder.status,
                    SalesOrder.delivery_date,
                    SalesOrder.delivery_kind,
                    SalesOrder.transit_days,
                ).where(SalesOrder.status != "cancelled"),
                user,
                # 交期是责任口径，不是业绩口径：交接后由接手人负责盯交期，
                # 所以按当前负责人过滤（与应收/账龄一致，见 receivable_stats）
                SalesOrder.owner_id,
                session,
            )
        )
    ).all()
    order_ids = [row.id for row in order_rows]

    # 首批发货日期：已发货批次里最早的实际发货日
    first_ship: dict[int, date] = {
        order_id: shipped_on
        for order_id, shipped_on in (
            await session.execute(
                select(
                    OrderShipmentBatch.order_id,
                    func.min(OrderShipmentBatch.actual_ship_date),
                )
                .where(
                    OrderShipmentBatch.order_id.in_(order_ids),
                    OrderShipmentBatch.status == "shipped",
                    OrderShipmentBatch.actual_ship_date.is_not(None),
                )
                .group_by(OrderShipmentBatch.order_id)
            )
        ).all()
    }

    # 逾期节点：口径与每日逾期提醒严格一致（见 milestones.notify_overdue_milestones）
    overdue_by_node: dict[str, int] = {}
    overdue_order_ids: set[int] = set()
    for order_id, node, planned, actual in (
        await session.execute(
            select(
                OrderMilestone.order_id,
                OrderMilestone.node,
                OrderMilestone.planned_date,
                OrderMilestone.actual_date,
            ).where(OrderMilestone.order_id.in_(order_ids), OrderMilestone.skipped_at.is_(None))
        )
    ).all():
        if actual is not None or planned is None or planned >= today:
            continue
        overdue_by_node[node] = overdue_by_node.get(node, 0) + 1
        overdue_order_ids.add(order_id)

    owner_names = {
        uid: name
        for uid, name in (
            await session.execute(
                select(User.id, User.name).where(
                    User.id.in_({row.owner_id for row in order_rows if row.owner_id})
                )
            )
        ).all()
    }
    customer_names = {
        cid: name
        for cid, name in (
            await session.execute(
                select(Customer.id, Customer.name).where(
                    Customer.id.in_({row.customer_id for row in order_rows if row.customer_id})
                )
            )
        ).all()
    }

    series = _delivery_month_series(today)
    window_start = date.fromisoformat(f"{series[0]}-01")

    open_count = 0
    no_due_date_open_count = 0
    due_soon_count = 0
    risk_orders: list[dict] = []
    delivered_count = 0
    undated_delivered_count = 0
    on_time_count = 0
    late_count = 0
    delay_days: list[int] = []
    by_owner: dict[int | None, dict] = {}
    trend: dict[str, dict[str, int]] = {}

    for row in order_rows:
        shipped_on = first_ship.get(row.id)
        # 客户交期 → 建议发货日（到货类减运输天数）。与订单详情、批次指标
        # 共用同一份换算（第九批 §9.8）—— 此处原本是**唯一**区分交期类型的地方，
        # 另两处没区分，同一个指标能算出相反的符号。
        due = suggested_ship_date(
            row.delivery_date, row.delivery_kind, row.transit_days
        )

        # ---- 在跟：交期风险（未发货才算风险，已发首批发货的不在风险里）----
        if row.status in OPEN_ORDER_STATUSES:
            open_count += 1
            if due is None:
                no_due_date_open_count += 1
            elif shipped_on is None:
                days_overdue = (today - due).days
                if days_overdue > 0:
                    risk_orders.append(
                        {
                            "order_id": row.id,
                            "order_no": row.order_no,
                            "customer_name": customer_names.get(row.customer_id),
                            "owner_id": row.owner_id,
                            "owner_name": owner_names.get(row.owner_id) if row.owner_id else None,
                            "delivery_date": due.isoformat(),
                            "days_overdue": days_overdue,
                            "status": row.status,
                            "status_label": ORDER_STATUS_LABEL.get(row.status, row.status),
                        }
                    )
                elif -days_overdue <= DUE_SOON_DAYS:
                    due_soon_count += 1

        # ---- 交付事实：只看窗口内已发首批发货的单 ----
        if shipped_on is None or shipped_on < window_start:
            continue
        if due is None:
            undated_delivered_count += 1
            continue

        delivered_count += 1
        delay = (shipped_on - due).days
        bucket = trend.setdefault(_month_key(shipped_on) or "", {"on_time": 0, "late": 0})
        owner_bucket = by_owner.setdefault(
            row.owner_id, {"order_count": 0, "on_time": 0, "late": 0, "delay_total": 0}
        )
        owner_bucket["order_count"] += 1
        if delay <= 0:
            on_time_count += 1
            bucket["on_time"] += 1
            owner_bucket["on_time"] += 1
        else:
            late_count += 1
            delay_days.append(delay)
            bucket["late"] += 1
            owner_bucket["late"] += 1
            owner_bucket["delay_total"] += delay

    def _rate(on_time: int, total: int) -> float:
        return round(on_time / total, 4) if total else 0.0

    by_owner_rows = [
        {
            "owner_id": owner_id,
            "owner_name": owner_names.get(owner_id) or "未分配",
            "order_count": data["order_count"],
            "on_time_count": data["on_time"],
            "late_count": data["late"],
            "on_time_rate": _rate(data["on_time"], data["order_count"]),
            "average_delay_days": (
                round(data["delay_total"] / data["late"], 1) if data["late"] else None
            ),
        }
        for owner_id, data in by_owner.items()
        if data["order_count"] > 0
    ]
    by_owner_rows.sort(key=lambda item: (-item["order_count"], item["owner_id"] or 0))

    risk_orders.sort(key=lambda item: (-item["days_overdue"], item["order_no"]))

    # ---- 批次偏差（场景13「受影响节点、批次数量、实际状态和未发量」）----
    # 按时率 bisher 只看"首批发货 vs 交期"，于是**后几批拖了完全不影响这个数**，
    # 页面上也看不到——"是不是分批把交期拖了"就只能自己去翻批次表。
    # 这里把批次偏差接进同一口径：谁晚、晚几天、什么原因，一处算完三处用。
    batch_risks: list[dict] = []
    batch_order_ids: set[int] = set()
    late_batch_count = 0
    missing_reason_count = 0
    order_by_id = {row.id: row for row in order_rows}
    for order_id, batch_no, planned, actual, reason in (
        await session.execute(
            select(
                OrderShipmentBatch.order_id,
                OrderShipmentBatch.batch_no,
                OrderShipmentBatch.planned_date,
                OrderShipmentBatch.actual_ship_date,
                OrderShipmentBatch.overdue_reason,
            ).where(
                OrderShipmentBatch.order_id.in_(order_ids),
                OrderShipmentBatch.status != "cancelled",
            )
        )
    ).all():
        if planned is None:
            continue
        deviation = (actual - planned).days if actual is not None else (today - planned).days
        if deviation <= 0:
            continue
        batch_order_ids.add(order_id)
        late_batch_count += 1
        if not reason:
            # 晚了但没填原因：**能算出"晚了几天"，算不出"为什么"**。
            # 这个计数就是提醒"归因还欠着"，不是错误，但要能被看见。
            missing_reason_count += 1
        order_row = order_by_id.get(order_id)
        batch_risks.append(
            {
                "order_id": order_id,
                "order_no": order_row.order_no if order_row else None,
                "customer_name": customer_names.get(order_row.customer_id) if order_row else None,
                "owner_name": (
                    owner_names.get(order_row.owner_id)
                    if order_row and order_row.owner_id
                    else None
                ),
                "batch_no": batch_no,
                "planned_date": planned.isoformat(),
                "actual_ship_date": actual.isoformat() if actual else None,
                "deviation_days": deviation,
                "overdue_reason": reason,
                "shipped": actual is not None,
            }
        )
    batch_risks.sort(key=lambda item: (-item["deviation_days"], item["order_no"] or ""))

    return {
        "summary": {
            "open_order_count": open_count,
            "no_due_date_open_count": no_due_date_open_count,
            "due_soon_order_count": due_soon_count,
            "risk_order_count": len(risk_orders),
            "overdue_node_count": sum(overdue_by_node.values()),
            "overdue_order_count": len(overdue_order_ids),
            "delivered_order_count": delivered_count,
            "undated_delivered_count": undated_delivered_count,
            "on_time_count": on_time_count,
            "late_count": late_count,
            "on_time_rate": _rate(on_time_count, delivered_count),
            "average_delay_days": (
                round(sum(delay_days) / len(delay_days), 1) if delay_days else None
            ),
            "max_delay_days": max(delay_days) if delay_days else None,
            # 分批口径：交期里最容易被漏掉的那一半
            "batch_deviation_order_count": len(batch_order_ids),
            "late_batch_count": late_batch_count,
            "late_batch_without_reason_count": missing_reason_count,
            "window_months": DELIVERY_WINDOW_MONTHS,
            "due_soon_days": DUE_SOON_DAYS,
        },
        "by_owner": by_owner_rows,
        "overdue_nodes": [
            {"name": node_label(node), "value": count}
            for node, count in sorted(overdue_by_node.items(), key=lambda kv: -kv[1])
        ],
        "trend": [
            {
                "month": m,
                "label": f"{int(m[5:7])}月",
                "on_time": trend.get(m, {}).get("on_time", 0),
                "late": trend.get(m, {}).get("late", 0),
            }
            for m in series
        ],
        "risk_orders": risk_orders[:risk_limit],
        # 分批延期清单：页面直接显示，不用再去翻批次表
        "batch_risks": batch_risks[:risk_limit],
    }


# ================================================================== 主管视图
# PRD §4.2 主管工作台：团队任务 / 团队逾期 / 待审批报价 / 商机漏斗 /
# 风险商机 / 客户分配 / 团队成交情况。
# 这些是**团队维度**指标，必须按角色数据范围判定能否展示（见下）。

# 能看到团队视图的数据范围。`self` 的人只有自己的数据，
# 给他返回"团队"指标等于泄露全公司数据（这类越权本项目已经修过多次）。
TEAM_SCOPES = {"department", "department_and_sub", "all"}


def _won_this_month_cte(month_start):
    """「本月成交」的**唯一判据**：本月**进入赢单阶段**的商机。

    ⚠️ 不能用 `Opportunity.updated_at`：它由 TimestampMixin 的 `onupdate` 在任何一次
    编辑时刷新，回答的是"最后一次被改动的时间"。用它会把 8 月成交、10 月被改一次
    跟进的单算进 10 月，也会让本月成交的单在次月被编辑后**滚出**当月统计
    （2026-10-14 审查）。`Opportunity` 没有 `won_at` 列，正确来源是阶段历史
    `entered_at` —— 与 `opportunity_cycle`（用 max(entered_at)）同一份数据。

    抽成一处的原因：`team_summary` 的团队合计与成员明细各写了一遍同样的条件，
    口径必然漂移（这正是"同一个判据铺了 N 处只改 M 处"的老毛病）。
    """
    win_stage_ids = select(OpportunityStage.id).where(OpportunityStage.is_win.is_(True))
    return (
        select(Opportunity.id)
        .join(
            OpportunityStageHistory,
            OpportunityStageHistory.opportunity_id == Opportunity.id,
        )
        .where(
            Opportunity.deleted_at.is_(None),
            Opportunity.status == "win",
            OpportunityStageHistory.to_stage_id.in_(win_stage_ids),
            OpportunityStageHistory.entered_at >= month_start,
        )
        .distinct()
    )


def _team_net_goods_rows(month_start: datetime, owner_ids: list[int] | None):
    owner = _sales_owner_col()
    complete = _complete_order_amounts()
    orders = (
        select(
            owner.label("owner_id"),
            case((complete, SalesOrder.goods_amount + SalesOrder.discount_amount), else_=0).label("amount"),
            case((complete, 0), else_=1).label("unverified"),
        )
        .select_from(SalesOrder)
        .where(*_month_order_terms(month_start))
    )
    refund = _goods_refund_expr()
    refunds = _settled_returns(month_start).with_only_columns(owner, -refund, literal(0)).where(refund != 0)
    if owner_ids is not None:
        orders, refunds = orders.where(owner.in_(owner_ids)), refunds.where(owner.in_(owner_ids))
    rows = union_all(orders, refunds).subquery()
    return (
        select(rows.c.owner_id, User.status, func.sum(rows.c.amount), func.sum(rows.c.unverified))
        .outerjoin(User, User.id == rows.c.owner_id)
        .group_by(rows.c.owner_id, User.status)
    )


async def team_summary(session: AsyncSession, user: CurrentUser) -> dict:
    """主管工作台汇总。

    数据范围是 `self` 时返回 `is_team_view: False` 与空指标，
    由前端隐藏整块——**不是**返回全员数据再靠前端不显示。
    """
    if user.data_scope not in TEAM_SCOPES:
        return {"is_team_view": False, "data_scope": user.data_scope}

    is_admin = "admin" in user.roles
    can_view_tasks = is_admin or user.has("task:view")
    can_view_opportunities = False  # 商机指标已退出当前业务统计
    can_view_orders = user.has("order:view")
    now = datetime.now(UTC)
    # 团队月度指标与工作台使用同一业务时区。
    today = today_business()
    month_start = business_day_start(today.year, today.month, 1)
    owner_ids = await scoped_owner_ids(session, user)

    def scoped(stmt: Select, column) -> Select:
        """团队指标只看数据范围内的负责人；all 时不加限制。"""
        if owner_ids is None:
            return stmt
        return stmt.where(column.in_(owner_ids))

    # 团队成员（在岗、且在范围内）
    member_stmt = select(User).where(User.status == "active")
    if owner_ids is not None:
        member_stmt = member_stmt.where(User.id.in_(owner_ids))
    members = (await session.execute(member_stmt.order_by(User.id.asc()))).scalars().all()
    member_ids = [m.id for m in members]

    # 用同一批数据计算团队总数和停用员工小计，无负责人任务仍计入原团队口径。
    disabled = User.status.in_(("disabled", "archived"))
    disabled_task_count = 0
    if can_view_tasks:
        overdue = Task.due_at < now
        team_task_count, team_overdue_count, disabled_task_count, disabled_overdue_count = (
            await session.execute(
                scoped(
                    select(
                        func.count(Task.id),
                        func.count(Task.id).filter(overdue),
                        func.count(Task.id).filter(disabled),
                        func.count(Task.id).filter(disabled, overdue),
                    )
                    .select_from(Task)
                    .outerjoin(User, User.id == Task.owner_id)
                    .where(Task.status.in_(["pending", "doing"])),
                    Task.owner_id,
                )
            )
        ).one()

    # 待审批报价（团队提交的）
    pending_approval = (
        await session.execute(
            scoped(
                select(func.count(ApprovalInstance.id)).where(
                    ApprovalInstance.status == "pending"
                ),
                ApprovalInstance.applicant_id,
            )
        )
    ).scalar_one()

    # 公海客户数（客户没有默认负责人；公海 = 没人跟进、可被领取）
    unassigned_customers = (
        await session.execute(
            select(func.count(Customer.id)).where(
                Customer.deleted_at.is_(None), Customer.pool_status == "public"
            )
        )
    ).scalar_one()

    # 团队成交情况（本月）
    #
    # ⚠️ 「本月**成交**」的判据必须是"**进入赢单阶段的时间**"
    # （`opportunity_stage_history.entered_at`），**不能**用 `Opportunity.updated_at`：
    # `updated_at` 由 TimestampMixin 的 `onupdate` 在任何一次编辑时刷新，它回答的是
    # "最后一次被改动的时间"。用它的后果（2026-10-14 审查）：
    #   · 8 月成交的单在 10 月被改一次跟进/需求明细，就被算进 **10 月**的成交；
    #   · 本月成交的单次月被编辑，就**滚出**当月统计。
    # 这两个数字是考核口径（前端渲染成"本月团队成交"计数与成交额）。
    # `Opportunity` 没有 `won_at` 列，正确来源就是阶段历史 —— 与
    # `opportunity_cycle`（:896 用 max(entered_at)）同一份数据。
    disabled_won_count = 0
    if can_view_opportunities:
        won_ids = _won_this_month_cte(month_start)
        won_count, won_amount, disabled_won_count, disabled_won_amount = (
            await session.execute(
                scoped(
                    select(
                        func.count(Opportunity.id),
                        func.coalesce(func.sum(Opportunity.expected_amount), 0),
                        func.count(Opportunity.id).filter(disabled),
                        func.coalesce(func.sum(Opportunity.expected_amount).filter(disabled), 0),
                    )
                    .select_from(Opportunity)
                    .outerjoin(User, User.id == Opportunity.owner_id)
                    .where(Opportunity.id.in_(won_ids)),
                    Opportunity.owner_id,
                )
            )
        ).one()

    # 团队成员明细：各自的待办 / 逾期 / 本月成交额 / 待跟进客户
    stale_date = now - timedelta(
        days=int(await settings_service.get_number(session, "customer_stale_days", "days", 30))
    )
    # 按负责人批量聚合，避免成员数 × 4 次查询（团队 50 人时会变成约 200 次）。
    # 结果按 member_id 建索引，成员没有数据时仍返回 0，保持原接口结构和口径。
    member_stats: dict[int, dict[str, object]] = {
        member_id: {"todo": 0, "overdue": 0, "amount": ZERO, "stale": 0}
        for member_id in member_ids
    }
    if member_ids and can_view_tasks:
        task_rows = (
            await session.execute(
                select(
                    Task.owner_id,
                    func.count(Task.id).label("todo"),
                    func.sum(
                        case(
                            (
                                Task.due_at < now,
                                1,
                            ),
                            else_=0,
                        )
                    ).label("overdue"),
                )
                .where(
                    Task.owner_id.in_(member_ids),
                    Task.status.in_(["pending", "doing"]),
                )
                .group_by(Task.owner_id)
            )
        ).all()
        for owner_id, todo, overdue in task_rows:
            member_stats[owner_id]["todo"] = int(todo or 0)
            member_stats[owner_id]["overdue"] = int(overdue or 0)

    if member_ids and can_view_opportunities:
        won_rows = (
            await session.execute(
                select(
                    Opportunity.owner_id,
                    func.coalesce(func.sum(Opportunity.expected_amount), 0).label("amount"),
                )
                .where(
                    Opportunity.owner_id.in_(member_ids),
                    Opportunity.id.in_(won_ids),
                )
                .group_by(Opportunity.owner_id)
            )
        ).all()
        for owner_id, amount in won_rows:
            member_stats[owner_id]["amount"] = amount or ZERO

    if member_ids:
        stale_rows = (
            await session.execute(
                select(
                    CustomerFollower.user_id,
                    func.count(CustomerFollower.customer_id).label("stale"),
                )
                .join(Customer, Customer.id == CustomerFollower.customer_id)
                .where(
                    CustomerFollower.user_id.in_(member_ids),
                    CustomerFollower.deleted_at.is_(None),
                    Customer.deleted_at.is_(None),
                    Customer.pool_status == "private",
                    _customer_stale_clause(stale_date),
                )
                .group_by(CustomerFollower.user_id)
            )
        ).all()
        for owner_id, stale in stale_rows:
            member_stats[owner_id]["stale"] = int(stale or 0)

    member_net_goods = {}
    team_net_goods = {}
    disabled_net_goods = {}
    unattributed_net_goods = {}
    if can_view_orders:
        net_rows = (await session.execute(_team_net_goods_rows(month_start, owner_ids))).all()

        def net_goods(amount, unverified):
            return None if unverified else format(amount, ".2f")

        def subtotal(rows):
            return net_goods(sum((row[2] for row in rows), ZERO), any(row[3] for row in rows))

        member_net_goods = {owner_id: net_goods(amount, unverified) for owner_id, _, amount, unverified in net_rows}
        team_net_goods["month_net_goods"] = subtotal(net_rows)
        inactive_rows = [row for row in net_rows if row[1] in ("disabled", "archived")]
        if inactive_rows:
            disabled_net_goods["month_net_goods"] = subtotal(inactive_rows)
        unattributed_rows = [row for row in net_rows if row[1] not in ("active", "disabled", "archived")]
        if unattributed_rows:
            unattributed_net_goods["unattributed_month_net_goods"] = subtotal(unattributed_rows)

    per_member: list[dict] = []
    for member in members:
        stats = member_stats[member.id]
        per_member.append(
            {
                "user_id": member.id,
                "name": member.name,
                **({
                    "todo_count": int(stats["todo"]),
                    "overdue_count": int(stats["overdue"]),
                } if can_view_tasks else {}),
                **({"won_amount_this_month": _f(stats["amount"])} if can_view_opportunities else {}),
                **({"month_net_goods": member_net_goods.get(member.id, "0.00")} if can_view_orders else {}),
                "stale_customer_count": int(stats["stale"]),
            }
        )

    return {
        "is_team_view": True,
        "data_scope": user.data_scope,
        "member_count": len(member_ids),
        **({
            "team_task_count": int(team_task_count),
            "team_overdue_count": int(team_overdue_count),
        } if can_view_tasks else {}),
        "pending_approval_count": int(pending_approval),
        "unassigned_customer_count": int(unassigned_customers),
        **({
            "team_won_count_this_month": int(won_count),
            "team_won_amount_this_month": _f(won_amount),
            "risky_opportunities": await risk_opportunities(session, user, limit=10),
            "funnel": await funnel(session, user),
        } if can_view_opportunities else {}),
        **team_net_goods,
        **unattributed_net_goods,
        "members": per_member,
        "disabled_members": {
            **({
                "todo_count": int(disabled_task_count),
                "overdue_count": int(disabled_overdue_count),
            } if can_view_tasks else {}),
            **({"won_amount_this_month": _f(disabled_won_amount)} if can_view_opportunities else {}),
            **disabled_net_goods,
        } if disabled_task_count or disabled_won_count or disabled_net_goods else None,
    }
