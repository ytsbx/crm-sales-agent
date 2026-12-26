"""先按待完善条件定位商品，仅给当前页装配完整展示资料。"""
from collections import namedtuple

from sqlalchemy import false, func, or_, select

from app.core.timebase import today_business
from app.modules.pricing.model import ProductCost
from . import packing_links as packing, sku_sheet
from .model import Sku, SkuWarehouseStock
from .stocks import WAREHOUSES

_PackingRow = namedtuple("_PackingRow", [col.key for col in packing.PACKING_COLUMNS])


async def sku_photo_files(session, ids, user, *, include_real=False):
    """批量取每个商品最新的展示图、实拍图。实拍图仅用于预览，不改变缺图筛选。"""
    display, real = {}, {}
    if not ids or "file:view" not in user.permissions:
        return display, real
    from app.modules.file.model import BusinessFile, FileRecord
    categories = ("sku_display", "real_photo") if include_real else ("sku_display",)
    stmt = (select(BusinessFile.business_id, FileRecord.id, BusinessFile.category)
        .join(FileRecord, FileRecord.id == BusinessFile.file_id)
        .where(BusinessFile.business_type == "sku", BusinessFile.category.in_(categories),
               BusinessFile.business_id.in_(ids),
               FileRecord.mime_type.in_(("image/jpeg", "image/png", "image/webp", "image/gif")))
        .order_by(BusinessFile.id))
    for sku_id, file_id, category in await session.execute(stmt):
        target = display if category == "sku_display" else real
        target[sku_id] = file_id
    return display, real


def _direct_match(selected):
    conditions = []
    if selected & {"cost", "sale_price"}:
        # 与 effective_costs_for_skus 一致。无生效价格行，或最新行中任一选定价格为空。
        today = today_business()
        ranked = select(
            ProductCost.sku_id, ProductCost.factory_cost, ProductCost.sale_price,
            func.row_number().over(partition_by=ProductCost.sku_id,
                                   order_by=(ProductCost.effective_from.desc(), ProductCost.id.desc())).label("rn"),
        ).where(ProductCost.stopped_at.is_(None), ProductCost.effective_from <= today,
                or_(ProductCost.effective_to.is_(None), ProductCost.effective_to >= today)).subquery()
        priced = select(ranked.c.sku_id).where(ranked.c.rn == 1)
        if "cost" in selected:
            priced = priced.where(ranked.c.factory_cost.is_not(None))
        if "sale_price" in selected:
            priced = priced.where(ranked.c.sale_price.is_not(None))
        conditions.append(~Sku.id.in_(priced))
    if "stock" in selected:
        # 只合计已知的指定仓实物库存。两仓都无数据时不判为库存不足。
        stock = SkuWarehouseStock
        conditions.append(Sku.id.in_(select(stock.sku_id).where(stock.warehouse_code.in_(WAREHOUSES))
                                     .group_by(stock.sku_id).having(func.sum(stock.qty) <= 0)))
    if "gross" in selected:
        conditions.append(or_(Sku.unit_gross_weight.is_(None), Sku.unit_gross_weight == 0))
    return or_(false(), *conditions)


async def _dynamic_matches(session, ids, selected, user):
    """图片与箱规涉及组合继承、手工清空与查看权限，沿用展示时的计算。"""
    check_packing = bool(selected - {"image"})
    fields = packing.PACKING_COLUMNS if check_packing else (
        Sku.id, Sku.jst_bundle_code, Sku.source_image_url, Sku.manual_fields,
    )
    records = await session.execute(select(*fields).where(Sku.id.in_(ids)))
    rows = [_PackingRow._make(r) for r in records] if check_packing else records.all()
    photos, _ = await sku_photo_files(session, ids, user) if "image" in selected else ({}, {})
    main_items = {}
    if check_packing:
        extra = await packing.overlays(session, rows, main_items=main_items)
    else:
        # 只有无图组合需要继续查主件，单品不必读取装箱数据。
        bundles = [r for r in rows if r.jst_bundle_code and not r.source_image_url]
        if bundles:
            from .bundles import _components_by_bundle
            lookup = {}
            grouped = await _components_by_bundle(session, bundles, resolved=lookup)
            main_items = {key: packing.image_main(parts, lookup) for key, parts in grouped.items()}
    matches = set()
    for row in rows:
        if "image" in selected:
            main = main_items.get(row.id)
            cover = "file:view" in user.permissions and (row.manual_fields or {}).get("crm_cover_key")
            if not (row.source_image_url or photos.get(row.id) or cover or (main and main.source_image_url)):
                matches.add(row.id)
                continue
        if check_packing:
            item = {**row._asdict(), **extra[row.id]}
            if "abnormal" in selected:
                item["packing_warnings"] = packing.warnings(item)
            if selected.intersection(sku_sheet.packaging_issues(item)):
                matches.add(row.id)
    return matches


async def issue_page(session, stmt, selected, user, page, page_size):
    direct = _direct_match(selected)
    dynamic = selected - {"cost", "sale_price", "stock", "gross"}
    if not dynamic:
        return stmt.where(direct), None
    if selected == dynamic and "abnormal" not in selected:
        # 自动继承只能补缺，原值已齐的商品无需再取组件、图片和装箱资料。
        fields = {k for issue in selected for k in sku_sheet.PACKING_ISSUES.get(issue, ())}
        possible = [func.coalesce(getattr(Sku, key), 0) == 0 for key in sorted(fields)]
        if "image" in selected:
            possible.append(func.coalesce(Sku.source_image_url, "") == "")
        stmt = stmt.where(or_(*possible))
    # 排序只做一次，按批核对继承关系，避免反复 OFFSET 和保留全部商品详情。
    indexed = (await session.execute(stmt.with_only_columns(Sku.id, direct))).all()
    matches = []
    start = (page - 1) * page_size
    total = 0
    # 只读包装字段后，一批可覆盖常用目录。更大目录继续分批，限制 IN 参数和内存。
    batch_size = 6000
    for pos in range(0, len(indexed), batch_size):
        batch = indexed[pos:pos + batch_size]
        ids = [sku_id for sku_id, hit in batch if not hit]
        found = await _dynamic_matches(session, ids, dynamic, user) if ids else set()
        for sku_id, hit in batch:
            if hit or sku_id in found:
                if start <= total < start + page_size:
                    matches.append(sku_id)
                total += 1
    return stmt.where(Sku.id.in_(matches)), total
