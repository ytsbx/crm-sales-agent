"""样品业务逻辑（PRD §19、02-ER §13）。"""

from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import Select, case, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.data_scope import scoped_owner_ids
from app.core.deps import CurrentUser
from app.core.draft_visibility import draft_scope, ensure_draft_access
from app.core.errors import AppError, ErrorCode
# 附件写入的锁定判据只有一处（`file/access.py`），上传闸门与本处共用同一份
from app.modules.file.access import sample_write_lock_label_for
from app.modules.customer.model import Customer
from app.modules.opportunity.model import Opportunity
from app.modules.product.model import Sku
from app.modules.sample.model import (
    CONFIRM_STATUS_LABEL,
    can_delete_sample,
    can_terminate_sample,
    SHIP_APPROVAL_LABEL,
    SAMPLE_STATUS_LABEL,
    SAMPLE_TRANSITIONS,
    SampleItem,
    SampleRequest,
    SampleShipment,
)

# 积分口径（工时 × 10）只在 schema 里定义一处，这里引用它算派生值
from app.modules.sample.schema import POINTS_PER_HOUR  # noqa: E402

ZERO = Decimal(0)


def _f(value) -> Decimal | None:
    # 库刻度 Numeric(16,2)/(16,3)/(8,2)/(12,2)，原 round(float,4) 无损；
    # 批7 改 Decimal 透传，JSON 出口按原值渲染（B21-01）。
    return value


#: 制作依据的四种状态（R06，2026-10-06）。光看 `basis_files` 空不空是分不出
#: "这块功能当时还没上线"和"登记的人明确没选"的——而这两件事在事后对账时
#: 意义完全相反：前者是"当时没记，不可考"，后者是"有人做过一个判断，就是没有"。
BASIS_STATE_LABEL = {
    "not_made": "尚未登记制作完成",
    "unknown": "历史未知（登记时系统还没有这个功能）",
    "none": "登记时明确未选",
    "specified": "已指定依据",
}


def basis_state(request: SampleRequest) -> str:
    """制作依据处于哪种状态（`BASIS_STATE_LABEL` 的键）。

    - `not_made`：还没登记制作完成 —— 这时候问"依据是什么"本来就无从谈起；
    - `unknown`：制作完成了，但 `basis_files` 是 NULL —— 那是**功能上线前**的老单，
      当时这个字段根本不存在。是"当时没记"，不是"当时没有"；
    - `none`：登记的人**明确没选**任何依据（存的是空列表，是一次真实的判断）；
    - `specified`：指定了依据。
    """
    if request.basis_files:
        return "specified"
    if request.basis_files is None:
        return "unknown" if request.made_at else "not_made"
    return "none"


def serialize_item(item: SampleItem, sku: Sku | None = None) -> dict:
    source = item.source_snapshot
    return {
        "id": item.id,
        "sample_request_id": item.sample_request_id,
        "sku_id": item.sku_id,
        # 定制项（场景09）：没有 SKU 时用需求编号/需求名顶上，
        # 前端与打样单上要能看出"打的是哪条需求"
        "sku_code": (source.get('sku_code') or item.inquiry_no_snapshot) if source else (sku.sku_code if sku else item.inquiry_no_snapshot),
        "sku_name": item.item_name if source else (sku.name if sku else item.item_name),
        "specification": item.specification if source else (sku.specification if sku else None),
        "source_snapshot": source,
        "original_quantity": _f(item.original_quantity),
        "differences": ({'quantity_changed': item.original_quantity != item.quantity if item.original_quantity is not None else None,
                         'specification_changed': item.specification != source.get('specification'),
                         'remark_changed': item.remark != source.get('remark')} if source else None),
        "unit": source.get("unit") if source else (sku.unit if sku else None),
        "inquiry_id": item.inquiry_id,
        "inquiry_no": item.inquiry_no_snapshot,
        "is_custom": item.sku_id is None,
        "quantity": _f(item.quantity),
        # 车间依据：逐行不同，所以跟着明细走（见 model.SampleItem 的说明）
        "craft": item.craft,
        "material": item.material,
        "drawing_version": item.drawing_version,
        "remark": item.remark,
    }


