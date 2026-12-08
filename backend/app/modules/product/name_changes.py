"""资料待确认。

聚水潭同步默认直接覆盖 CRM；只有管理员手工维护过的字段不覆盖，登记到这里。
管理员二选一：
- 采用聚水潭：写入来源值，并删除该字段的人工维护标记，后续恢复自动覆盖；
- 保留本地：保留 CRM 值，字段继续标记为人工维护，聚水潭同一个值不再重复打扰。
"""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError, ErrorCode
from app.modules.notification import service as notification_service
from app.modules.product.field_overrides import (
    ENTITY_PRODUCT,
    ENTITY_SKU,
    clear_manual_override,
    coerce_value,
    display_value,
    field_label,
    has_manual_override,
    json_value,
    mark_manual_override,
)
from app.modules.product.model import Product, ProductNameChange, Sku

PENDING = "pending"
APPLIED = "applied"
KEPT = "kept"
SUPERSEDED = "superseded"

# 兼容旧调用方；实际对象类型定义在 field_overrides。
PRODUCT = ENTITY_PRODUCT
SKU = ENTITY_SKU

VALID_RESOLUTIONS = {"use_external", "keep_local"}


def _now() -> datetime:
    return datetime.now(UTC)


def _clean(value: str | None) -> str:
    return (value or "").strip()


def _same(left: Any, right: Any) -> bool:
    return json_value(left) == json_value(right)


