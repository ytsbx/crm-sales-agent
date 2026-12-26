"""产品中心接口（对齐 03-API §14 / §15）。

文件末尾另有一组第八批 §8.14 的接口（前缀 `/sku-master`）：
在产 SKU 的字段来源、待核实状态、差异队列与人工确认。

为什么另起一个前缀而不是挂在 `/skus/{sku_id}` 下面：路由是**按注册顺序**匹配的，
`/skus/master/...` 这样的路径会被先注册的 `/skus/{sku_id}` 吃掉（sku_id="master"
直接 422）。换个前缀比调整注册顺序更不容易被后来的人改坏。
"""

import re
from typing import Literal
from fastapi import Response, UploadFile
from starlette.concurrency import run_in_threadpool
from . import packing_batch, sku_sheet, packing_links as packing
from .overview_issues import issue_page, sku_photo_files
from .history import card_history
from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import idempotency
from app.core.audit import write_audit
from app.core.database import get_db
from app.core.deps import CurrentUser, client_ip, require_permission
from app.core.errors import AppError, ErrorCode
from app.core.patch_schema import FIELD_LABELS
from app.core.response import ok, page_data, paginate
from app.modules.integration.model import IntegrationDiff
from app.modules.product import master as master_svc
from app.modules.product import service as svc
from app.modules.product.source_fields import require_source_readonly
from app.modules.product.field_overrides import mark_manual_override
from app.modules.product.model import Product, Sku
from app.modules.product.stocks import filter_warehouse_stock, warehouse_payloads
from app.modules.product.schema import (
    CategoryBatch,
    PackingBatch,
    SkuDeletion, SkuCodeChange,
    ProductCreate,
    ProductUpdate,
    SkuAuthorityRequest,
    SkuCreate,
    SkuIngestRequest,
    SkuLocalConfirmRequest,
    SkuMasterDiffConfirmRequest,
    SkuRenameRequest,
    SkuStandaloneCreate,
    SkuStopRequest,
    SkuUpdate,
)
from app.modules.recycle import service as recycle_svc
from app.modules.settings.service import ensure_dictionary_value

from .assets import router as asset_router

router = APIRouter(tags=["Product"])
router.include_router(asset_router)


@router.get('/product-sync/jst')
async def jst_sync_status(
    _: CurrentUser = Depends(require_permission('product:view')),
    session: AsyncSession = Depends(get_db),
):
    from app.core.config import settings
    from app.modules.integration.model import ExternalSyncWatermark
    cursor = await session.scalar(select(ExternalSyncWatermark).where(
        ExternalSyncWatermark.system_type == 'JST', ExternalSyncWatermark.shop_id == '*',
        ExternalSyncWatermark.object_type == 'product_sku_all_states'))
    count = await session.scalar(select(func.count(Sku.id)).where(Sku.jst_id.is_not(None), Sku.deleted_at.is_(None)))
    return ok({'enabled':settings.jst_product_sync_enabled, 'status':cursor.status if cursor else 'not_started',
               'last_finished_at':cursor.last_finished_at if cursor else None,
               'checked_until':cursor.watermark if cursor else None,
               'last_error':cursor.last_error if cursor else None, 'products_imported':count or 0})


@router.post('/product-sync/jst/run')
async def request_jst_sync(
    background: BackgroundTasks,
    user: CurrentUser = Depends(require_permission('product:manage')),
    session: AsyncSession = Depends(get_db),
):
    from app.core.scheduler import run_jst_product_sync_job
    await write_audit(session, operator_id=user.id, action='sku_master_ingest', business_type='product',
                      after={'request':'聚水潭产品同步已安排'})
    await session.commit()  # release the auth/request connection before the background job
    background.add_task(run_jst_product_sync_job)
    return ok({}, '已安排产品同步，请查看同步状态')


async def _sku_counts(session: AsyncSession, product_ids: list[int]) -> dict[int, int]:
    if not product_ids:
        return {}
    stmt = (
        select(Sku.product_id, func.count(Sku.id))
        .where(Sku.product_id.in_(product_ids), Sku.in_catalog())
        .group_by(Sku.product_id)
    )
    return {int(pid): int(count) for pid, count in (await session.execute(stmt)).all()}


# ---------------------------------------------------------------- 产品

@router.get("/products")
async def list_products(
    keyword: str | None = None,
    status: str | None = None,
    exclude_bundles: bool = Query(False),
    available_only: bool = False,
    product_category: str | None = Query(None, max_length=2048),
    style_category: str | None = Query(None, max_length=2048),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    _: CurrentUser = Depends(require_permission("product:view")),
    session: AsyncSession = Depends(get_db),
):
    stmt = svc.build_product_stmt(
        keyword=keyword, status=status, exclude_bundles=exclude_bundles, available_only=available_only,
        product_category=product_category, style_category=style_category,
    )
    rows, total = await paginate(session, stmt, page, page_size)
    details = await svc.product_display_details(session, rows, available_only=available_only)
    items = [{**svc.serialize_product(p), **details[p.id]} for p in rows]
    return ok(page_data(items, total, page, page_size))


@router.get("/product-bundles")
async def list_product_bundles(
    keyword: str | None = None,
    status: str | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    _: CurrentUser = Depends(require_permission("product:view")),
    session: AsyncSession = Depends(get_db),
):
    """产品中心「组合套装」页签：按套装 SKU 的全局列表。"""
    from app.modules.product.bundles import list_bundles
    return ok(await list_bundles(session, keyword=keyword, status=status, page=page, page_size=page_size))


@router.get("/product-bundles/{bundle_id}")
async def get_product_bundle(
    bundle_id: int,
    _: CurrentUser = Depends(require_permission("product:view")),
    session: AsyncSession = Depends(get_db),
):
    """读取套装与所属产品，供历史链接定位。"""
    from app.modules.product.bundles import get_bundle
    bundle = await get_bundle(session, bundle_id)
    if bundle is None:
        raise AppError(ErrorCode.NOT_FOUND, "组合套装不存在", 404)
    return ok(bundle)


@router.post("/products")
async def create_product(
    payload: ProductCreate,
    request: Request,
    user: CurrentUser = Depends(require_permission("product:manage")),
    session: AsyncSession = Depends(get_db),
):
    await ensure_dictionary_value(session, type="product_category",
                                  code=payload.product_category_code, field_label="产品大类")
    await ensure_dictionary_value(session, type="product_style_category",
                                  code=payload.style_category_code, field_label="款式分类")
    request_key = idempotency.request_key_from(request, payload.request_key)
    reservation = None
    if request_key:
        reservation = await idempotency.reserve(
            session, user_id=user.id, action="product:create", request_key=request_key,
            payload=payload.model_dump(exclude={"request_key"}), result_type="product",
        )
        if reservation.should_replay:
            await svc.get_product_or_404(session, reservation.replay_id)
            return reservation.replay_payload
    product = Product(**payload.model_dump(exclude={"request_key"}), created_by=user.id)
    session.add(product)
    await session.flush()
    await write_audit(
        session,
        operator_id=user.id,
        action="create",
        business_type="product",
        business_id=product.id,
        after=svc.serialize_product(product),
        ip=client_ip(request),
    )
    result = ok(svc.serialize_product(product), "产品已创建")
    if reservation is not None:
        await idempotency.complete(session, reservation, result_payload=result, result_id=product.id)
    await session.commit()
    return result


@router.get("/products/{product_id}")
async def get_product(
    product_id: int,
    _: CurrentUser = Depends(require_permission("product:view")),
    session: AsyncSession = Depends(get_db),
):
    product = await svc.get_product_or_404(session, product_id)
    details = await svc.product_display_details(session, [product])
    return ok({**svc.serialize_product(product), **details[product.id]})


@router.get("/products/{product_id}/history")
async def product_history(
    product_id: int, sku_id: int | None = None, page: int = Query(1, ge=1),
    _: CurrentUser = Depends(require_permission("product:view")),
    session: AsyncSession = Depends(get_db),
):
    await svc.get_product_or_404(session, product_id)
    if sku_id is not None:
        sku = await svc.get_sku_or_404(session, sku_id)
        if sku.product_id != product_id:
            raise AppError(ErrorCode.NOT_FOUND, "该产品下没有此规格", 404)
    return ok(await card_history(session, product_id, sku_id, page, 10))


def _check_edit_baseline(record, changes: dict, expected: dict[str, str | None] | None) -> None:
    if expected is None:
        return
    if set(expected) != set(changes):
        raise AppError(ErrorCode.PARAM_ERROR, "请重新打开编辑窗口后保存", 422)

    conflicts = []
    for field, original in expected.items():
        current = getattr(record, field)
        if current == changes[field]:
            continue
        if isinstance(current, (Decimal, int)) and original is not None:
            try:
                matches = current == Decimal(original)
            except InvalidOperation:
                matches = False
        else:
            matches = (str(current) if current is not None else None) == original
        if not matches:
            model = "SkuUpdate" if isinstance(record, Sku) else "ProductUpdate"
            label = FIELD_LABELS.get(f"{model}.{field}") or FIELD_LABELS.get(field, "资料")
            conflicts.append(label)
    if conflicts:
        raise AppError(ErrorCode.VERSION_CONFLICT, f"同事已修改「{'、'.join(conflicts)}」，请核对最新值后保存。", 409)