def serialize_shipment(shipment: SampleShipment) -> dict:
    return {
        "id": shipment.id,
        "sample_request_id": shipment.sample_request_id,
        "carrier": shipment.carrier,
        "tracking_no": shipment.tracking_no,
        "shipping_fee": _f(shipment.shipping_fee),
        "shipping_fee_exact": format(shipment.shipping_fee, "f") if shipment.shipping_fee is not None else None,
        "shipped_at": shipment.shipped_at.isoformat() if shipment.shipped_at else None,
        "signed_at": shipment.signed_at.isoformat() if shipment.signed_at else None,
    }


def item_is_custom(item: SampleItem) -> bool:
    """一条明细是不是新品/定制件。

    **没有 SKU 就是新品**（2026-11-26 主人指出）：业务员在产品库搜不到时
    只填一个产品名称，这条明细没有 SKU、也没有 inquiry_id；若按"有询价来源才算定制"
    判断，它会被当成现有产品，绕过天初 OA 打样审批直接走寄样。新品必须先建档或走定制审批。
    """
    return item.inquiry_id is not None or item.sku_id is None


async def require_shipment_details(session, sample, lines):
    """附件打样没有 CRM 商品行，寄送清单只随寄样审批保存。"""
    if not lines:
        return await require_shipping_items(session, sample.id)
    from pydantic import TypeAdapter, ValidationError
    from app.modules.sample.schema import ShippingLine
    from app.modules.oa.business_gates import require_sample_approved

    meta = (sample.source_context or {}).get("dingtalk_oa") or {}
    if (not meta.get("submitted") or sample.status != "approved" or not sample.made_at
            or await items_of(session, sample.id)):
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "单独填写寄送明细仅适用于已完成且无商品行的 OA 打样单", 422)
    try:
        TypeAdapter(list[ShippingLine]).validate_python(lines)
    except ValidationError as exc:
        raise AppError(ErrorCode.PARAM_ERROR, "请核对寄送商品名称和数量", 422) from exc
    await require_sample_approved(session, sample)


async def ensure_no_pending_shipment(session: AsyncSession, sample_id: int) -> None:
    """调用方已锁定样品，按提交、审批时的相同顺序锁定寄样审批。"""
    from app.modules.approval import sample_ship

    approval = await sample_ship.latest(session, sample_id, for_update=True)
    if approval is not None and approval.status == "pending":
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "寄样审批尚未结束，请先由申请人或管理员在样品详情撤回寄样申请", 409)


async def require_shipping_items(session: AsyncSession, sample_id: int) -> None:
    """Require a product and a positive quantity before processing shipment."""
    items = await items_of(session, sample_id)
    if not items or any(
        item.quantity is None or item.quantity <= 0
        or (item.sku_id is None and not (item.item_name or "").strip())
        for item in items
    ):
        raise AppError(
            ErrorCode.REQUIRED_FIELD_MISSING,
            "请先补齐样品明细，填写产品名称和有效的打样数量",
            422,
        )


def has_sampling_flow(sample: SampleRequest) -> bool:
    """OA 附件可独立承载打样明细。现货新单也有空白 standalone 草稿，不能据此认定已打样。"""
    source = sample.source_context or {}
    meta = source.get("dingtalk_oa") or {}
    return bool(source.get("type") == "inquiry" or meta.get("submitted")
                or meta.get("requires_self_oa") or meta.get("oa_instance_id"))


async def sample_is_custom(session: AsyncSession, sample: SampleRequest) -> bool:
    if has_sampling_flow(sample):
        return True
    rows = (
        await session.execute(
            select(SampleItem.inquiry_id, SampleItem.sku_id).where(
                SampleItem.sample_request_id == sample.id
            )
        )
    ).all()
    return any(inquiry_id is not None or sku_id is None for inquiry_id, sku_id in rows)


