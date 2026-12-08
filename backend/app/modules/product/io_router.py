"""产品与 SKU 的 CSV 导出接口（对齐 03-API §14 §15）。

导入功能已按业务要求下线：产品与 SKU 不再接受 CSV 批量导入，也不再提供
导入模板。这里只保留导出；静态路径必须注册在 `/products/{product_id}`、
`/skus/{sku_id}` 之前，否则会被动态路由抢先匹配。
"""

from fastapi import APIRouter, Depends, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.csvio import csv_bytes
from app.core.database import get_db
from app.core.deps import CurrentUser, require_permission
from app.modules.product import io as io_util
from app.modules.product.model import Product, Sku

router = APIRouter(tags=["Product"])


async def _sku_count_map(session: AsyncSession, product_ids: list[int]) -> dict[int, int]:
    if not product_ids:
        return {}
    stmt = (
        select(Sku.product_id, func.count(Sku.id))
        .where(Sku.product_id.in_(product_ids), Sku.deleted_at.is_(None))
        .group_by(Sku.product_id)
    )
    return {int(pid): int(count) for pid, count in (await session.execute(stmt)).all()}


# ================================================================== 产品

@router.get("/products/export")
async def export_products(
    keyword: str | None = None,
    user: CurrentUser = Depends(require_permission("product:view")),
    session: AsyncSession = Depends(get_db),
):
    return await _export_products(session, keyword=keyword)


@router.post("/products/export")
async def export_products_filtered(
    payload: dict,
    user: CurrentUser = Depends(require_permission("product:view")),
    session: AsyncSession = Depends(get_db),
):
    """按筛选条件导出产品（03-API §14）。"""
    return await _export_products(session, keyword=payload.get("keyword"))


async def _export_products(session: AsyncSession, *, keyword: str | None = None) -> Response:
    stmt = select(Product).where(Product.deleted_at.is_(None))
    if keyword:
        like = f"%{keyword.strip()}%"
        stmt = stmt.where(
            Product.name.ilike(like)
        )
    rows = (await session.execute(stmt.order_by(Product.id.desc()))).scalars().all()
    counts = await _sku_count_map(session, [row.id for row in rows])
    content = csv_bytes(
        [io_util.product_export_row(row, counts.get(row.id, 0)) for row in rows],
        io_util.PRODUCT_EXPORT_HEADERS,
    )
    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename*=UTF-8''products.csv"},
    )


# ================================================================== SKU

@router.get("/skus/export")
async def export_skus(
    keyword: str | None = None,
    product_id: int | None = None,
    _: CurrentUser = Depends(require_permission("product:view")),
    session: AsyncSession = Depends(get_db),
):
    return await _export_skus(session, keyword=keyword, product_id=product_id)


@router.post("/skus/export")
async def export_skus_filtered(
    payload: dict,
    _: CurrentUser = Depends(require_permission("product:view")),
    session: AsyncSession = Depends(get_db),
):
    """按筛选条件导出 SKU（03-API §15）。"""
    return await _export_skus(
        session, keyword=payload.get("keyword"), product_id=payload.get("product_id")
    )


async def _export_skus(
    session: AsyncSession, *, keyword: str | None = None, product_id: int | None = None
) -> Response:
    stmt = select(Sku).where(Sku.deleted_at.is_(None))
    if product_id:
        stmt = stmt.where(Sku.product_id == product_id)
    if keyword:
        like = f"%{keyword.strip()}%"
        stmt = stmt.where(
            Sku.sku_code.ilike(like) | Sku.name.ilike(like) | Sku.specification.ilike(like)
        )
    rows = (await session.execute(stmt.order_by(Sku.id.desc()))).scalars().all()

    product_ids = {row.product_id for row in rows}
    names: dict[int, str] = {}
    if product_ids:
        found = (
            await session.execute(
                select(Product.id, Product.name).where(Product.id.in_(product_ids))
            )
        ).all()
        names = {int(pid): name for pid, name in found}

    content = csv_bytes(
        [io_util.sku_export_row(row, names.get(row.product_id)) for row in rows],
        io_util.SKU_EXPORT_HEADERS,
    )
    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename*=UTF-8''skus.csv"},
    )