@router.post("/products/classification/batch")
async def classify_products(
    payload: CategoryBatch,
    request: Request,
    user: CurrentUser = Depends(require_permission("product:view")),
    session: AsyncSession = Depends(get_db),
):
    targets = {item.id: item for item in payload.products}
    changes = payload.model_dump(exclude_unset=True, exclude={"products"})
    if not changes or len(targets) != len(payload.products):
        raise AppError(ErrorCode.PARAM_ERROR, "请选择分类并检查产品是否重复", 422)
    for key, kind, label in (("product_category_code", "product_category", "产品大类"),
                             ("style_category_code", "product_style_category", "款式分类")):
        if key in changes:
            await ensure_dictionary_value(session, type=kind, code=changes[key], field_label=label)
    products = (await session.scalars(select(Product).where(
        Product.id.in_(list(targets)), Product.deleted_at.is_(None)
    ).order_by(Product.id).with_for_update().execution_options(populate_existing=True))).all()
    if len(products) != len(targets):
        raise AppError(ErrorCode.VERSION_CONFLICT, "产品已删除，请刷新后重新选择", 409)
    for product in products:
        _check_edit_baseline(product, changes, {k: getattr(targets[product.id], k) for k in changes})
    updated = 0
    for product in products:
        modified = [k for k, v in changes.items() if getattr(product, k) != v]
        if not modified:
            continue
        before = svc.serialize_product(product)
        for key in modified:
            setattr(product, key, changes[key])
            mark_manual_override(product, key, user_id=user.id)
        await write_audit(session, operator_id=user.id, action="update", business_type="product",
                          business_id=product.id, before=before, after=svc.serialize_product(product),
                          ip=client_ip(request))
        updated += 1
    await session.commit()
    return ok({"updated": updated})


@router.patch("/products/{product_id}")
async def update_product(
    product_id: int,
    payload: ProductUpdate,
    request: Request,
    user: CurrentUser = Depends(require_permission("product:manage")),
    session: AsyncSession = Depends(get_db),
):
    # 产品更新与软删/恢复共用产品行锁，避免更新在级联删除之后又把已删产品写活。
    product = await svc.lock_product(session, product_id)
    if product is None or product.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "产品不存在", 404)
    before = svc.serialize_product(product)
    changes = payload.model_dump(exclude_unset=True, exclude={"expected_fields"})
    changed_fields = [field for field, value in changes.items() if getattr(product, field) != value]
    if product.jst_style_code:
        require_source_readonly(changed_fields)
    if "product_category_code" in changes:
        await ensure_dictionary_value(session, type="product_category",
                                      code=changes["product_category_code"], field_label="产品大类")
    if "style_category_code" in changes:
        await ensure_dictionary_value(session, type="product_style_category",
                                      code=changes["style_category_code"], field_label="款式分类")
    _check_edit_baseline(product, changes, payload.expected_fields)
    for field, value in changes.items():
        setattr(product, field, value)
    for field in changed_fields:
        mark_manual_override(product, field, user_id=user.id)
    await session.flush()
    await write_audit(
        session,
        operator_id=user.id,
        action="update",
        business_type="product",
        business_id=product.id,
        before=before,
        after=svc.serialize_product(product),
        ip=client_ip(request),
    )
    await session.commit()
    return ok(svc.serialize_product(product), "已保存")


@router.delete("/products/{product_id}")
async def delete_product(
    product_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("product:manage")),
    session: AsyncSession = Depends(get_db),
):
    """软删产品（连带软删它名下的 SKU）。

    **先锁产品、再扫 SKU**（锁序见 `svc.lock_product`）。不加锁的话，
    "正在删产品"与"同时恢复它名下的某个 SKU"会各看各的旧世界：
    产品删掉了、SKU 却被恢复成有效，留下挂在已删产品下的孤儿。

    留痕写**两处**：产品自己一条（这次删产品的动作），被连坐删掉的 SKU
    **每个各一条**。少了 SKU 那几条，回收站要回答"这条 SKU 是怎么没的"
    就只能拿产品那条留痕的时间去和 SKU 的删除时间比谁近 —— 一条几个月前
    就删掉的 SKU 会因此被算到今天删产品的人头上（回收站复审 RB07）。
    """
    product = await svc.lock_product(session, product_id)
    if product is None or product.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "产品不存在", 404)
    before = svc.serialize_product(product)
    cascaded = await svc.delete_product(session, product)
    await write_audit(
        session,
        operator_id=user.id,
        action="delete",
        business_type="product",
        business_id=product.id,
        before=before,
        ip=client_ip(request),
    )
    for sku in cascaded:
        await write_audit(
            session,
            operator_id=user.id,
            action="delete",
            business_type="sku",
            business_id=sku.id,
            before={"sku_code": sku.sku_code, "product_id": product.id},
            # `via` 说清"是随产品删的"，`deleted_at` 把当时那个值钉下来 ——
            # 回收站据此**确认**这条留痕就是本次删除留下的（`_audit_is_this_deletion`），
            # 不必再靠"时间谁最近"去猜。单独删 SKU 时写 `via=direct`（见 delete_sku），
            # 两边合起来，SKU 的两种死法都有据可查。
            after={
                "via": "product_delete",
                "product_id": product.id,
                "deleted_at": sku.deleted_at.isoformat(),
            },
            ip=client_ip(request),
        )
    await session.commit()
    return ok(None, "产品已删除")


@router.post("/products/{product_id}/restore")
async def restore_product(
    product_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("product:manage")),
    session: AsyncSession = Depends(get_db),
):
    """从回收站恢复产品，连带把它下面被删的 SKU 一起捡回来。

    取数**带行锁**（`svc.lock_product`）：恢复要改 `deleted_at`、还要扫一遍它名下的
    SKU 逐个恢复，不加锁的话"正在恢复产品"与"同时去删它的 SKU"交叉，可能留下半截状态。
    锁序固定「先产品、后 SKU」，四个入口（删产品 / 恢复产品 / 恢复 SKU / 新建 SKU）共用。

    撞码的 SKU 单独跳过、在结果里报出来（见 `recycle.service.restore_product`）。
    """
    row = await svc.lock_product(session, product_id)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "产品不存在", 404)

    result = await recycle_svc.restore_product(session, row)
    await write_audit(
        session,
        operator_id=user.id,
        action="restore",
        business_type="product",
        business_id=row.id,
        after=result,
        ip=client_ip(request),
    )
    await session.commit()
    skipped = len(result["skipped_skus"])
    if skipped:
        return ok(result, f"产品已恢复；有 {skipped} 个 SKU 因编码被占用未恢复")
    return ok(result, "产品已恢复")


# ---------------------------------------------------------------- SKU

@router.get("/products/{product_id}/skus")
async def list_product_skus(
    product_id: int,
    user: CurrentUser = Depends(require_permission("product:view")),
    session: AsyncSession = Depends(get_db),
):
    product = await svc.get_product_or_404(session, product_id)
    stmt = (
        select(Sku)
        .where(Sku.product_id == product_id, Sku.in_catalog())
        .order_by(Sku.id.asc())
    )
    rows = (await session.execute(stmt)).scalars().all()
    from app.modules.pricing.service import sku_cost_statuses
    cost_statuses = await sku_cost_statuses(session, [sku.id for sku in rows])
    warehouse_map = await warehouse_payloads(session, [sku.id for sku in rows])
    # 单件成本是内部口径：没有价格管理权限的人连值都拿不到，不是前端藏起来。
    # `unit_cost_visible` 让前端能区分「没填」和「你没权限看」。
    can_see_cost = "price:manage" in user.permissions
    items = []
    packaging = await packing.overlays(session, rows)
    for sku in rows:
        item = {**svc.serialize_sku(sku, product_name=product.name), **packaging[sku.id],
                "cost_status": cost_statuses[sku.id],
                "warehouses": warehouse_map.get(sku.id, {})}
        item["unit_cost_visible"] = can_see_cost
        if not can_see_cost:
            item["unit_cost"] = None
        items.append(item)
    return ok(items)


@router.post("/products/{product_id}/skus")
async def create_sku(
    product_id: int,
    payload: SkuCreate,
    request: Request,
    user: CurrentUser = Depends(require_permission("product:manage")),
    session: AsyncSession = Depends(get_db),
):
    """新增 SKU。

    **带产品行锁**：产品有效才允许挂 SKU，而"读一眼产品还在不在"和"真的插进去"
    之间隔着一段时间 —— 期间产品可能正好被删掉（连它名下 SKU 一起软删），
    插入就会落成挂在已删产品下的孤儿。锁住产品行，这两步就与产品删除串起来了。
    """
    request_key = idempotency.request_key_from(request, payload.request_key)
    reservation = None
    if request_key:
        reservation = await idempotency.reserve(
            session, user_id=user.id, action="sku:create", request_key=request_key,
            payload={**payload.model_dump(exclude={"request_key"}), "product_id": product_id}, result_type="sku",
        )
        if reservation.should_replay:
            replayed_sku = await svc.get_sku_or_404(session, reservation.replay_id)
            await svc.get_product_or_404(session, replayed_sku.product_id)
            return reservation.replay_payload
    product = await svc.lock_product(session, product_id)
    if product is None or product.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "产品不存在", 404)
    data = payload.model_dump(exclude={"request_key"})
    data["sku_code"] = await svc.resolve_new_sku_code(session, payload.sku_code)
    sku = Sku(**data, product_id=product.id)
    session.add(sku)
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise AppError(ErrorCode.DUPLICATE, f"SKU 编码 {data['sku_code']} 已存在", 409) from exc
    await write_audit(
        session,
        operator_id=user.id,
        action="create",
        business_type="sku",
        business_id=sku.id,
        after=svc.serialize_sku(sku, product_name=product.name),
        ip=client_ip(request),
    )
    result = ok(svc.serialize_sku(sku, product_name=product.name), "SKU 已创建")
    if reservation is not None:
        await idempotency.complete(session, reservation, result_payload=result, result_id=sku.id)
    await session.commit()
    return result