def serialize_request(
    request: SampleRequest,
    *,
    customer_name: str | None = None,
    opportunity_title: str | None = None,
    owner_name: str | None = None,
    items: list[dict] | None = None,
    shipments: list[dict] | None = None,
    superseded_by: int | None = None,
    revision_locked: bool = False,
    is_custom: bool = False,
    ship_approval: dict | None = None,
) -> dict:
    is_custom = is_custom or has_sampling_flow(request)
    basis = basis_state(request)
    approval = ship_approval or {}
    # 现有产品没有"打样草稿"这一说：它们还没走寄样审批时，状态就叫「待寄样审批」，
    # 免得业务员以为要先去填天初 OA 打样资料。
    meta = (request.source_context or {}).get("dingtalk_oa") or {}
    if request.status == "pending":
        if not is_custom:
            # 现有产品：交了寄样申请才是「待寄样审批」，没交是「待提交寄样申请」
            status_label = (
                "待寄样审批" if approval.get("status") == "pending" else "待提交寄样申请"
            )
        elif meta and not meta.get("submitted"):
            status_label = "待提交审批"
        elif meta.get("submitted"):
            status_label = "待 OA 审批"
        else:
            status_label = SAMPLE_STATUS_LABEL.get(request.status, request.status)
    elif request.status == "approved" and (request.source_context or {}).get("type") == "direct_shipment" and approval.get("status") == "approved":
        status_label = "待寄出"
    elif request.status == "approved" and is_custom:
        status_label = "打样完成" if request.made_at else "待制作"
    else:
        status_label = SAMPLE_STATUS_LABEL.get(request.status, request.status)
    return {
        "id": request.id,
        # 原版锁定与可打开的修订版分别判断。
        "version": request.version or 1,
        "parent_id": request.parent_id,
        "superseded_by": superseded_by,
        "revision_locked": revision_locked,
        "source_context": request.source_context,
        "opportunity_id": request.opportunity_id,
        "opportunity_title": opportunity_title,
        "customer_id": request.customer_id,
        "customer_name": customer_name,
        "contact_id": request.contact_id,
        "owner_id": request.owner_id,
        "owner_name": owner_name,
        "status": request.status,
        # 审批轮次（§3.2）：驳回后重提 / 已批准后改车间依据会自增。
        # 界面据此显示"第 N 轮"，也让"被驳回过几次"数得出来。
        "review_round": request.review_round or 1,
        "status_label": status_label,
        "remark": request.remark,
        "reject_reason": request.reject_reason,
        "requested_at": request.requested_at.isoformat() if request.requested_at else None,
        "approved_at": request.approved_at.isoformat() if request.approved_at else None,
        "shipped_at": request.shipped_at.isoformat() if request.shipped_at else None,
        "signed_at": request.signed_at.isoformat() if request.signed_at else None,
        # 终止（K3）：只存"什么时候、为什么、谁"，制作/寄送/签收的事实原样保留。
        # 存在 source_context.termination 里而不是新增列：终止原因是一条备忘，
        # 不参与查询与统计，没必要为它改表结构。
        "terminated_at": ((request.source_context or {}).get("termination") or {}).get("at"),
        "terminate_reason": ((request.source_context or {}).get("termination") or {}).get("reason"),
        # 定制件 / 现有产品：前者寄样凭原询价审批，后者凭 CRM 内的寄样审批
        "is_custom": is_custom,
        "ship_approval": approval or None,
        "ship_approval_status": approval.get("status"),
        "ship_approval_status_label": (
            SHIP_APPROVAL_LABEL.get(approval.get("status")) if approval else None
        ),
        "feedback": request.feedback,
        # ---- 生产打样资料（文档 §3.5）----
        # 材质 / 工艺 / 图纸版本不在这里：它们逐行不同，挂在明细上（见 items）。
        "purpose": request.purpose,
        # ---- 钉钉《打样申请单》上的格（2026-10-15）----
        # 不输出的话前端没法回显、也没法检查"导出前填全了没"。
        "sample_type": request.sample_type,
        "product_category": request.product_category,
        "maker_unit": request.maker_unit,
        "estimated_hours": _f(request.estimated_hours),
        # 积分是**派生值**：前端要显示，但**不收它作为入参**（不让手填）。
        # 这里按口径现算，避免"库里存的"和"该显示的"两套。
        "craft_points": _f(
            request.estimated_hours * POINTS_PER_HOUR
            if request.estimated_hours is not None
            else request.craft_points
        ),
        "sample_purpose": request.sample_purpose,
        "urgency": request.urgency,
        "sample_situation": request.sample_situation,
        "material_spec": request.material_spec,
        "product_size": request.product_size,
        "printing": request.printing,
        "accessories": request.accessories,
        "packaging": request.packaging,
        "craft_requirement": request.craft_requirement,
        "product_name": request.product_name,
        # 「交样时间」与「要求完成日」是两个不同的日期（主人 2026-10-16）；
        # 「打样人」= 谁动手打的样（没填则申请表回落到申请人）。
        "deliver_date": request.deliver_date.isoformat() if request.deliver_date else None,
        "sample_maker": request.sample_maker,
        "target_completion_date": (
            request.target_completion_date.isoformat() if request.target_completion_date else None
        ),
        "acceptance_criteria": request.acceptance_criteria,
        "sample_fee": _f(request.sample_fee),
        "sample_fee_exact": format(request.sample_fee, "f") if request.sample_fee is not None else None,
        "production_owner_id": request.production_owner_id,
        # 制作依据（2026-10-06）：登记制作完成时指定的那几份文件（含 sha256）。
        #
        # **这三个值不能混为一谈**（R06，2026-10-06 修）：
        #   None  = 功能上线前就制完的老单 —— 「历史未知」；
        #   []    = 登记时**明确没选**依据 —— 是一次真实的判断；
        #   [...] = 指定的那几份。
        # 此前一律 `or []` 下发，把"历史未知"抹成了"明确没选"，
        # 前端只能写"登记时未指定"——等于替老数据作了判断。
        "basis_files": request.basis_files,
        # 给一个现成的判据，免得各处自己拿 `made_at` / 空列表去猜（见 `basis_state`）
        "basis_state": basis,
        "basis_state_label": BASIS_STATE_LABEL[basis],
        "made_at": request.made_at.isoformat() if request.made_at else None,
        # 制作事件（结构化）：幂等的依据在这里；remark 只是给人看的展示文本
        "made_events": request.made_events or [],
        # ---- 客户确认（与签收分开：收到 ≠ 接受）----
        "confirm_status": request.confirm_status,
        "confirm_status_label": CONFIRM_STATUS_LABEL.get(
            request.confirm_status, request.confirm_status
        ),
        "customer_confirmed_at": (
            request.customer_confirmed_at.isoformat() if request.customer_confirmed_at else None
        ),
        "confirm_remark": request.confirm_remark,
        "created_by": request.created_by,
        "created_at": request.created_at.isoformat() if request.created_at else None,
        # 软删（2026-10-15）：只下发布尔 + 时间给前端决定"显示删除还是恢复"，
        # 不让前端自己解析或猜状态。
        "is_deleted": request.deleted_at is not None,
        "deleted_at": request.deleted_at.isoformat() if request.deleted_at else None,
        "archived_at": request.archived_at.isoformat() if request.archived_at else None,
        "items": items or [],
        "shipments": shipments or [],
    }


