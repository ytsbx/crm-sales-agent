"""聚水潭改名待确认。

同步只负责发现“聚水潭这次真的改名了”，不直接覆盖 CRM 名称。
管理员在产品中心 → 名称待确认里二选一：采用聚水潭，或保留 CRM。
"""

from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError, ErrorCode
from app.modules.notification import service as notification_service
from app.modules.product.model import Product, ProductNameChange, Sku

PENDING = "pending"
APPLIED = "applied"
KEPT = "kept"
SUPERSEDED = "superseded"

ENTITY_PRODUCT = "product"
ENTITY_SKU = "sku"

VALID_RESOLUTIONS = {"use_external", "keep_local"}


def _now() -> datetime:
    return datetime.now(UTC)


def _clean(value: str | None) -> str:
    return (value or "").strip()


def serialize_name_change(row: ProductNameChange, *, product_name: str | None = None,
                          entity_code: str | None = None) -> dict:
    return {
        "id": row.id,
        "entity_type": row.entity_type,
        "entity_id": row.entity_id,
        "product_id": row.product_id,
        "product_name": product_name,
        "entity_code": entity_code,
        "local_name": row.local_name,
        "external_name": row.external_name,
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


async def record_name_change(
    session: AsyncSession,
    *,
    entity_type: str,
    entity_id: int,
    product_id: int,
    local_name: str | None,
    external_name: str | None,
) -> tuple[ProductNameChange | None, bool]:
    """登记一条待确认改名；返回 (记录, 是否需要重新通知)。

    只在调用方已经确认“这是聚水潭新报来的名字”时调用，
    不拿首次同步的全量数据制造一堆历史差异。
    """
    if entity_type not in (ENTITY_PRODUCT, ENTITY_SKU):
        raise ValueError("未知的改名对象类型")
    local = _clean(local_name)
    external = _clean(external_name)
    if not external:
        return None, False

    pending = await session.scalar(
        select(ProductNameChange)
        .where(
            ProductNameChange.entity_type == entity_type,
            ProductNameChange.entity_id == entity_id,
            ProductNameChange.status == PENDING,
        )
        .with_for_update()
    )
    if local == external:
        # 本地已经改成了聚水潭的名字，之前那条待确认不用再让人点。
        if pending is not None:
            pending.status = SUPERSEDED
            pending.resolution = "matched"
            pending.resolved_at = _now()
        return None, False

    if pending is not None:
        changed = pending.external_name != external or pending.local_name != local
        if changed:
            pending.external_name = external
            pending.local_name = local
            # 名称又变了，允许再过一次通知；没变则不重复打扰。
            pending.notified_at = None
        return pending, changed

    latest = await session.scalar(
        select(ProductNameChange)
        .where(
            ProductNameChange.entity_type == entity_type,
            ProductNameChange.entity_id == entity_id,
            ProductNameChange.status.in_((KEPT, APPLIED)),
        )
        .order_by(ProductNameChange.id.desc())
        .limit(1)
    )
    # 管理员刚选过“保留本地”，聚水潭名字没再变：不要每次同步都重新问一遍。
    if latest is not None and latest.status == KEPT \
            and latest.external_name == external and latest.local_name == local:
        return None, False

    row = ProductNameChange(
        entity_type=entity_type,
        entity_id=entity_id,
        product_id=product_id,
        local_name=local,
        external_name=external,
        source="JST",
        status=PENDING,
    )
    session.add(row)
    await session.flush()
    return row, True


async def notify_pending_name_changes(session: AsyncSession, product_ids: set[int]) -> int:
    """按产品聚合未通知的待确认改名，推给有产品管理权限的人。

    一个产品一次同步可能改多个 SKU 名；合成一条通知，避免一次改名刷一屏。
    """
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
            kind = "产品" if change.entity_type == ENTITY_PRODUCT else "SKU"
            labels.append(f"{kind}「{change.local_name}」→「{change.external_name}」")
        more = f" 等 {len(changes)} 项" if len(changes) > 4 else ""
        content = (
            f"「{product_name}」有 {len(changes)} 个名称与聚水潭不一致："
            f"{'；'.join(labels)}{more}。请到产品中心 → 名称待确认，选择采用聚水潭或保留 CRM。"
        )
        count = await notification_service.notify_approvers(
            session,
            permission_code="product:manage",
            type_="product_name_change",
            title="聚水潭名称变更待确认",
            content=content,
            business_type="product_name_change",
            business_id=changes[0][0].id,
        )
        sent += count
        # 没有收件人（还没配产品管理权限）时保留未通知状态，下次同步再试。
        if count:
            for change, _ in changes:
                change.notified_at = now
    return sent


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


async def resolve_name_change(
    session: AsyncSession,
    *,
    change_id: int,
    resolution: str,
    note: str | None,
    user_id: int,
) -> tuple[ProductNameChange, dict]:
    if resolution not in VALID_RESOLUTIONS:
        raise AppError(ErrorCode.PARAM_ERROR, "名称变更处理结论无效", 422)
    change = await session.scalar(
        select(ProductNameChange)
        .where(ProductNameChange.id == change_id)
        .with_for_update()
    )
    if change is None:
        raise AppError(ErrorCode.NOT_FOUND, "名称变更记录不存在", 404)
    if change.status != PENDING:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "这条名称变更已经处理过了", 409)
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
        raise AppError(ErrorCode.NOT_FOUND, "名称对应的对象已删除，无法确认", 404)

    # 审计里的“处理前”以对象当前值为准：登记后本地名可能又被人工改过。
    before["local_name"] = getattr(entity, "name", before.get("local_name"))

    if resolution == "use_external":
        entity.name = change.external_name
        change.status = APPLIED
    else:
        change.status = KEPT
    change.resolution = resolution
    change.resolved_at = _now()
    change.resolved_by = user_id
    change.note = _clean(note) or None
    # 留一份处理时的本地值，审计里能回答“当时保留的是哪个名字”。
    change.local_name = getattr(entity, "name", change.local_name) if resolution == "keep_local" else change.local_name
    await session.flush()
    return change, before