@router.get("/skus/overview")
async def list_sku_overview(
    stock_state: str | None = Query(None, pattern="^(positive|zero|negative|missing)$"),
    issue: str | None = Query(None, max_length=128, pattern="^(image|sale_price|cost|box|stock|inner|outer|qty|net|gross|abnormal)(,(image|sale_price|cost|box|stock|inner|outer|qty|net|gross|abnormal))*$"),
    export_xlsx: bool = False,
    keyword: str | None = None,
    status: str | None = "active",
    product_category: str | None = Query(None, max_length=2048),
    style_category: str | None = Query(None, max_length=2048),
    sku_type: str | None = Query(None, pattern="^(single|bundle)$"),
    sort: str = Query("series", pattern="^(recommended|series|code|newest)$"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    user: CurrentUser = Depends(require_permission("product:view")),
    session: AsyncSession = Depends(get_db),
):
    """产品中心首页：按 SKU 平铺，一行一个 SKU。

    价格是三个基础价格（出厂价、建议零售价、最低保护价），按主人
    2026-12-08 的口径不再按 `price:manage` 隐藏；编辑价格仍走各自
    的 `price:manage` 权限，不在这里放开写入口。
    """
    stmt = svc.build_sku_overview_stmt(
        keyword=keyword, status=status, product_category=product_category,
        style_category=style_category, sku_type=sku_type, sort=sort,
    )
    stmt = filter_warehouse_stock(stmt, stock_state)
    selected_issues = set(issue.split(",")) if issue else set()
    if export_xlsx:
        matched = []
        offset = 0
        while True:
            batch = (await session.execute(stmt.offset(offset).limit(500))).all()
            if not batch:
                break
            matched.extend(item for item in await _overview_items(session, batch, user)
                           if not selected_issues or selected_issues.intersection(item["issues"]))
            offset += len(batch)
            if len(batch) < 500:
                break
        return Response(await run_in_threadpool(sku_sheet.export_sheet, matched),
                        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": "attachment; filename=sku.xlsx"})
    # `paginate` 只取第一列（scalars），这里要同时拿 Sku 和 Product，
    # 所以自己分页；总数仍按同一语句的子查询算，筛选条件不会漏。
    page = max(page, 1)
    page_size = min(max(page_size, 1), 200)
    total = None
    if selected_issues:
        stmt, total = await issue_page(session, stmt, selected_issues, user, page, page_size)
    if total is None:
        total = int((await session.execute(
            select(func.count()).select_from(stmt.order_by(None).with_only_columns(Sku.id).subquery())
        )).scalar_one())
        stmt = stmt.offset((page - 1) * page_size).limit(page_size)
    rows = (await session.execute(stmt)).all()
    return ok(page_data(await _overview_items(session, rows, user), total, page, page_size))


def _has_crm_cover(sku, user):
    return "file:view" in user.permissions and bool((sku.manual_fields or {}).get("crm_cover_key"))


def _sku_photo_fields(sku, product, user, photos, real, main):
    has_cover = _has_crm_cover(sku, user)
    photo_id = photos.get(sku.id)
    inherited = main if main and main.source_image_url and not (
        sku.source_image_url or photo_id or has_cover) else None
    return {
        "source_image_url": sku.source_image_url,
        "display_photo_id": photo_id,
        "real_photo_id": real.get(sku.id),
        "has_crm_cover": has_cover,
        "main_image_url": inherited.source_image_url if inherited else None,
        "main_image_code": inherited.sku_code if inherited else None,
        # 历史产品预览可能取自其他 SKU，聚水潭商品只允许明确的款式主图。
        "product_image_url": product.jst_style_image_url or (
            product.source_image_url if not (sku.jst_id or sku.jst_bundle_code or product.jst_style_code) else None
        ),
    }


async def _overview_items(session, rows, user):
    if not rows:
        return []
    photos, real = await sku_photo_files(session, [s.id for s, _ in rows], user, include_real=True)
    products = list({product.id: product for _, product in rows}.values())
    counts = dict((await session.execute(select(Sku.product_id, func.count()).where(
        Sku.product_id.in_([p.id for p in products]), Sku.deleted_at.is_(None)
    ).group_by(Sku.product_id))).all())
    details = await svc.product_display_details(session, products)
    from app.modules.pricing.service import effective_costs_for_skus
    costs = await effective_costs_for_skus(session, [sku.id for sku, _ in rows])
    warehouses = await warehouse_payloads(session, [sku.id for sku, _ in rows])
    items = []
    main_items = {}
    packaging = await packing.overlays(session, [s for s, _ in rows], main_items=main_items)
    for sku, product in rows:
        detail = details.get(product.id, {})
        cost = costs.get(sku.id)
        stocks = warehouses.get(sku.id, {})
        remaining = [Decimal(w["remaining_qty"]) for w in stocks.values() if w.get("remaining_qty") is not None]
        items.append({
            **svc.serialize_sku(sku, product_name=product.name),
            **packaging[sku.id],
            "product_sku_count": counts.get(product.id, 0),
            "product_display_name": detail.get("display_name") or product.name,
            "product_sku_summary": detail.get("sku_summary") or "",
            "jst_style_code": product.jst_style_code,
            "product_category_code": product.product_category_code,
            "style_category_code": product.style_category_code,
            **_sku_photo_fields(sku, product, user, photos, real, main_items.get(sku.id)),
            "sku_type": "bundle" if sku.jst_bundle_code else "single",
            "factory_cost": cost.factory_cost if cost is not None else None,
            "sale_price": cost.sale_price if cost is not None else None,
            "price_visible": True,
            "warehouses": stocks,
            "known_remaining_qty": str(sum(remaining)) if remaining else None,
        })
        items[-1]["packing_warnings"] = packing.warnings(items[-1])
        items[-1]["issues"] = sku_sheet.issues(items[-1])
    return items


async def _check_sku_editable(session, sku, values):
    if sku.jst_id or sku.jst_bundle_code:
        changed = [key for key, value in values.items() if getattr(sku, key) != value]
        require_source_readonly(changed, is_sku=True, is_catalog_sku=bool(sku.jst_id))
    await master_svc.require_local_editable(session, sku, values)


@router.post("/skus/packaging/import")
async def import_packaging(file: UploadFile, request: Request,
                           apply: bool = False,
                           user: CurrentUser = Depends(require_permission("product:view")),
                           session: AsyncSession = Depends(get_db)):
    raw = await file.read(8000001)
    if len(raw) > 8000000:
        raise AppError(ErrorCode.PARAM_ERROR, "文件不能超过 8 MB", 422)
    try:
        records = await run_in_threadpool(sku_sheet.parse_sheet, raw)
    except Exception as exc:
        message = str(exc) if type(exc) is ValueError else "请上传有效的 Excel 导出表"
        raise AppError(ErrorCode.PARAM_ERROR, message, 422) from exc
    where = (Sku.sku_code.in_(records.keys()), Sku.deleted_at.is_(None), Product.deleted_at.is_(None))
    parents = select(Product).join(Sku, Sku.product_id == Product.id).where(*where).order_by(Product.id)
    query = select(Sku).join(Product, Sku.product_id == Product.id).where(*where).order_by(Sku.id)
    if apply:
        await session.execute(parents.with_for_update(of=Product))
        query = query.with_for_update(of=Sku)
    rows = (await session.scalars(query)).all()
    if len(rows) != len(records):
        raise AppError(ErrorCode.PARAM_ERROR, "存在无效或已删除的商品编码，请重新导出", 422)
    pending = []
    filled = overwritten = 0
    details = []
    labels = dict(zip(sku_sheet.FIELDS, sku_sheet.HEADER[7:14]))
    packaging = await packing.overlays(session, rows)
    for sku in rows:
        baseline, values = records[sku.sku_code]
        extra = packaging[sku.id]
        if sku_sheet.version({**svc.serialize_sku(sku), **extra}) != baseline:
            raise AppError(ErrorCode.VERSION_CONFLICT, f"{sku.sku_code} 包装资料已变化，请重新导出", 409)
        changes = packing.edit_values({k:v for k,v in values.items() if extra.get(k, getattr(sku, k)) != v}, extra)
        if changes:
            await _check_sku_editable(session, sku, changes)
            pending.append((sku, changes))
            for key, value in sorted(changes.items(), key=lambda pair: sku_sheet.FIELDS.index(pair[0])):
                old = extra.get(key, getattr(sku, key))
                if old is None:
                    filled += 1
                else:
                    overwritten += 1
                if not apply:
                    scale = 1 if key == "carton_qty" else 10
                    details.append([sku.sku_code, labels[key],
                                    float(old / scale) if old is not None else None,
                                    float(value / scale)])
    if apply:
        for sku, changes in pending:
            before = svc.serialize_sku(sku)
            for field, value in changes.items():
                setattr(sku, field, value)
                mark_manual_override(sku, field, user_id=user.id)
            packing.release_empty_groups(sku, changes)
            await write_audit(session, operator_id=user.id, action="update", business_type="sku",
                              business_id=sku.id, before=before, after=svc.serialize_sku(sku), ip=client_ip(request))
        await session.commit()
    return ok({"rows": len(rows), "changed": len(pending), "cleared": 0,
               "filled": filled, "overwritten": overwritten, "details": details})


@router.get("/skus")
async def list_skus(
    keyword: str | None = None,
    product_id: int | None = None,
    status: str | None = "active",
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    _: CurrentUser = Depends(require_permission("product:view")),
    session: AsyncSession = Depends(get_db),
):
    stmt = select(Sku, Product.name, *svc.choice_image_columns()).join(Product, Product.id == Sku.product_id).where(
        Sku.in_catalog(), Product.deleted_at.is_(None)
    )
    if keyword:
        term = keyword.strip()
        like = f"%{term}%"
        # 2026-12-11 发布拦截：f-string 表达式里带反斜杠只有 Python 3.12 支持，
        # 发布工具用系统 Python 3.10 做语法检查会失败，所以把 re.sub 提到外面算好再用。
        numbered_suffix = re.sub(r'(\d+)号', r'\1#', term)
        numbered_prefix = re.sub(r'(\d+)号', r'#\1', term)
        stmt = stmt.where(
            Sku.sku_code.ilike(like) | Sku.name.ilike(like) | Sku.specification.ilike(like)
            | Sku.name.ilike(f"%{numbered_suffix}%")
            | Sku.name.ilike(f"%{numbered_prefix}%")
            | Sku.specification.ilike(f"%{numbered_suffix}%")
            | Sku.specification.ilike(f"%{numbered_prefix}%")
        )
    if product_id:
        stmt = stmt.where(Sku.product_id == product_id)
    if status:
        stmt = stmt.where(Sku.available_for_sale() if status == "active" else Sku.status == status)
    stmt = stmt.order_by(Sku.id.desc())

    count_stmt = select(func.count()).select_from(stmt.order_by(None).subquery())
    total = int((await session.execute(count_stmt)).scalar_one())
    rows = (
        await session.execute(stmt.offset((page - 1) * page_size).limit(page_size))
    ).all()
    from app.modules.pricing.service import sku_cost_statuses
    cost_statuses = await sku_cost_statuses(session, [row[0].id for row in rows])
    packaging = await packing.overlays(session, [row[0] for row in rows])
    items = [{**svc.serialize_sku(sku, product_name=name), **packaging[sku.id],
              "reference_images": svc.reference_images(style, photo),
              "cost_status": cost_statuses[sku.id]} for sku, name, style, photo in rows]
    return ok(page_data(items, total, page, page_size))


async def _packing_items(session, rows, user, main_items, *, show_style=False):
    if not rows:
        return []
    style, image = svc.choice_image_columns()
    product_rows = await session.execute(select(
        Product.id, Product.jst_style_code, style.label("jst_style_image_url"), image
    ).where(Product.id.in_({s.product_id for s in rows})))
    products = {product.id: product for product in product_rows}
    photos, real = await sku_photo_files(session, [s.id for s in rows], user, include_real=True)
    return [{
        "id": sku.id, "product_id": sku.product_id, "code": sku.sku_code,
        "name": sku.name, "color": sku.color,
        **({"style_code": products[sku.product_id].jst_style_code} if show_style else {}),
        **_sku_photo_fields(sku, products[sku.product_id], user, photos, real, main_items.get(sku.id)),
    } for sku in rows]


@router.get("/skus/{sku_id}/packing-impact")
async def packing_impact(sku_id: int, user: CurrentUser = Depends(require_permission("product:view")),
                         session: AsyncSession = Depends(get_db)):
    source = await svc.get_sku_or_404(session, sku_id)
    main_items = {}
    rows = await packing.dependents(session, source, main_items=main_items)
    items = await _packing_items(session, rows, user, main_items)
    return ok([{**item, "bundle": bool(sku.jst_bundle_code)} for item, sku in zip(items, rows)])


@router.post("/skus/{sku_id}/packing-mode")
async def packing_mode(sku_id: int, group: str, resume: bool, expected: list[Decimal], request: Request,
                       user: CurrentUser = Depends(require_permission("product:view")),
                       session: AsyncSession = Depends(get_db)):
    fields = packing.GROUPS.get(group)
    if not fields:
        raise AppError(ErrorCode.PARAM_ERROR, "请选择箱规或装箱数", 422)
    locked = await svc.lock_sku_with_product(session, sku_id)
    if not locked or locked[0].deleted_at or locked[1].deleted_at:
        raise AppError(ErrorCode.NOT_FOUND, "商品不存在", 404)
    row = locked[0]
    extra = (await packing.overlays(session, [row]))[sku_id]
    current = [extra.get(k,getattr(row,k)) for k in fields]
    meta = dict(row.manual_fields or {})
    holds = dict(meta.get('packing_hold') or {})
    if current != expected or not packing.complete(current):
        raise AppError(ErrorCode.VERSION_CONFLICT, "箱规已变化，请刷新后再操作", 409)
    if resume:
        if holds.get(group) != [str(v.normalize()) for v in expected] or any(
                k in (meta.get('fields') or {}) for k in fields):
            raise AppError(ErrorCode.VERSION_CONFLICT, "已单独维护的资料不能自动覆盖", 409)
        changes = dict.fromkeys(fields)
        del holds[group]
    else:
        if not extra.get('packing_sources', {}).get(group):
            raise AppError(ErrorCode.VERSION_CONFLICT, "该项没有自动关联", 409)
        changes = dict(zip(fields,current))
        holds[group] = [str(v.normalize()) for v in expected]
    await _check_sku_editable(session, row, changes)
    before = svc.serialize_sku(row)
    if not resume:
        packing.release_empty_groups(row, fields)
    row.manual_fields = {**(row.manual_fields or {}), 'packing_hold': holds}
    for k,v in changes.items():
        setattr(row,k,v)
    if resume:
        extra = (await packing.overlays(session, [row]))[sku_id]
        if not extra.get('packing_sources', {}).get(group):
            await session.rollback()
            raise AppError(ErrorCode.VERSION_CONFLICT, "暂无唯一可用的关联箱规，已保留原值", 409)
    await write_audit(session,operator_id=user.id,action='update',business_type='sku',business_id=sku_id,
                      before=before,after=svc.serialize_sku(row),ip=client_ip(request))
    await session.commit()
    return ok(True)


@router.post("/skus/{sku_id}/packing-links")
async def old_packing_links(sku_id: int, user: CurrentUser = Depends(require_permission("product:view"))):
    # 未刷新的客户端会先写当前商品并默认全选，同款不能再创建旧的长期关联。
    raise AppError(ErrorCode.VERSION_CONFLICT, "包装维护方式已更新，请刷新页面后重新选择商品", 409)


@router.post("/skus/{sku_id}/packing-batch")
async def packing_batch_edit(sku_id: int, payload: PackingBatch, request: Request,
                             user: CurrentUser = Depends(require_permission("product:view")),
                             session: AsyncSession = Depends(get_db)):
    prepared = await packing_batch.prepare(session, sku_id, payload)
    if payload.targets is None:
        source, peers, copies, patch, meta = prepared
        await _check_sku_editable(session, source, patch)
        rows = [source, *peers, *(r for r, _ in copies.values())]
        items = await _packing_items(session, rows, user, {}, show_style=bool(copies))
        for item, row in zip(items, rows):
            item.update(meta[row.id])
            item["current"] = dict(zip(packing.FIELDS, packing.values(row, packing.FIELDS)))
        if copies:
            items[0]["size_label"] = packing.size_label(source)
        return ok({"source": items[0], "items": items[1:1 + len(peers)],
                   "copy_items": items[1 + len(peers):], "changes": patch})

    source, targets, patch = prepared
    pending = [(source, patch), *targets]
    for row, changes in pending:
        await _check_sku_editable(session, row, changes)
    for row, changes in pending:
        changed = {k: v for k, v in changes.items() if getattr(row, k) != v}
        if not changed:
            continue
        before = svc.serialize_sku(row)
        for key, value in changed.items():
            setattr(row, key, value)
            mark_manual_override(row, key, user_id=user.id)
        packing.release_empty_groups(row, changed)
        row.manual_fields = {k: v for k, v in (row.manual_fields or {}).items()
                             if k not in ("packing_parent", "packing_hold")}
        after = svc.serialize_sku(row)
        if row.id != source.id:
            after["packing_copy_from"] = source.sku_code
        await write_audit(session, operator_id=user.id, action="update", business_type="sku",
                          business_id=row.id, before=before, after=after, ip=client_ip(request))
    await session.commit()
    return ok({"count": len(pending)})


@router.patch("/skus/{sku_id}/packaging")
async def edit_packaging(sku_id: int, payload: SkuUpdate, request: Request,
                         user: CurrentUser = Depends(require_permission("product:view")),
                         session: AsyncSession = Depends(get_db)):
    # Same field boundary as the packaging spreadsheet. Reuse SKU locking and audit.
    keys = payload.model_fields_set - {"expected_fields"}
    if not keys or not keys.issubset(sku_sheet.FIELDS) or payload.expected_fields is None:
        raise AppError(ErrorCode.PARAM_ERROR, "请仅提交包装字段和修改前的值", 422)
    return await update_sku(sku_id, payload, request, user, session)


@router.patch("/skus/{sku_id}")
async def update_sku(
    sku_id: int,
    payload: SkuUpdate,
    request: Request,
    user: CurrentUser = Depends(require_permission("product:manage")),
    session: AsyncSession = Depends(get_db),
):
    locked = await svc.lock_sku_with_product(session, sku_id)
    if locked is None:
        raise AppError(ErrorCode.NOT_FOUND, "SKU 不存在", 404)
    sku, product = locked
    if sku.deleted_at is not None or product.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "SKU 不存在", 404)
    data = payload.model_dump(exclude_unset=True, exclude={"expected_fields"})
    if "unit_cost" in data and "price:manage" not in user.permissions:
        raise AppError(
            ErrorCode.PRICE_PERMISSION_DENIED,
            "单件成本（内部）只有价格管理权限可以维护",
            403,
        )
    changed_fields = [field for field, value in data.items() if getattr(sku, field) != value]
    if "status" in data and (sku.jst_id or sku.jst_bundle_code):
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "此商品启停由聚水潭维护，请在聚水潭修改", 409)
    if (sku.jst_id or sku.jst_bundle_code) and any(field in data and data[field] != getattr(sku, field) for field in ('sku_code', 'name')):
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, '此商品编码和名称由聚水潭维护，请在聚水潭修改', 409)
    await _check_sku_editable(session, sku, data)
    if set(data).intersection(sku_sheet.FIELDS):
        from types import SimpleNamespace
        extra = (await packing.overlays(session, [sku]))[sku.id]
        _check_edit_baseline(SimpleNamespace(**{**vars(sku), **extra}), data, payload.expected_fields)
        data = packing.edit_values(data, extra)
        changed_fields = [k for k,v in data.items() if getattr(sku,k) != v or k in extra]
        await _check_sku_editable(session, sku, data)
    else:
        _check_edit_baseline(sku, data, payload.expected_fields)
    if "sku_code" in data:
        await svc.ensure_sku_code_unique(session, data["sku_code"], exclude_id=sku.id)
    before = svc.serialize_sku(sku)
    for field, value in data.items():
        setattr(sku, field, value)
    for field in changed_fields:
        mark_manual_override(sku, field, user_id=user.id)
    released = packing.release_empty_groups(sku, data.keys())
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise AppError(ErrorCode.DUPLICATE, f"SKU 编码 {data.get('sku_code')} 已存在", 409) from exc
    await write_audit(
        session,
        operator_id=user.id,
        action="update",
        business_type="sku",
        business_id=sku.id,
        before=before,
        after=svc.serialize_sku(sku),
        ip=client_ip(request),
    )
    restored = (await packing.overlays(session, [sku]))[sku.id] if released else {}
    impact = None
    if set(changed_fields).intersection(packing.INNER) and packing.complete(packing.values(sku, packing.INNER)):
        impact = [{"code": row.sku_code, "name": row.name, "bundle": bool(row.jst_bundle_code)}
                  for row in await packing.dependents(session, sku)]
    await session.commit()
    return ok({**svc.serialize_sku(sku), **restored, "packing_impact": impact}, "已保存")