# ------------------------------------------------------------------ 查询

def base_query() -> Select:
    return select(SampleRequest)


async def apply_data_scope(
    stmt: Select, user: CurrentUser, session: AsyncSession
) -> Select:
    """按负责人数据范围过滤，与其他业务模块一致（department_and_sub 会递归到下级）。"""
    owner_ids = await scoped_owner_ids(session, user)
    scope = SampleRequest.owner_id.in_(owner_ids) if owner_ids is not None else None
    return stmt.where(draft_scope(SampleRequest, user.id, scope))


def build_list_stmt(
    *,
    keyword: str | None = None,
    status: str | None = None,
    customer_id: int | None = None,
    opportunity_id: int | None = None,
    owner_id: int | None = None,
    include_deleted: bool = False,
    archived: bool | None = None,
    ship_approval_status: str | None = None,
) -> Select:
    stmt = base_query()
    # 软删（2026-10-15）：默认只看**没删的**；`include_deleted=True` 时**只看删了的**。
    # 刻意不做成"连删的一起列"—— 那样「已删除」筛出来的列表还是混着没删的，
    # 跟不筛没区别，这个筛选项就白设了（客户回收站也是"只看被删的"这个口径）。
    stmt = stmt.where(
        SampleRequest.deleted_at.is_not(None)
        if include_deleted
        else SampleRequest.deleted_at.is_(None)
    )
    if not include_deleted and archived is not None:
        archive_time = SampleRequest.archived_at
        stmt = stmt.where(archive_time.is_not(None) if archived else archive_time.is_(None))
    if status:
        stmt = stmt.where(SampleRequest.status == status)
    if customer_id:
        stmt = stmt.where(SampleRequest.customer_id == customer_id)
    if opportunity_id:
        stmt = stmt.where(SampleRequest.opportunity_id == opportunity_id)
    if owner_id:
        stmt = stmt.where(SampleRequest.owner_id == owner_id)
    if ship_approval_status:
        # 主管找"待我批"的寄样申请：按审批中心的实例状态筛
        from app.modules.approval.model import ApprovalInstance

        stmt = stmt.where(
            SampleRequest.id.in_(
                select(ApprovalInstance.business_id).where(
                    ApprovalInstance.business_type == "sample_shipment",
                    ApprovalInstance.status == ship_approval_status,
                )
            )
        )
    if keyword:
        # 样品单没有单号字段（ER §13 未定义），所以关键词只搜客户名与商机标题
        _kw = keyword.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        like = f"%{_kw}%"
        stmt = stmt.where(
            SampleRequest.customer_id.in_(
                select(Customer.id).where(Customer.name.ilike(like, escape="\\"))
            )
            | SampleRequest.opportunity_id.in_(
                select(Opportunity.id).where(Opportunity.title.ilike(like, escape="\\"))
            )
        )
    return stmt