def serialize_name_change(
    row: ProductNameChange,
    *,
    product_name: str | None = None,
    entity_code: str | None = None,
) -> dict:
    return {
        "id": row.id,
        "entity_type": row.entity_type,
        "entity_id": row.entity_id,
        "product_id": row.product_id,
        "product_name": product_name,
        "entity_code": entity_code,
        "field_name": row.field_name or "name",
        "field_label": field_label(row.entity_type, row.field_name or "name"),
        "local_name": row.local_name,
        "external_name": row.external_name,
        "local_value": row.local_value if row.local_value is not None else row.local_name,
        "external_value": row.external_value if row.external_value is not None else row.external_name,
        "source": row.source,
        "status": row.status,
        "resolution": row.resolution,
        "notified_at": row.notified_at,
        "resolved_at": row.resolved_at,
        "resolved_by": row.resolved_by,
        "note": row.note,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


async def record_field_change(
    session: AsyncSession,
    *,
    entity_type: str,
    entity_id: int,
    product_id: int,
    field_name: str,
    local_value: Any,
    external_value: Any,
) -> tuple[ProductNameChange | None, bool]:
    """登记一条字段待确认；返回 (记录, 是否需要重新通知)。

    只在调用方已经确认“这个字段被人工维护，且聚水潭给了不同的值”时调用。
    """
    if entity_type not in (ENTITY_PRODUCT, ENTITY_SKU):
        raise ValueError("未知的待确认对象类型")
    field = field_name or "name"
    local_json = json_value(local_value)
    external_json = json_value(external_value)

    if field == "name":
        local_text = _clean(str(local_value) if local_value is not None else "")
        external_text = _clean(str(external_value) if external_value is not None else "")
        if not external_text:
            return None, False
    else:
        local_text = display_value(entity_type, field, local_value)
        external_text = display_value(entity_type, field, external_value)
    local_text = local_text[:200]
    external_text = external_text[:200]

    pending = await session.scalar(
        select(ProductNameChange)
        .where(
            ProductNameChange.entity_type == entity_type,
            ProductNameChange.entity_id == entity_id,
            ProductNameChange.field_name == field,
            ProductNameChange.status == PENDING,
        )
        .with_for_update()
    )
    if _same(local_json, external_json):
        # 本地已经改成聚水潭的值，之前那条待确认不用再让人点。
        if pending is not None:
            pending.status = SUPERSEDED
            pending.resolution = "matched"
            pending.resolved_at = _now()
        return None, False

    if pending is not None:
        changed = (
            pending.external_name != external_text
            or pending.local_name != local_text
            or not _same(pending.external_value, external_json)
            or not _same(pending.local_value, local_json)
        )
        if changed:
            pending.external_name = external_text
            pending.local_name = local_text
            pending.external_value = external_json
            pending.local_value = local_json
            # 聚水潭值又变了，允许再过一次通知；没变则不重复打扰。
            pending.notified_at = None
        return pending, changed

    latest = await session.scalar(
        select(ProductNameChange)
        .where(
            ProductNameChange.entity_type == entity_type,
            ProductNameChange.entity_id == entity_id,
            ProductNameChange.field_name == field,
            ProductNameChange.status.in_((KEPT, APPLIED)),
        )
        .order_by(ProductNameChange.id.desc())
        .limit(1)
    )
    # 管理员刚选过“保留本地”，聚水潭值没再变：不要每次同步都重新问一遍。
    if (
        latest is not None
        and latest.status == KEPT
        and _same(latest.external_value, external_json)
        and _same(latest.local_value, local_json)
    ):
        return None, False

    row = ProductNameChange(
        entity_type=entity_type,
        entity_id=entity_id,
        product_id=product_id,
        field_name=field,
        local_name=local_text,
        external_name=external_text,
        local_value=local_json,
        external_value=external_json,
        source="JST",
        status=PENDING,
    )
    session.add(row)
    await session.flush()
    return row, True


async def record_name_change(
    session: AsyncSession,
    *,
    entity_type: str,
    entity_id: int,
    product_id: int,
    local_name: str | None,
    external_name: str | None,
) -> tuple[ProductNameChange | None, bool]:
    """名称字段的兼容包装。"""
    return await record_field_change(
        session,
        entity_type=entity_type,
        entity_id=entity_id,
        product_id=product_id,
        field_name="name",
        local_value=local_name,
        external_value=external_name,
    )


async def notify_pending_field_changes(session: AsyncSession, product_ids: set[int]) -> int:
    """按产品聚合未通知的待确认字段，推给有产品管理权限的人。"""
    if not product_ids:
        return 0
    rows = (await session.execute(
        select(ProductNameChange, Product.name)
        .join(Product, Product.id == ProductNameChange.product_id)
        .where(
            ProductNameChange.product_id.in_(product_ids),
            ProductNameChange.status == PENDING,
            ProductNameChange.notified_at.is_(None),
        )
        .order_by(ProductNameChange.product_id, ProductNameChange.id)
    )).all()
    grouped: dict[int, list[tuple[ProductNameChange, str]]] = {}
    for change, product_name in rows:
        grouped.setdefault(change.product_id, []).append((change, product_name))

    sent = 0
    now = _now()
    for changes in grouped.values():
        product_name = changes[0][1]
        labels = []
        for change, _ in changes[:4]:
            label = field_label(change.entity_type, change.field_name or "name")
            labels.append(f"{label}「{change.local_name}」→「{change.external_name}」")
        more = f" 等 {len(changes)} 项" if len(changes) > 4 else ""
        content = (
            f"「{product_name}」有 {len(changes)} 个字段与聚水潭不一致："
            f"{'；'.join(labels)}{more}。请到产品中心 → 资料待确认，选择采用聚水潭或保留本地。"
        )
        count = await notification_service.notify_approvers(
            session,
            permission_code="product:manage",
            type_="product_field_change",
            title="聚水潭资料待确认",
            content=content,
            business_type="product_field_change",
            business_id=changes[0][0].id,
        )
        sent += count
        # 没有收件人（还没配产品管理权限）时保留未通知状态，下次同步再试。
        if count:
            for change, _ in changes:
                change.notified_at = now
    return sent


# 兼容旧调用名。
notify_pending_name_changes = notify_pending_field_changes


async def list_name_changes(
    session: AsyncSession,
    *,
    status: str = PENDING,
    page: int = 1,
    page_size: int = 20,
) -> dict:
    where = [] if status == "all" else [ProductNameChange.status == status]
    total = await session.scalar(
        select(func.count(ProductNameChange.id)).where(*where)
    ) or 0
    rows = (await session.execute(
        select(ProductNameChange)
        .where(*where)
        .order_by(ProductNameChange.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )).scalars().all()
    product_ids = {row.product_id for row in rows}
    sku_ids = {row.entity_id for row in rows if row.entity_type == ENTITY_SKU}
    products = {
        row.id: row.name
        for row in (await session.execute(
            select(Product).where(Product.id.in_(product_ids))
        )).scalars().all()
    } if product_ids else {}
    skus = {
        row.id: row.sku_code
        for row in (await session.execute(
            select(Sku).where(Sku.id.in_(sku_ids))
        )).scalars().all()
    } if sku_ids else {}
    items = [
        serialize_name_change(
            row,
            product_name=products.get(row.product_id),
            entity_code=skus.get(row.entity_id) if row.entity_type == ENTITY_SKU else None,
        )
        for row in rows
    ]
    return {"items": items, "total": total, "page": page, "page_size": page_size}


async def count_pending_name_changes(session: AsyncSession) -> int:
    return await session.scalar(
        select(func.count(ProductNameChange.id)).where(ProductNameChange.status == PENDING)
    ) or 0


def _apply_value(entity: Product | Sku, field_name: str, value: Any) -> None:
    if field_name == "jst_enabled":
        enabled = coerce_value(field_name, value)
        entity.jst_enabled = enabled
        entity.status = "active" if enabled == 1 else "disabled"
        return
    setattr(entity, field_name, coerce_value(field_name, value))


async def resolve_name_change(
    session: AsyncSession,
    *,
    change_id: int,
    resolution: str,
    note: str | None,
    user_id: int,
) -> tuple[ProductNameChange, dict]:
    if resolution not in VALID_RESOLUTIONS:
        raise AppError(ErrorCode.PARAM_ERROR, "资料处理结论无效", 422)
    change = await session.scalar(
        select(ProductNameChange)
        .where(ProductNameChange.id == change_id)
        .with_for_update()
    )
    if change is None:
        raise AppError(ErrorCode.NOT_FOUND, "待确认记录不存在", 404)
    if change.status != PENDING:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "这条资料待确认已经处理过了", 409)
    before = serialize_name_change(change)

    if change.entity_type == ENTITY_PRODUCT:
        entity = await session.scalar(
            select(Product).where(Product.id == change.entity_id).with_for_update()
        )
    elif change.entity_type == ENTITY_SKU:
        entity = await session.scalar(
            select(Sku).where(Sku.id == change.entity_id).with_for_update()
        )
    else:
        entity = None
    if entity is None or getattr(entity, "deleted_at", None) is not None:
        raise AppError(ErrorCode.NOT_FOUND, "资料对应的对象已删除，无法确认", 404)

    field_name = change.field_name or "name"
    current_value = getattr(entity, field_name, None)
    # 审计里的“处理前”以对象当前值为准：登记后本地值可能又被人工改过。
    before["local_name"] = display_value(change.entity_type, field_name, current_value)
    before["local_value"] = json_value(current_value)

    if resolution == "use_external":
        _apply_value(entity, field_name, change.external_value)
        clear_manual_override(entity, field_name)
        change.status = APPLIED
    else:
        # 保留本地时确保标记存在；否则下一次同步又会问一遍。
        if not has_manual_override(entity, field_name):
            mark_manual_override(entity, field_name, user_id=user_id)
        change.status = KEPT
    change.resolution = resolution
    change.resolved_at = _now()
    change.resolved_by = user_id
    change.note = _clean(note) or None
    if resolution == "keep_local":
        # 留一份处理时的本地值，审计里能回答“当时保留的是哪个值”。
        change.local_name = display_value(change.entity_type, field_name, getattr(entity, field_name, None))
        change.local_value = json_value(getattr(entity, field_name, None))
    await session.flush()
    return change, before