@router.post("/skus/{sku_id}/enable")
async def enable_sku(
    sku_id: int,
    user: CurrentUser = Depends(require_permission("product:manage")),
    session: AsyncSession = Depends(get_db),
):
    locked = await svc.lock_sku_with_product(session, sku_id)
    if locked is None:
        raise AppError(ErrorCode.NOT_FOUND, "SKU 不存在", 404)
    sku, product = locked
    if sku.deleted_at is not None or product.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "SKU 不存在", 404)
    if sku.jst_id or sku.jst_bundle_code:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "此商品启停由聚水潭维护，请在聚水潭修改", 409)
    sku.status = "active"
    await write_audit(
        session, operator_id=user.id, action="enable", business_type="sku", business_id=sku.id
    )
    await session.commit()
    return ok(None, "SKU 已启用")


@router.post("/skus/{sku_id}/disable")
async def disable_sku(
    sku_id: int,
    user: CurrentUser = Depends(require_permission("product:manage")),
    session: AsyncSession = Depends(get_db),
):
    locked = await svc.lock_sku_with_product(session, sku_id)
    if locked is None:
        raise AppError(ErrorCode.NOT_FOUND, "SKU 不存在", 404)
    sku, product = locked
    if sku.deleted_at is not None or product.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "SKU 不存在", 404)
    if sku.jst_id or sku.jst_bundle_code:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "此商品启停由聚水潭维护，请在聚水潭修改", 409)
    sku.status = "disabled"
    await write_audit(
        session, operator_id=user.id, action="disable", business_type="sku", business_id=sku.id
    )
    await session.commit()
    return ok(None, "SKU 已停用")