async def get_or_404(
    session: AsyncSession, sample_id: int, *, include_deleted: bool = False
) -> SampleRequest:
    """取样品申请（默认不含已软删的）。

    `include_deleted=True` **只给「恢复」用**：恢复得先把那条已删的记录取出来；
    其余所有入口一律看不见已删的单子 —— 否则「删了」等于没删。
    """
    request = await session.get(SampleRequest, sample_id)
    if request is None or (request.deleted_at is not None and not include_deleted):
        raise AppError(ErrorCode.NOT_FOUND, "样品申请不存在", 404)
    return request


async def get_visible_or_404(
    session: AsyncSession,
    user: CurrentUser,
    sample_id: int,
    *,
    for_update: bool = False,
    allow_deleted: bool = False,
    allow_external_flow: bool = False,
) -> SampleRequest:
    """取样品申请并校验数据范围（列表按 owner_id 过滤，单条此前没校验）。

    `for_update=True` 是**写入口**的统一门（所有写接口都用它取单）。因此"这一版
    已经被新修订版取代、不能再动"的判断也放在这里——**一处把关胜过每个入口各写一遍**
    （第一批返修 §3.3 要求的正是"统一判断"，各写一遍迟早漏一个）。
    读接口（`for_update=False`）不受影响：历史版本永远查得到、对得上。

    `allow_deleted=True` **只给「恢复」用**（2026-10-15 补软删时加的）：
    已软删的单子对其它所有入口都应当**不存在** —— 写入口更要挡住，否则
    "删掉的单子还能被改、被审批"，软删就是个摆设。
    """
    from app.core.data_scope import ensure_in_scope

    if for_update:
        where = [SampleRequest.id == sample_id]
        if not allow_deleted:
            where.append(SampleRequest.deleted_at.is_(None))
        request = (
            await session.execute(
                select(SampleRequest)
                .where(*where)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if request is None:
            raise AppError(ErrorCode.NOT_FOUND, "样品申请不存在", 404)
    else:
        request = await get_or_404(session, sample_id, include_deleted=allow_deleted)
    if not await ensure_draft_access(session, SampleRequest, request.id, user.id):
        await ensure_in_scope(session, user, owner_id=request.owner_id, label="样品申请")
    if for_update and not allow_external_flow:
        from app.modules.sample.dingtalk import ensure_editable
        ensure_editable(request)
    if for_update:
        # 已被新修订版取代的那一版不能再改（读接口不受限：历史版本永远查得到）。
        # 软删的过滤在上面那段 where 里已经做过，这里不重复。
        child = (
            await session.execute(
                select(SampleRequest.id)
                .where(SampleRequest.parent_id == request.id)
                .limit(1)
            )
        ).scalar_one_or_none()
        if child is not None:
            raise AppError(
                ErrorCode.STATUS_NOT_ALLOWED,
                "这张打样单的原版记录已锁定，仅可查看。请在打样管理查看可办理的版本，或联系负责人。",
                422,
            )
    return request


async def items_of(session: AsyncSession, sample_id: int) -> list[SampleItem]:
    return list(
        (
            await session.execute(
                select(SampleItem)
                .where(SampleItem.sample_request_id == sample_id)
                .order_by(SampleItem.id.asc())
            )
        ).scalars().all()
    )


async def shipments_of(session: AsyncSession, sample_id: int) -> list[SampleShipment]:
    return list(
        (
            await session.execute(
                select(SampleShipment)
                .where(SampleShipment.sample_request_id == sample_id)
                .order_by(SampleShipment.id.asc())
            )
        ).scalars().all()
    )


async def enrichment(
    session: AsyncSession, rows: list[SampleRequest]
) -> tuple[dict[int, str], dict[int, str], dict[int, str]]:
    """批量取客户名 / 商机标题 / 负责人名，避免 N+1。"""
    from app.modules.user.model import User

    customer_ids = {r.customer_id for r in rows if r.customer_id}
    opportunity_ids = {r.opportunity_id for r in rows if r.opportunity_id}
    owner_ids = {r.owner_id for r in rows if r.owner_id}

    customers: dict[int, str] = {}
    if customer_ids:
        customers = {
            cid: name
            for cid, name in (
                await session.execute(
                    select(Customer.id, Customer.name).where(Customer.id.in_(customer_ids))
                )
            ).all()
        }
    opportunities: dict[int, str] = {}
    if opportunity_ids:
        opportunities = {
            oid: title
            for oid, title in (
                await session.execute(
                    select(Opportunity.id, Opportunity.title).where(
                        Opportunity.id.in_(opportunity_ids)
                    )
                )
            ).all()
        }
    owners: dict[int, str] = {}
    if owner_ids:
        owners = {
            uid: name
            for uid, name in (
                await session.execute(
                    select(User.id, User.name).where(User.id.in_(owner_ids))
                )
            ).all()
        }
    return customers, opportunities, owners


async def items_map(session: AsyncSession, sample_ids: list[int]) -> dict[int, list[SampleItem]]:
    """一次取回多个申请的明细（避免列表页 N+1）。"""
    if not sample_ids:
        return {}
    rows = (
        await session.execute(
            select(SampleItem)
            .where(SampleItem.sample_request_id.in_(sample_ids))
            .order_by(SampleItem.id.asc())
        )
    ).scalars().all()
    result: dict[int, list[SampleItem]] = {}
    for item in rows:
        result.setdefault(item.sample_request_id, []).append(item)
    return result


async def shipments_map(
    session: AsyncSession, sample_ids: list[int]
) -> dict[int, list[SampleShipment]]:
    if not sample_ids:
        return {}
    rows = (
        await session.execute(
            select(SampleShipment)
            .where(SampleShipment.sample_request_id.in_(sample_ids))
            .order_by(SampleShipment.id.asc())
        )
    ).scalars().all()
    result: dict[int, list[SampleShipment]] = {}
    for shipment in rows:
        result.setdefault(shipment.sample_request_id, []).append(shipment)
    return result


async def skus_map(session: AsyncSession, items: list[SampleItem]) -> dict[int, Sku]:
    sku_ids = {item.sku_id for item in items if item.sku_id}  # 定制项无 SKU
    if not sku_ids:
        return {}
    return {
        sku.id: sku
        for sku in (
            await session.execute(select(Sku).where(Sku.id.in_(sku_ids)))
        ).scalars().all()
    }


async def list_payload(
    session: AsyncSession, rows: list[SampleRequest], user: CurrentUser
) -> list[dict]:
    """列表用的批量序列化：把明细、寄样、客户/商机/负责人名一次补齐。

    之前列表直接调 serialize_request 却没传 items/shipments，导致接口返回的
    这两个字段恒为空数组，界面显示「无明细 / 快递 -」。这里统一走批量装配。
    """
    ids = [row.id for row in rows]
    items_by_request = await items_map(session, ids)
    shipments_by_request = await shipments_map(session, ids)
    all_items = [item for items in items_by_request.values() for item in items]
    skus = await skus_map(session, all_items)
    customers, opportunities, owners = await enrichment(session, rows)
    locked_ids: set[int] = set()
    child_of: dict[int, int] = {}
    if ids:
        visible_children = await apply_data_scope(
            select(SampleRequest.id).where(
                SampleRequest.parent_id.in_(ids), SampleRequest.deleted_at.is_(None),
            ),
            user, session,
        )
        # 删除或无权查看的修订版仍会锁住原版，但它的 ID 不进入响应。
        visible_child_id = case((SampleRequest.id.in_(visible_children), SampleRequest.id))
        revisions = await session.execute(
            select(SampleRequest.parent_id, visible_child_id)
            .where(SampleRequest.parent_id.in_(ids))
            .order_by(SampleRequest.version.desc(), SampleRequest.id.desc())
        )
        for parent_id, child_id in revisions.all():
            locked_ids.add(parent_id)
            if child_id is not None:
                child_of.setdefault(parent_id, child_id)

    from app.modules.approval import sample_ship as ship_approval_service

    approvals = await ship_approval_service.latest_map(session, ids)
    payload = []
    for row in rows:
        row_items = items_by_request.get(row.id, [])
        is_custom = has_sampling_flow(row) or any(
            item_is_custom(item) for item in row_items
        )
        data = serialize_request(
            row,
                customer_name=customers.get(row.customer_id) if row.customer_id else None,
                opportunity_title=(
                    opportunities.get(row.opportunity_id) if row.opportunity_id else None
                ),
                owner_name=owners.get(row.owner_id) if row.owner_id else None,
            items=[
                serialize_item(item, skus.get(item.sku_id))
                for item in items_by_request.get(row.id, [])
            ],
            shipments=[
                serialize_shipment(shipment)
                for shipment in shipments_by_request.get(row.id, [])
            ],
            superseded_by=child_of.get(row.id),
            revision_locked=row.id in locked_ids,
            is_custom=is_custom,
            ship_approval=ship_approval_service.serialize(approvals.get(row.id)),
        )
        # 「这张单子的附件还能不能上传」（2026-10-08）：
        # 制作/寄出之后新附件只能标「后续补充资料」，界面据此决定上传时带什么类别。
        # 判据是**纯函数**（`file/access.sample_write_lock_label_for`），单据本来就在
        # 内存里，所以这里不额外查库；上传闸门用的是同一个函数，前端不必自己复刻一套
        # （复刻出来的那份迟早和后端分叉）。
        lock = sample_write_lock_label_for(row)
        data["attachment_locked"] = lock is not None
        data["attachment_lock"] = lock
        # 「这张单现在能不能删」（2026-10-15 加软删）：判据只在后端写一遍
        # （`model.SAMPLE_DELETABLE_STATUSES`），这里下发一个布尔，前端据此决定
        # 显示「删除」还是「恢复」—— 前端不要自己复刻一份状态清单。
        closable = row.id not in locked_ids and data["ship_approval_status"] != "pending"
        data["can_delete"] = closable and can_delete_sample(row)
        # 能不能终止也由后端下发（判据在 model.SAMPLE_TERMINABLE_STATUSES），
        # 前端不要自己再拼一份"哪些状态能终止"。
        data["can_terminate"] = closable and can_terminate_sample(row)
        payload.append(data)
    return payload


async def detail(session: AsyncSession, request: SampleRequest, user: CurrentUser) -> dict:
    """单条详情：与列表共用同一套装配逻辑，避免两处字段漂移。"""
    payload = await list_payload(session, [request], user)
    return payload[0]


# ------------------------------------------------------------------ 状态流转

def ensure_transition(current: str, target: str) -> None:
    """校验状态流转，非法时给出明确提示而不是静默改状态。"""
    allowed = SAMPLE_TRANSITIONS.get(current, set())
    if target not in allowed:
        current_label = SAMPLE_STATUS_LABEL.get(current, current)
        if not allowed:
            raise AppError(
                ErrorCode.STATUS_NOT_ALLOWED,
                f"样品当前状态是「{current_label}」，不能再变更",
                422,
            )
        allowed_labels = "、".join(
            SAMPLE_STATUS_LABEL.get(s, s) for s in sorted(allowed)
        )
        raise AppError(
            ErrorCode.STATUS_NOT_ALLOWED,
            f"样品当前状态是「{current_label}」，只能变更为：{allowed_labels}",
            422,
        )


async def record_opportunity_touch(
    session: AsyncSession, request: SampleRequest, action: str
) -> None:
    """旧调用兼容：样品进展只记录在客户流程，不再改写历史商机。"""
    return None


def now() -> datetime:
    return datetime.now(UTC)