@router.delete("/skus/{sku_id}")
async def delete_sku(
    sku_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("product:manage")),
    session: AsyncSession = Depends(get_db),
):
    locked = await svc.lock_sku_with_product(session, sku_id)
    if locked is None:
        raise AppError(ErrorCode.NOT_FOUND, "SKU 不存在", 404)
    sku, product = locked
    if sku.deleted_at is not None or product.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "SKU 不存在", 404)
    await _remove_sku(session, sku, user, request)
    await session.commit()
    return ok(None, "SKU 已删除")


@router.post("/skus/{sku_id}/interest")
async def record_sku_interest(
    sku_id: int,
    user: CurrentUser = Depends(require_permission("product:view")),
    session: AsyncSession = Depends(get_db),
):
    await svc.record_interest(session, sku_id, user.id)
    return ok(None)


@router.post("/skus/batch-delete")
async def delete_sku_codes(
    payload: SkuDeletion,
    request: Request,
    user: CurrentUser = Depends(require_permission("product:view")),
    session: AsyncSession = Depends(get_db),
):
    # Older clients used this route for both single and bulk removal.
    raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "旧版删除入口已停用，商品未改动，请刷新页面", 410)


@router.post("/skus/change-codes")
async def change_sku_codes(
    payload: SkuCodeChange,
    request: Request,
    user: CurrentUser = Depends(require_permission("product:view")),
    session: AsyncSession = Depends(get_db),
):
    ids = list(payload.codes)
    # Lock parents first, in a stable order consistent with product deletion.
    parents = (await session.execute(select(Product).join(Sku)
        .where(Sku.id.in_(ids), Product.deleted_at.is_(None))
        .order_by(Product.id).with_for_update(of=Product))).scalars().all()
    rows = (await session.execute(select(Sku).where(
        Sku.id.in_(ids), Sku.product_id.in_({p.id for p in parents}), Sku.deleted_at.is_(None)
    ).order_by(Sku.id).with_for_update().execution_options(populate_existing=True))).scalars().all()
    if len(rows) != len(ids) or any(
        payload.codes[row.id] != row.sku_code or row.crm_code is None
        for row in rows
    ):
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "编码或状态已变化，本次未修改，请刷新后重选", 409)
    for row in rows:
        before = row.crm_code
        row.manual_fields = {**(row.manual_fields or {}), "crm_code": None}
        await write_audit(
            session, operator_id=user.id, business_type="sku", business_id=row.id,
            action="clear_sku_code",
            before={"sku_code": before}, after={"sku_code": row.crm_code}, ip=client_ip(request),
        )
    await session.commit()
    return ok(None, "商品编码已删除")


async def _remove_sku(session, sku, user, request):
    from datetime import UTC, datetime

    before = svc.serialize_sku(sku)
    sku.deleted_at = datetime.now(UTC)
    await write_audit(
        session,
        operator_id=user.id,
        action="delete",
        business_type="sku",
        business_id=sku.id,
        before=before,
        # `via=direct` 表明"这条 SKU 是被人单独删的"（随产品删的那几条写
        # `via=product_delete`，见 delete_product）；`deleted_at` 把当时的值钉下来，
        # 回收站据此确认这条留痕就是本次删除留下的，不用靠时间猜。
        after={"via": "direct", "deleted_at": sku.deleted_at.isoformat()},
        ip=client_ip(request),
    )


@router.post("/skus/{sku_id}/restore")
async def restore_sku(
    sku_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("product:manage")),
    session: AsyncSession = Depends(get_db),
):
    """从回收站恢复单个 SKU。

    它的产品必须**已经恢复**：产品还在回收站时恢复 SKU，等于造出一个挂在
    已删产品下的孤儿 —— 产品列表里根本看不到它（口径见
    `recycle.service.restore_sku`）。这种情况直接让用户先恢复产品。

    ⚠️ **锁序：「先产品、后 SKU」**，与删除产品 / 恢复产品 / 新增 SKU 一致。
    所以这里是"先只读一下 product_id（不加锁）→ 锁产品 → 再锁 SKU"，
    而不是先锁 SKU 再补产品锁 —— 后者与"恢复产品"方向相反，两边同时进行时死锁。
    锁住产品之后 SKU 还要**重新读一遍**（`populate_existing`），
    否则拿到的可能是锁之前读进内存的旧值。
    """
    locked = await svc.lock_sku_with_product(session, sku_id)
    if locked is None:
        raise AppError(ErrorCode.NOT_FOUND, "SKU 不存在", 404)
    row, product = locked

    await recycle_svc.restore_sku(session, row, product=product)
    await write_audit(
        session,
        operator_id=user.id,
        action="restore",
        business_type="sku",
        business_id=row.id,
        ip=client_ip(request),
    )
    await session.commit()
    return ok(None, "SKU 已恢复")


# ------------------- 03-API §14 §15 补齐：SKU 单条与产品子资源
#
# 这几条多数是"文档有路径、代码有等价能力"的补齐（SKU 的增改删原本挂在
# `/products/{id}/skus` 下），但 **产品附件与知识库是文档明确要求、
# 代码完全没有的**：产品详情页要看图纸/检测报告与产品知识。


@router.get("/skus/{sku_id}")
async def get_sku(
    sku_id: int,
    _: CurrentUser = Depends(require_permission("product:view")),
    session: AsyncSession = Depends(get_db),
):
    """单条 SKU（03-API §15）。"""
    sku = await svc.get_sku_or_404(session, sku_id)
    product = await session.get(Product, sku.product_id)
    return ok({**svc.serialize_sku(sku), **(await packing.overlays(session, [sku]))[sku.id], "product_name": product.name if product else None})


@router.post("/skus")
async def create_standalone_sku(
    payload: SkuStandaloneCreate,
    request: Request,
    user: CurrentUser = Depends(require_permission("product:manage")),
    session: AsyncSession = Depends(get_db),
):
    """新增 SKU（03-API §15 的扁平写法）。

    与 `/products/{id}/skus` 同理：产品 id 在 URL 上的那种写法的扁平版，
    所以这里 product_id 必须在请求体里给。两者共用同一套校验
    （产品存在 + SKU 编码唯一），不会出现"从哪个入口进来规则不一样"。

    ⚠️ **也要先取产品行锁**，理由与嵌套写法一字不差：产品有效才允许挂 SKU，
    而"读一眼产品还在不在"和"真的插进去"之间隔着一段时间 —— 期间产品可能正好
    被删掉（连它名下 SKU 一起软删），插入就落成挂在已删产品下的孤儿。
    这里原先走的是**不带锁**的 `get_product_or_404`：同一个规矩、两个入口两套写法，
    等于把漏洞留在了没跟着改的那扇门上（并发下表现为"产品已删、SKU 还在"）。
    """
    request_key = idempotency.request_key_from(request, payload.request_key)
    reservation = None
    if request_key:
        reservation = await idempotency.reserve(
            session, user_id=user.id, action="sku:create", request_key=request_key,
            payload=payload.model_dump(exclude={"request_key"}), result_type="sku",
        )
        if reservation.should_replay:
            replayed_sku = await svc.get_sku_or_404(session, reservation.replay_id)
            await svc.get_product_or_404(session, replayed_sku.product_id)
            return reservation.replay_payload
    product = await svc.lock_product(session, payload.product_id)
    if product is None or product.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "产品不存在", 404)
    data = payload.model_dump(exclude={"product_id", "request_key"})
    data["sku_code"] = await svc.resolve_new_sku_code(session, payload.sku_code)
    sku = Sku(**data, product_id=product.id)
    session.add(sku)
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise AppError(ErrorCode.DUPLICATE, f"SKU 编码 {data['sku_code']} 已存在", 409) from exc
    await write_audit(
        session,
        operator_id=user.id,
        action="create",
        business_type="sku",
        business_id=sku.id,
        after=svc.serialize_sku(sku, product_name=product.name),
        ip=client_ip(request),
    )
    result = ok(svc.serialize_sku(sku, product_name=product.name), "SKU 已创建")
    if reservation is not None:
        await idempotency.complete(session, reservation, result_payload=result, result_id=sku.id)
    await session.commit()
    return result


@router.get("/products/{product_id}/files")
async def list_product_files(
    product_id: int,
    _: CurrentUser = Depends(require_permission("product:view")),
    session: AsyncSession = Depends(get_db),
):
    """产品的附件（03-API §14）：图纸、检测报告、认证证书等。

    复用通用附件表（`business_files`），与客户/商机的附件是同一套机制，
    不另建一张"产品文档表"。
    """
    from app.modules.file.model import BusinessFile, FileRecord
    from app.modules.file.router import is_previewable

    product = await session.get(Product, product_id)
    if product is None or product.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "产品不存在", 404)

    rows = (
        await session.execute(
            select(BusinessFile, FileRecord)
            .join(FileRecord, FileRecord.id == BusinessFile.file_id)
            .where(
                BusinessFile.business_type == "product",
                BusinessFile.business_id == product_id,
            )
            .order_by(BusinessFile.id.desc())
        )
    ).all()
    return ok(
        [
            {
                "business_file_id": link.id,
                "file_id": stored.id,
                "name": stored.file_name,
                "mime_type": stored.mime_type,
                "size": stored.size,
                "category": link.category,
                "remark": link.remark,
                "created_at": stored.created_at,
                "previewable": is_previewable(stored),
            }
            for link, stored in rows
        ]
    )


@router.post("/products/{product_id}/files")
async def attach_product_file(
    product_id: int,
    request: Request,
    file_id: int = Query(..., description="先调 POST /files/upload 拿到的文件 id"),
    category: str | None = Query(None, max_length=32),
    remark: str | None = Query(None, max_length=255),
    user: CurrentUser = Depends(require_permission("product:manage")),
    session: AsyncSession = Depends(get_db),
):
    """给产品挂附件（03-API §14）：图纸、检测报告、认证证书等（POST）。

    与 `POST /business/product/{id}/files` 是同一份实现的两个入口 ——
    产品详情页用这个更自然。底层都是 `business_files`，不另建表。
    """
    from app.modules.file.model import BusinessFile, FileRecord

    product = await session.get(Product, product_id)
    if product is None or product.deleted_at is not None:
        # 存在性单独一条 404：前端要能区分"这个产品没了"和"你没权限"。
        # 已软删的产品与不存在同等待遇——不能再往上挂附件。
        raise AppError(ErrorCode.NOT_FOUND, "产品不存在", 404)
    record = await session.get(FileRecord, file_id)
    if record is None:
        raise AppError(ErrorCode.NOT_FOUND, f"文件 id={file_id} 不存在", 404)

    # 与 `POST /business/{business_type}/{business_id}/files` 同一纪律：**两个方向都要校验**。
    # 这里曾经只校验目标产品存在、不校验源文件可见性，于是成了越权下载通道——
    # `product` 属 NO_OWNER_MODELS（对全体可见），而 `can_access_file` 只要有一条可见关联就放行，
    # 所以"挂一条关联"本身就等于授权：把别人的 file_id 挂到任意产品上即可下载别人的原件。
    from app.modules.file.access import can_access_file, visible_object

    if not await can_access_file(session, user, file_id):
        raise AppError(ErrorCode.DATA_SCOPE_DENIED, "该文件不在你的可见范围内", 403)
    # 目标侧也走**同一份判据**（不再在这里手写"产品在不在"）：产品附件的查看权是
    # `product:view`、写入权是 `product:manage`（2026-10-07 收紧，与路由级权限码
    # 是同一个；见 access.NO_OWNER_MODELS 的说明）。
    if not await visible_object(
        session, user, business_type="product", business_id=product_id, write=True
    ):
        raise AppError(
            ErrorCode.DATA_SCOPE_DENIED, "不能给该产品挂附件：你没有产品资料的维护权限", 403
        )

    # 给一份**已存在**的文件新增引用之前先锁它的行：与删除入口（通用删除、
    # 回款删凭证）串行化，避免"检查时没人引用、删掉后才挂上来"的悬空引用
    # （第十一批 11.2 第 7 条）。
    from app.modules.file import service as file_service

    # ⚠️ 拿到锁之后**必须用重读到的这一条**（2026-10-08 复审 11.2）：上面那次
    # `session.get` 是加锁前的快照，而"删文件"完全可以在这两步之间提交 ——
    # 只用锁不用重读，等锁等到了文件却已经被删，照样插一条悬空关联。
    # 返回 None = 这份文件已经不在库里了。
    record = await file_service.lock_file_row(session, file_id)
    if record is None:
        raise AppError(ErrorCode.NOT_FOUND, f"文件 id={file_id} 不存在", 404)
    if not await visible_object(
        session, user, business_type="product", business_id=product_id, write=True
    ) or not await can_access_file(session, user, file_id):
        raise AppError(
            ErrorCode.DATA_SCOPE_DENIED,
            "不能给该产品挂附件：产品或文件已不在你的可见范围内",
            403,
        )
    link = BusinessFile(
        business_type="product",
        business_id=product_id,
        file_id=file_id,
        category=category,
        remark=remark,
    )
    session.add(link)
    await session.flush()
    await write_audit(
        session,
        operator_id=user.id,
        action="attach",
        business_type="product",
        business_id=product_id,
        after={"file_id": file_id, "file_name": record.file_name, "category": category},
        ip=client_ip(request),
    )
    await session.commit()
    return ok(
        {"business_file_id": link.id, "file_id": file_id, "name": record.file_name},
        "已关联",
    )


@router.get("/products/{product_id}/knowledge")
async def product_knowledge(
    product_id: int,
    _: CurrentUser = Depends(require_permission("product:view")),
    session: AsyncSession = Depends(get_db),
):
    """产品知识（03-API §14），供销售查阅与 AI 检索引用。

    字段就是产品上的 `knowledge`（PRD 里叫"产品资料/卖点/常见问题"），
    这里单独出一个接口是因为详情页的"知识"标签要能独立刷新，
    也方便以后换成结构化知识库而不改前端。
    """
    product = await session.get(Product, product_id)
    if product is None or product.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "产品不存在", 404)
    return ok(
        {
            "product_id": product.id,
            "name": product.name,
            "description": product.description,
            "knowledge": product.knowledge,
            # 界面上没填知识时给个明确提示，而不是显示空白让人以为加载失败
            "has_content": bool((product.knowledge or "").strip()),
        }
    )


# ================================================================ §8.14
# 在产 SKU 的权威字段、来源时间与差异确认。
#
# 权限口径：读要 `product:view`；凡是**改主数据或定口径**的动作（接收来源、改码、
# 停用、登记字段权威、核定差异）一律要 `product:manage`，并且每个动作都写审计 ——
# 这些动作会改掉正在报价用的口径，必须能回答"谁在什么时候改的、依据什么"。


@router.get("/sku-master/skus/{sku_id}")
async def sku_master_overview(
    sku_id: int,
    _: CurrentUser = Depends(require_permission("product:view")),
    session: AsyncSession = Depends(get_db),
):
    """每个关键字段的**来源 / 更新时间 / 外部身份 / 人工确认版本** + 待确认差异。

    未核实的来源在这里显示"待核实"，未拍板的字段权威显示"未拍板"——
    这两句话是数据支撑的结论，不是页面上的静态提示。
    """
    return ok(await master_svc.sku_master_overview(session, sku_id))


@router.get("/sku-master/skus/{sku_id}/confirmed")
async def sku_confirmed_master(
    sku_id: int,
    _: CurrentUser = Depends(require_permission("product:view")),
    session: AsyncSession = Depends(get_db),
):
    """这个 SKU 最近一版**已确认**的主数据（正式报价应当引用它）。

    没有确认版本时返回 `version=None` 与说明，而不是拿当前值冒充已确认值。
    """
    version = await master_svc.confirmed_master_version(session, sku_id)
    if version is None:
        return ok(
            {
                "sku_id": sku_id,
                "version": None,
                "message": "这个 SKU 还没有人工确认过的主数据版本，正式报价不可引用",
            }
        )
    return ok({"sku_id": sku_id, "version": version, "message": "已确认版本"})


@router.get("/sku-master/diffs")
async def list_sku_master_diffs(
    sku_id: int | None = None,
    status: str | None = None,
    diff_type: str | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    _: CurrentUser = Depends(require_permission("product:view")),
    session: AsyncSession = Depends(get_db),
):
    """SKU 主数据差异清单（待确认队列）。"""
    items, total = await master_svc.list_sku_diffs(
        session,
        sku_id=sku_id,
        status=status,
        diff_type=diff_type,
        page=page,
        page_size=page_size,
    )
    return ok(page_data(items, total, page, page_size))


@router.get("/sku-master/identities")
async def list_sku_identities(
    sku_id: int | None = None,
    system_type: str | None = None,
    match_status: str | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    _: CurrentUser = Depends(require_permission("product:view")),
    session: AsyncSession = Depends(get_db),
):
    """SKU 的外部身份台账；`match_status=pending` 就是**待匹配**（本地还没这条 SKU）。"""
    items, total = await master_svc.list_identity_sources(
        session,
        sku_id=sku_id,
        system_type=system_type,
        match_status=match_status,
        page=page,
        page_size=page_size,
    )
    return ok(page_data(items, total, page, page_size))


@router.post("/sku-master/sources/ingest")
async def ingest_sku_source(
    payload: SkuIngestRequest,
    request: Request,
    user: CurrentUser = Depends(require_permission("product:manage")),
    session: AsyncSession = Depends(get_db),
):
    """接收一条外部来源的 SKU 数据（真实取数列为待外部验收，这里由桥接方喂）。

    只登记"来源值 + 差异"：**不会**改本地 SKU。空值不覆盖，同名不同码不合并。
    """
    result = await master_svc.ingest_external_sku(
        session,
        system_type=payload.system_type,
        external_code=payload.external_code,
        external_name=payload.external_name,
        shop_id=payload.shop_id,
        source_updated_at=payload.source_updated_at,
        fields=payload.fields,
        operator_id=user.id,
    )
    await write_audit(
        session,
        operator_id=user.id,
        action="sku_master_ingest",
        business_type="sku_identity_source",
        business_id=result["identity"]["id"],
        after={
            "system_type": payload.system_type,
            "external_code": payload.external_code,
            "matched_sku_id": result.get("matched_sku_id"),
            "fields": sorted(payload.fields),
        },
        source="INTEGRATION",
        ip=client_ip(request),
    )
    await session.commit()
    return ok(result, result.get("message") or "已登记来源数据")


@router.post("/sku-master/identities/{source_id}/replay")
async def replay_sku_identity(
    source_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("product:manage")),
    session: AsyncSession = Depends(get_db),
):
    """待匹配的外部身份重放：本地补建 SKU 之后落成字段权威（不必重新取数）。"""
    source = await master_svc.get_identity_source(session, source_id)
    result = await master_svc.replay_identity_source(session, source, operator_id=user.id)
    await write_audit(
        session,
        operator_id=user.id,
        action="sku_master_replay",
        business_type="sku_identity_source",
        business_id=source.id,
        after={"replayed": result.get("replayed"), "sku_id": result["identity"]["sku_id"]},
        source="INTEGRATION",
        ip=client_ip(request),
    )
    await session.commit()
    return ok(result, result["message"])


@router.post("/sku-master/identities/{source_id}/rename")
async def rename_sku_identity(
    source_id: int,
    payload: SkuRenameRequest,
    request: Request,
    user: CurrentUser = Depends(require_permission("product:manage")),
    session: AsyncSession = Depends(get_db),
):
    """来源改码：老身份行保留成历史，本地编码不被自动修改。"""
    source = await master_svc.get_identity_source(session, source_id)
    result = await master_svc.rename_identity_source(
        session, source, new_external_code=payload.new_external_code, operator_id=user.id
    )
    await write_audit(
        session,
        operator_id=user.id,
        action="sku_master_rename_source",
        business_type="sku_identity_source",
        business_id=source.id,
        after={
            "old_code": result["old_identity"]["external_code"],
            "new_code": result["new_identity"]["external_code"],
        },
        source="INTEGRATION",
        ip=client_ip(request),
    )
    await session.commit()
    return ok(result, result["message"])


@router.post("/sku-master/identities/{source_id}/stop")
async def stop_sku_identity(
    source_id: int,
    payload: SkuStopRequest,
    request: Request,
    user: CurrentUser = Depends(require_permission("product:manage")),
    session: AsyncSession = Depends(get_db),
):
    """来源标记停用：只挂差异，本地 SKU 状态不动（停用要人工确认）。"""
    source = await master_svc.get_identity_source(session, source_id)
    result = await master_svc.mark_identity_stopped(
        session, source, note=payload.note, operator_id=user.id
    )
    await write_audit(
        session,
        operator_id=user.id,
        action="sku_master_source_stopped",
        business_type="sku_identity_source",
        business_id=source.id,
        after={"external_code": source.external_code, "note": payload.note},
        source="INTEGRATION",
        ip=client_ip(request),
    )
    await session.commit()
    return ok(result, result["message"])


@router.post("/sku-master/authority")
async def set_sku_field_authority(
    payload: SkuAuthorityRequest,
    request: Request,
    user: CurrentUser = Depends(require_permission("product:manage")),
    session: AsyncSession = Depends(get_db),
):
    """登记字段权威归属（留空 = 撤回归属/未拍板）。

    默认是空的：§8.14 要求"不默认任一系统为主"，所以归属必须有人显式说清楚。
    """
    result = await master_svc.set_field_authority(
        session,
        sku_id=payload.sku_id,
        field_name=payload.field_name,
        authority=payload.authority,
        operator_id=user.id,
    )
    await write_audit(
        session,
        operator_id=user.id,
        action="sku_master_set_authority",
        business_type="sku",
        business_id=payload.sku_id,
        after={"field_name": payload.field_name, "authority": payload.authority},
        ip=client_ip(request),
    )
    await session.commit()
    return ok(result, result["message"])


@router.post("/sku-master/skus/{sku_id}/confirm-local")
async def confirm_local_sku_master(
    sku_id: int,
    payload: SkuLocalConfirmRequest,
    request: Request,
    user: CurrentUser = Depends(require_permission("product:manage")),
    session: AsyncSession = Depends(get_db),
):
    """**本地直接确认**主数据：核对本地值后一次确认并冻结一版快照。

    补的是这条链缺的那一段（审查 2026-10-10 实测的 P1 流程阻断）：
    本地建 SKU 不产生确认记录与快照，唯一的确认动作又挂在**差异记录**上，
    于是"零差异"的本地 SKU 没有可引用的已确认版本 → 正式发送被硬拦、无路可走。
    "从外部导入一次"也不是可靠出口：来源值与本地一致时零差异，仍然没有入口。

    确认的是**当前本地值**（与差异核定的"保留本地"同一口径），
    记录操作人与时间并生成 `sku_master_versions` 快照，供正式报价引用。
    """
    if payload.sku_id != sku_id:
        raise AppError(ErrorCode.PARAM_ERROR, "路径里的 sku_id 与请求体不一致", 422)
    result = await master_svc.confirm_local_master(
        session,
        sku_id=sku_id,
        fields=tuple(payload.fields) if payload.fields else master_svc.QUOTE_DISPLAY_FIELDS,
        note=payload.note,
        operator_id=user.id,
    )
    await write_audit(
        session,
        operator_id=user.id,
        # 「又核对了一遍、但确认值没变」与「真的确认/改了值」分开记
        # （主人 2026-10-10 拍板：不改确认时间，但要留核对痕迹）。
        # 这样两个问题都答得出来："确认值变过几次"（看字段的 confirmed_version）
        # 与"有人核对过几次"（看这两类审计的条数）。
        action=("sku_master_recheck" if result.get("recheck") else "sku_master_confirm_local"),
        business_type="sku",
        business_id=sku_id,
        after={
            "confirmed_fields": result["confirmed_fields"],
            "changed_fields": result.get("changed_fields") or [],
            "values": result["values"],
            "version_no": result["version_no"],
            "snapshot_created": result.get("snapshot_created"),
            "note": payload.note,
        },
        ip=client_ip(request),
    )
    await session.commit()
    return ok(result, result["message"])


@router.post("/sku-master/diffs/{diff_id}/confirm")
async def confirm_sku_master_diff(
    diff_id: int,
    payload: SkuMasterDiffConfirmRequest,
    request: Request,
    user: CurrentUser = Depends(require_permission("product:manage")),
    session: AsyncSession = Depends(get_db),
):
    """核定一条 SKU 主数据差异：**唯一**能改 SKU 关键字段的入口，改动留版本快照。"""
    diff = await session.get(IntegrationDiff, diff_id)
    if diff is None or diff.domain != "sku_master":
        raise AppError(ErrorCode.NOT_FOUND, f"SKU 主数据差异编号 {diff_id} 不存在", 404)
    result = await master_svc.confirm_sku_diff(
        session,
        diff,
        resolution=payload.resolution,
        note=payload.note,
        operator_id=user.id,
    )
    await write_audit(
        session,
        operator_id=user.id,
        action="sku_master_diff_confirm",
        business_type="integration_diff",
        business_id=diff.id,
        before={"status": "open", "diff_type": diff.diff_type},
        after={
            "status": result["diff"]["status"],
            "resolution": payload.resolution,
            "applied_to_local": result["applied_to_local"],
            "detail": result["detail"],
            "version_no": (result.get("version") or {}).get("version_no"),
        },
        ip=client_ip(request),
    )
    await session.commit()
    return ok(result, result["message"])


@router.get("/products/{product_id}/bundles")
async def product_bundles(
    product_id: int,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    bundle_id: int | None = Query(None, ge=1),
    user: CurrentUser = Depends(require_permission("product:view")),
    session: AsyncSession = Depends(get_db),
):
    await svc.get_product_or_404(session, product_id)
    from app.modules.product.bundles import list_related_bundles
    return ok(await list_related_bundles(
        session, product_id, page, page_size,
        bundle_id=bundle_id, can_read_cost="price:manage" in user.permissions,
    ))



from app.modules.product.inventory_api import router as inventory_router
router.include_router(inventory_router)

def _photo_path(key):
    from app.modules.file.storage import file_root
    return file_root() / "published-sku" / (key + ".jpg")


@router.get("/sku-photos/{key}.jpg", include_in_schema=False)
async def published_photo(key: str):
    from fastapi.responses import FileResponse
    if not re.fullmatch("[0-9a-f]{64}", key) or not _photo_path(key).is_file():
        return Response(status_code=404)
    return FileResponse(_photo_path(key), media_type="image/jpeg",
                        headers={"X-Content-Type-Options": "nosniff"})


def _photo_bytes(data):
    import io
    from PIL import Image, ImageOps
    try:
        with Image.open(io.BytesIO(data), formats=["JPEG", "PNG", "WEBP"]) as image:
            if image.width * image.height > 16000000:
                raise ValueError
            image = ImageOps.exif_transpose(image).convert("RGBA")
            image.thumbnail((2400, 2400))
            clean = Image.new("RGB", image.size, "white")
            clean.paste(image, mask=image.getchannel("A"))
            out = io.BytesIO()
            clean.save(out, "JPEG", quality=92)
            return out.getvalue()
    except (ValueError, OSError, Image.DecompressionBombError) as exc:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "请上传有效图片，最多 1600 万像素", 422) from exc


def _crm_cover_path(key):
    from app.modules.file.storage import file_root
    return file_root() / "crm-covers" / (key + ".jpg")


@router.get("/crm-covers/{kind}/{target_id}")
async def crm_cover(kind: Literal["products", "skus"], target_id: int,
                    user: CurrentUser = Depends(require_permission("product:view")),
                    session: AsyncSession = Depends(get_db)):
    from fastapi.responses import FileResponse
    if "file:view" not in user.permissions:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "缺少图片查看权限", 403)
    if kind == "products":
        row = await svc.get_product_or_404(session, target_id)
    else:
        row = await session.scalar(select(Sku).join(Product).where(
            Sku.id == target_id, Sku.in_catalog(), Product.deleted_at.is_(None)))
    key = (row.manual_fields or {}).get("crm_cover_key") if row else None
    if not key or not re.fullmatch("[0-9a-f]{64}", key) or not _crm_cover_path(key).is_file():
        return Response(status_code=404)
    return FileResponse(_crm_cover_path(key), media_type="image/jpeg", headers={"Cache-Control":"private, no-store"})


@router.post("/crm-covers/{kind}/{target_id}")
async def upload_crm_cover(kind: Literal["products", "skus"], target_id: int, code: str, file: UploadFile, request: Request,
                           user: CurrentUser = Depends(require_permission("product:manage")),
                           session: AsyncSession = Depends(get_db)):
    import secrets
    if not {"file:manage", "file:view", "product:view"} <= set(user.permissions):
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "缺少产品查看或文件权限", 403)
    data = await file.read(10 * 1024 * 1024 + 1)
    if len(data) > 10 * 1024 * 1024:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "图片不得超过 10 MB", 422)
    photo = await run_in_threadpool(_photo_bytes, data)
    if kind == "products":
        row = await svc.lock_product(session, target_id)
        allowed = row and not row.deleted_at and code == (row.jst_style_code or str(row.id))
        if allowed:
            details = await svc.product_display_details(session, [row], available_only=True)
            allowed = details[row.id]["can_add_crm_cover"]
    else:
        locked = await svc.lock_sku_with_product(session, target_id)
        row = locked[0] if locked else None
        allowed = (row and not row.deleted_at and not locked[1].deleted_at and row.jst_bundle_code
                   and row.sku_code == code and not row.source_image_url
                   and not (row.manual_fields or {}).get("crm_cover_key"))
        if allowed:
            from app.modules.file.model import BusinessFile
            allowed = not await session.scalar(select(BusinessFile.id).where(
                BusinessFile.business_type == "sku", BusinessFile.business_id == target_id,
                BusinessFile.category == "sku_display").limit(1))
    if not allowed:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "商品或图片已变更，请刷新后核对", 409)
    key = secrets.token_hex(32)
    path = _crm_cover_path(key)
    path.parent.mkdir(parents=True, exist_ok=True)
    await run_in_threadpool(path.write_bytes, photo)
    row.manual_fields = {**(row.manual_fields or {}), "crm_cover_key": key}
    await write_audit(session, operator_id=user.id, action="update", business_type=kind[:-1],
                      business_id=target_id, before={"crm_cover": False}, after={"crm_cover": True},
                      ip=client_ip(request))
    await session.commit()
    return ok({"uploaded": True})


def _send_photo(root, args):
    import json
    import subprocess
    import sys
    from pathlib import Path
    try:
        proc = subprocess.run([sys.executable, "-I", "-B", str(Path(__file__).with_name("jst_photo.py").resolve())],
                              cwd=root, input=json.dumps(args), text=True, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=35,
                              env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "TZ": "Asia/Shanghai"})
        return proc.stdout.strip() if proc.returncode == 0 else "unknown"
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"


@router.post("/skus/{sku_id}/jst-photo")
async def add_jst_photo(sku_id: int, file: UploadFile, request: Request, code: str,
                        user: CurrentUser = Depends(require_permission("product:manage")),
                        session: AsyncSession = Depends(get_db)):
    return await _upload_photo(session, user, request, file, code, sku_id)


@router.post("/products/{product_id}/jst-photo")
async def add_style_photo(product_id: int, file: UploadFile, request: Request, code: str,
                          user: CurrentUser = Depends(require_permission("product:manage")),
                          session: AsyncSession = Depends(get_db)):
    return await _upload_photo(session, user, request, file, code, product_id, style_photo=True)


async def _upload_photo(session, user, request, file, code, target_id, *, style_photo=False):
    import secrets
    from app.core.config import settings
    if not {"file:manage", "file:view", "product:view"} <= set(user.permissions):
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "缺少产品查看或文件权限", 403)
    if not settings.jst_product_sync_enabled:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "聚水潭产品同步未开启", 409)
    data = await file.read(10 * 1024 * 1024 + 1)
    if len(data) > 10 * 1024 * 1024:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "图片不得超过 10 MB", 422)
    photo = await run_in_threadpool(_photo_bytes, data)
    if style_photo:
        product = await svc.lock_product(session, target_id)
        if (not product or product.deleted_at or not code.strip() or product.jst_style_code != code
                or product.jst_style_image_url or (product.manual_fields or {}).get("crm_cover_key")):
            raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "请刷新核对款号和现有主图", 409)
        candidates = (await session.execute(select(Sku).where(
            Sku.product_id == target_id, Sku.available_for_sale(), Sku.jst_id.is_not(None),
            Sku.jst_bundle_code.is_(None), Sku.sku_code.is_not(None)
        ).order_by(Sku.id).with_for_update())).scalars()
        sku = next((s for s in candidates if s.crm_code and s.jst_id and s.sku_code), None)
        if not sku:
            raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "缺少可核对的聚水潭普通商品，无法上传款式主图", 409)
    else:
        locked = await svc.lock_sku_with_product(session, target_id)
        if not locked:
            raise AppError(ErrorCode.NOT_FOUND, "SKU 不存在", 404)
        sku, product = locked
        if (sku.deleted_at or product.deleted_at or sku.sku_code != code or not sku.crm_code or not sku.jst_id
                or sku.jst_bundle_code or not product.jst_style_code or sku.source_image_url):
            raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "仅支持补充聚水潭无图的普通 SKU，请刷新核对", 409)
    key = secrets.token_hex(32)
    path = _photo_path(key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(photo)
    url = f"https://crm.mandla.cn/api/v1/sku-photos/{key}.jpg"
    previous = product.source_image_url if style_photo else sku.source_image_url
    args = dict(code=sku.sku_code, style=product.jst_style_code, identity=str(sku.jst_id), url=url)
    if style_photo:
        args["style_photo"] = True
    status = await run_in_threadpool(_send_photo, settings.jst_product_bridge_root, args)
    if status == "confirmed":
        if style_photo:
            product.jst_style_image_url = url
            product.source_image_url = url
        else:
            sku.source_image_url = url
    elif status in ("blocked", "occupied"):
        path.unlink(missing_ok=True)
    await write_audit(session, operator_id=user.id, action="jst_photo",
                      business_type="product" if style_photo else "sku",
                      business_id=target_id, before={"source_image_url": previous},
                      after={"jst_style_code" if style_photo else "sku_code": code,
                             "result": status, "url": url}, ip=client_ip(request))
    await session.commit()
    if status != "confirmed":
        msg = {"blocked": "商品编码、名称或款式不匹配，请在聚水潭核对",
               "occupied": "聚水潭已有图片，未覆盖，请等待同步"}
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, msg.get(status, "未确认回传结果，请先在聚水潭核对，勿重复提交"), 409)
    return ok({"url": url}, "聚水潭已确认图片")
