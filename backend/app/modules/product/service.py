"""产品与 SKU 业务逻辑。"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4
from collections import defaultdict
from os.path import commonprefix
import re

from sqlalchemy import Select, and_, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError, ErrorCode
from app.modules.product.model import Product, Sku, SkuInterest

# 列表筛选用：产品大类 / 款式分类允许筛“还没归类”的产品。
# 字典 code 不会以双下划线开头，用这个哨兵值不会和真实分类冲突。
UNCATEGORIZED_FILTER = "__uncategorized__"


def _filter_categories(stmt, category, style):
    if category == "__pending__":
        stmt = stmt.where(or_(Product.product_category_code.is_(None), Product.style_category_code.is_(None)))
        category = None
    for column, raw in ((Product.product_category_code, category), (Product.style_category_code, style)):
        if not raw:
            continue
        codes = set(raw.split(","))
        condition = column.in_(codes - {UNCATEGORIZED_FILTER})
        if UNCATEGORIZED_FILTER in codes:
            condition = or_(condition, column.is_(None))
        stmt = stmt.where(condition)
    return stmt


def _number(value: Decimal | None) -> Decimal | None:
    """物理量序列化保留 Decimal 原值（float→Decimal 专项批4，B20-07）。"""
    return value


# 产品搜索按「词」拆开，而不是要求用户输入的整串连续出现。
# 例：七巧6 → 七巧 / 6；993343ZYSG-12-mt03 → 993343ZYSG / 12 / mt03。
# 这样中文和编码混着输、少打分隔符时也能命中；每个词都必须在产品名或任一 SKU 上出现。
_KEYWORD_SPLIT_RE = re.compile(
    r"[\s\-_/]+"
    r"|(?<=[\u4e00-\u9fff])(?=[A-Za-z0-9])"
    r"|(?<=[A-Za-z0-9])(?=[\u4e00-\u9fff])"
)


def keyword_terms(keyword: str) -> list[str]:
    return [term for term in _KEYWORD_SPLIT_RE.split(keyword.strip()) if term]


def serialize_product(product: Product, *, sku_count: int = 0) -> dict:
    return {
        "id": product.id,
        "name": product.name,
        "short_name": product.short_name,
        "remark": product.remark,
        "jst_style_code": product.jst_style_code,
        "product_category_code": product.product_category_code,
        "style_category_code": product.style_category_code,
        "source_image_url": product.source_image_url,
        "jst_style_image_url": product.jst_style_image_url,
        "manual_fields": product.manual_fields or {},
        "description": product.description,
        "knowledge": product.knowledge,
        #: 产品信息卡「归属部门」。只带 id，部门名由前端用部门字典映射，
        #: 部门改名后不用回写历史产品。
        "department_id": product.department_id,
        "status": product.status,
        "sku_count": sku_count,
        "created_at": product.created_at,
        "updated_at": product.updated_at,
    }


async def product_display_details(session: AsyncSession, products: list[Product], *, available_only=False) -> dict[int, dict]:
    """Read-only labels from all visible SKUs; never persist a guessed parent name."""
    if not products:
        return {}
    rows = (await session.execute(select(
        Sku.id, Sku.product_id, Sku.name, Sku.jst_bundle_code, Sku.source_image_url,
        Sku.jst_id, Sku.sku_code, Sku.manual_fields,
    ).where(Sku.product_id.in_([p.id for p in products]),
            Sku.available_for_sale() if available_only else Sku.in_catalog())
      .order_by(Sku.product_id, Sku.id))).all()
    grouped = defaultdict(list)
    for row in rows:
        grouped[row.product_id].append(row)
    result = {}
    for product in products:
        skus = grouped[product.id]
        names = [re.sub(r"\s+", " ", row.name or "").strip() for row in skus]
        names = [name for name in names if name]
        is_bundle = bool(skus) and all(row.jst_bundle_code for row in skus)
        bases = [name.split("+", 1)[0].strip() for name in names] if is_bundle else names
        common = commonprefix(bases).rstrip(" -·,，、/([【（") if bases else ""
        placeholder = bool(product.jst_style_code) and product.name == f"款式 {product.jst_style_code}"
        display_name = product.name
        if placeholder and names:
            if len(set(bases)) == 1 or len(common) >= 4:
                display_name = re.sub(r"[\[\]【】]", " ", common)
                display_name = re.sub(r"\s+", " ", display_name).strip()
            else:
                display_name = "多规格商品"
        summary = ""
        if placeholder and names:
            if display_name == "多规格商品":
                unique_names = list(dict.fromkeys(names))
                summary = "包含：" + "；".join(unique_names[:2])
                if len(unique_names) > 2:
                    summary += f"等，共{len(skus)}种规格"
            elif is_bundle and len(skus) == 1 and "+" in names[0]:
                summary = "搭配：" + names[0].split("+", 1)[1].strip()
            elif len(skus) > 1:
                summary = f"{len(skus)}种配件组合" if is_bundle else f"{len(skus)}种规格，展开查看明细"
        local_cover = (product.manual_fields or {}).get("crm_cover_key")
        result[product.id] = {
            "has_crm_cover": bool(local_cover),
            "can_add_crm_cover": bool(available_only and not local_cover and
                (is_bundle or not product.jst_style_code) and not product.jst_style_image_url
                and (product.jst_style_code or not product.source_image_url)),
            "display_name": display_name, "sku_summary": summary,
            "sku_count": len(skus),
            "can_add_style_photo": bool(available_only and not local_cover and product.jst_style_code
                and not product.jst_style_image_url and any(
                    row.jst_id and not row.jst_bundle_code and row.sku_code
                    and (row.manual_fields or {}).get("crm_code", row.sku_code) for row in skus
                )),
            "source_image_url": (product.jst_style_image_url if available_only and product.jst_style_code
                                 else product.source_image_url or next((row.source_image_url for row in skus if row.source_image_url), None)),
        }
    if available_only:
        await _bundle_previews(session, grouped, result)
    return result


async def _bundle_previews(session, grouped, result):
    """只给产品列表提供预览，保留款式与组合各自的原图及上传规则。"""
    from .bundles import _components_by_bundle
    from .packing_links import image_main
    pending = []
    for pid, rows in grouped.items():
        info = result[pid]
        if info["has_crm_cover"] or info["source_image_url"] or not all(r.jst_bundle_code for r in rows):
            continue
        # 使用稳定 SKU 顺序，同产品多图时只作代表图。
        for row in rows:
            if row.source_image_url:
                info["preview_url"] = row.source_image_url
            elif (row.manual_fields or {}).get("crm_cover_key"):
                info["preview_sku_id"] = row.id
            else:
                continue
            info["preview_origin"] = "组合图"
            break
        else:
            pending.extend(rows)
    if not pending:
        return
    components = await _components_by_bundle(session, pending)
    ids = {part["sku_id"] for parts in components.values() for part in parts if part["sku_id"]}
    if not ids:
        return
    lookup = {s.id: s for s in (await session.scalars(select(Sku).where(Sku.id.in_(ids)))).all()}
    for row in pending:
        info = result[row.product_id]
        if "preview_url" in info:
            continue
        main = image_main(components.get(row.id, []), lookup)
        if main and main.source_image_url:
            info.update(preview_url=main.source_image_url, preview_origin="主品图")


def choice_image_columns():
    return Product.manual_fields["jst_style_image_url"].as_string(), Product.source_image_url


def reference_images(style, product):
    return list(dict.fromkeys(url.strip() for url in (style, product) if isinstance(url, str) and url.strip()))


def serialize_sku(sku: Sku, *, product_name: str | None = None) -> dict:
    return {
        "id": sku.id,
        "product_id": sku.product_id,
        "product_name": product_name,
        "sku_code": sku.sku_code,
        "crm_code": sku.crm_code,
        "jst_id": sku.jst_id,
        "jst_bundle_code": sku.jst_bundle_code,
        "source_image_url": sku.source_image_url,
        "manual_fields": sku.manual_fields or {},
        "name": sku.name,
        "specification": sku.specification,
        "jst_remark": sku.jst_remark,
        "color": sku.color,
        "material": sku.material,
        "length": _number(sku.length),
        "width": _number(sku.width),
        "height": _number(sku.height),
        "weight": _number(sku.weight),
        "carton_qty": sku.carton_qty,
        "carton_volume": _number(sku.carton_volume),
        "bulk_length": sku.bulk_length,
        "bulk_width": sku.bulk_width,
        "bulk_height": sku.bulk_height,
        "bulk_gross_weight": sku.bulk_gross_weight,
        "express_length": sku.express_length,
        "express_width": sku.express_width,
        "express_height": sku.express_height,
        "express_gross_weight": sku.express_gross_weight,
        "unit_package_volume": sku.unit_package_volume,
        "carton_length": sku.carton_length,
        "carton_width": sku.carton_width,
        "carton_height": sku.carton_height,
        "carton_weight": sku.carton_weight,
        "outer_carton_code": sku.outer_carton_code,
        "moq": sku.moq,
        "package_type": sku.package_type,
        "unit": sku.unit,
        # ==== 产品信息卡 · 销售版（2026-12-12）====
        "unit_gross_weight": _number(sku.unit_gross_weight),
        "unit_net_weight": _number(sku.unit_net_weight),
        "material_attributes": sku.material_attributes,
        "standard_package": sku.standard_package,
        "lead_time_days": sku.lead_time_days,
        "unit_cost": _number(sku.unit_cost),
        "selling_point_1": sku.selling_point_1,
        "selling_point_2": sku.selling_point_2,
        "selling_point_3": sku.selling_point_3,
        "usage_scenario": sku.usage_scenario,
        "competitor_diff": sku.competitor_diff,
        "reviewer": sku.reviewer,
        "status": sku.status,
        "jst_enabled": sku.jst_enabled,
        "created_at": sku.created_at,
    }


def build_product_stmt(
    keyword: str | None = None,
    status: str | None = None,
    exclude_bundles: bool = False,
    available_only: bool = False,
    product_category: str | None = None,
    style_category: str | None = None,
) -> Select:
    # Preserve locally created empty products and styles with any remaining variant.
    missing = select(Sku.id).where(Sku.product_id == Product.id, Sku.deleted_at.is_(None),
                                   Sku.status == "jst_missing").exists()
    visible = select(Sku.id).where(Sku.product_id == Product.id, Sku.in_catalog()).exists()
    stmt = select(Product).where(Product.deleted_at.is_(None), ~missing | visible)
    if available_only:
        has_skus = select(Sku.id).where(Sku.product_id == Product.id).exists()
        for_sale = select(Sku.id).where(Sku.product_id == Product.id, Sku.available_for_sale()).exists()
        stmt = stmt.where(~has_skus | for_sale)
    if exclude_bundles:
        # 只有套装 SKU 的“产品”是聚水潭套装的承载行，不是可单独维护的产品。
        # 产品中心把它从“产品”页签移走，改在“组合套装”页签按套装 SKU 展示；
        # 仍保留给其它调用方（默认不排除），避免影响历史接口口径。
        has_bundle = select(Sku.id).where(
            Sku.product_id == Product.id,
            Sku.in_catalog(),
            Sku.jst_bundle_code.is_not(None),
        ).exists()
        has_normal = select(Sku.id).where(
            Sku.product_id == Product.id,
            Sku.in_catalog(),
            Sku.jst_bundle_code.is_(None),
        ).exists()
        stmt = stmt.where(or_(~has_bundle, has_normal))
    if keyword:
        # 每个词都要命中：产品名，或该产品下**同一个 SKU** 的编码/名称。
        #
        # 为什么拆词：主人在产品列表里输「七巧65」找不到「七巧浴桶…70*65」，
        # 因为库里的名字不是连续包含「七巧65」。拆成 七巧 / 65 后两边都能命中。
        #
        # ⚠️ 必须用 `exists` 子查询，**不能 join skus**：
        # 一个产品下有 N 个 SKU 时 join 会把产品行复制 N 份，
        # 于是"共几条"的分页总数和列表内容都会不对（同一个产品出现多次）。
        # `exists` 只判断"有没有匹配的 SKU"，不改变行数。
        #
        # 软删的 SKU 不算（`deleted_at is null`）：它已经不在 SKU 列表里了，
        # 拿它把产品搜出来会让人以为那个 SKU 还在。
        # 2026-12-08 主人：显示层 80#→80号、#70→70号，搜索也要认「号」打法。
        # 拆词会把「70号」拆成 70 / 号 两截，逐词还原救不回来；所以整词先做
        # 双向还原（80号→80#、70号→#70）生成变体，每个变体各自拆词命中，再 OR。
        branches = []
        for variant in {keyword}:
            terms = keyword.split() or keyword_terms(variant)
            if not terms:
                continue
            product_conditions = []
            sku_conditions = []
            for term in terms:
                if re.search(r"\d+号", term):
                    seg_variants = {term, re.sub(r"(\d+)号", r"\1#", term), re.sub(r"(\d+)号", r"#\1", term)}
                    product_conditions.append(or_(*[Product.name.ilike(f"%{v}%") for v in seg_variants]))
                    sku_conditions.append(or_(*[or_(Sku.sku_code.ilike(f"%{v}%"), Sku.name.ilike(f"%{v}%")) for v in seg_variants]))
                else:
                    for sub in keyword_terms(term):
                        like = f"%{sub}%"
                        product_conditions.append(Product.name.ilike(like))
                        sku_conditions.append(or_(Sku.sku_code.ilike(like), Sku.name.ilike(like)))
            matched_sku = (
                select(Sku.id)
                .where(
                    Sku.product_id == Product.id,
                    Sku.available_for_sale() if available_only else Sku.in_catalog(),
                    *sku_conditions,
                )
                .exists()
            )
            branches.append(or_(and_(*product_conditions), matched_sku))
        if branches:
            stmt = stmt.where(or_(*branches))
    if status:
        stmt = stmt.where(Product.status == status)
    stmt = _filter_categories(stmt, product_category, style_category)
    return stmt.order_by(Product.id.desc())


INTEREST_WINDOW = timedelta(days=30)


async def record_interest(session, sku_id, employee_id):
    # Serialize concurrent visits to this SKU before checking the rolling cooldown.
    found = await session.scalar(select(Sku.id).join(Product).where(
        Sku.id == sku_id, Sku.available_for_sale(), Product.deleted_at.is_(None),
    ).with_for_update(of=Sku))
    if not found:
        raise AppError(ErrorCode.NOT_FOUND, "商品已下架或不存在", 404)
    now = datetime.now(UTC)
    recent = await session.scalar(select(SkuInterest.sku_id).where(
        SkuInterest.sku_id == sku_id, SkuInterest.employee_id == employee_id,
        SkuInterest.seen_at > now - timedelta(minutes=10),
    ).limit(1))
    if not recent:
        await session.execute(delete(SkuInterest).where(SkuInterest.seen_at < now - INTEREST_WINDOW))
        session.add(SkuInterest(sku_id=sku_id, employee_id=employee_id, seen_at=now))
    await session.commit()


def build_sku_overview_stmt(
    keyword: str | None = None,
    status: str | None = "active",
    product_category: str | None = None,
    style_category: str | None = None,
    sku_type: str | None = None,
    sort: str = "series",
) -> Select:
    """产品中心首页的 SKU 平铺查询。

    首页按 SKU 一行，不再按产品折叠。关键词拆词后，每个词都必须在
    产品名、款号、SKU 编码、SKU 名称或规格里出现；这样「七巧65」能同时
    命中产品名里的「七巧」和规格里的「65」。
    """
    stmt = (
        select(Sku, Product)
        .join(Product, Product.id == Sku.product_id)
        .where(Sku.in_catalog(), Product.deleted_at.is_(None))
    )
    if keyword:
        # 2026-12-08 主人：显示层 80#→80号，搜索认「号」。按空格分段（保留跨字段
        # AND 语义），段内整串做 # 双向还原变体；不拆 80/号 两截，避免「80」落在
        # SKU、「号」落在产品名「大号」这种分散误命中。
        for segment in keyword.split():
            if re.search(r"\d+号", segment):
                seg_variants = {segment, re.sub(r"(\d+)号", r"\1#", segment), re.sub(r"(\d+)号", r"#\1", segment)}
                stmt = stmt.where(or_(*[
                    or_(
                        Product.name.ilike(f"%{v}%"),
                        Product.jst_style_code.ilike(f"%{v}%"),
                        Sku.sku_code.ilike(f"%{v}%"),
                        Sku.name.ilike(f"%{v}%"),
                        Sku.specification.ilike(f"%{v}%"),
                    )
                    for v in seg_variants
                ]))
            else:
                for term in keyword_terms(segment):
                    like = f"%{term}%"
                    stmt = stmt.where(or_(
                        Product.name.ilike(like),
                        Product.jst_style_code.ilike(like),
                        Sku.sku_code.ilike(like),
                        Sku.name.ilike(like),
                        Sku.specification.ilike(like),
                    ))
    if status in ("standby", "jst_disabled"):
        stmt = stmt.where(Sku.jst_enabled == (0 if status == "standby" else -1))
    elif status == "local_disabled":
        stmt = stmt.where(Sku.status == "disabled", (Sku.jst_enabled.is_(None) | (Sku.jst_enabled == 1)))
    elif status == "active":
        stmt = stmt.where(Sku.available_for_sale())
    elif status and status != "all":
        stmt = stmt.where(Sku.status == status)
    if sku_type == "single":
        stmt = stmt.where(Sku.jst_bundle_code.is_(None))
    elif sku_type == "bundle":
        stmt = stmt.where(Sku.jst_bundle_code.is_not(None))
    stmt = _filter_categories(stmt, product_category, style_category)
    if sort == "code":
        stmt = stmt.order_by(Sku.sku_code.asc(), Sku.id.asc())
    elif sort == "newest":
        stmt = stmt.order_by(Sku.id.desc())
    else:
        if sort == "recommended":
            popularity = select(SkuInterest.sku_id, func.count().label("hits")).where(
                SkuInterest.seen_at >= datetime.now(UTC) - INTEREST_WINDOW
            ).group_by(SkuInterest.sku_id).subquery()
            stmt = stmt.outerjoin(popularity, popularity.c.sku_id == Sku.id).order_by(
                popularity.c.hits.desc().nulls_last())
        # 聚水潭的首页是按款排列的：同一款号的 SKU 挨在一起；没有款号的排最后。
        stmt = stmt.order_by(
            Product.jst_style_code.asc().nulls_last(),
            Product.id.asc(),
            Sku.id.asc(),
        )
    return stmt


async def get_product_or_404(session: AsyncSession, product_id: int) -> Product:
    product = await session.get(Product, product_id)
    if product is None or product.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "产品不存在", 404)
    return product


async def get_sku_or_404(session: AsyncSession, sku_id: int) -> Sku:
    sku = await session.get(Sku, sku_id)
    if sku is None or sku.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "SKU 不存在", 404)
    return sku


async def resolve_new_sku_code(session: AsyncSession, provided: str | None) -> str:
    """编码可不填；只在新建时分配，已存在/已删除的编码都不复用。"""
    code = (provided or "").strip()
    if code:
        await ensure_sku_code_unique(session, code)
        return code
    for _ in range(5):
        code = "SKU-" + uuid4().hex.upper()
        existing = (await session.execute(select(Sku.id).where(Sku.sku_code == code))).first()
        if existing is None:
            return code
    raise AppError(ErrorCode.DUPLICATE, "自动编码暂时无法分配，请重试", 409)


async def ensure_sku_code_unique(
    session: AsyncSession, sku_code: str, exclude_id: int | None = None
) -> None:
    stmt = select(Sku.id).where(Sku.sku_code == sku_code)
    if exclude_id is not None:
        stmt = stmt.where(Sku.id != exclude_id)
    if (await session.execute(stmt)).first():
        raise AppError(ErrorCode.DUPLICATE, f"SKU 编码 {sku_code} 已存在", 409)


async def lock_product(session: AsyncSession, product_id: int) -> Product | None:
    """按**统一锁序**取产品行锁（「先产品、后 SKU」里的第一步）。返回 None 表示不存在。

    为什么所有涉及产品的入口都得先走这里：产品删除、产品恢复、SKU 恢复、新增 SKU
    这四件事都要"先看产品还在不在、再动它名下的 SKU"。恢复产品是
    「锁产品 → 扫它名下的 SKU」，如果哪一处反过来「先锁 SKU 再拿产品锁」，
    两边同时进行时就会互相等待 —— 典型的死锁。锁序只有一处，就不容易走反。

    `populate_existing=True` 不能少：本项目会话是 `expire_on_commit=False`，
    SQLAlchemy 默认**不用查询结果覆盖已加载对象**的属性。调用方若在同一个会话里
    先读过这个产品，少了它拿回来的就是内存里的旧值（`deleted_at` 还是删之前的），
    行锁等于白加 —— 并发下的表现就是"时对时错"。
    """
    return (
        await session.execute(
            select(Product)
            .where(Product.id == product_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalars().first()


async def lock_sku_with_product(
    session: AsyncSession, sku_id: int
) -> tuple[Sku, Product] | None:
    """按统一的「产品 → SKU」顺序锁住 SKU 及其所属产品。

    SKU 的状态/删除写入口必须和产品级联删除、恢复保持同一锁序；只锁 SKU
    会让产品删除（先产品后 SKU）产生循环等待，并允许 SKU 在产品已被删除时
    被并发改回有效。
    """
    product_id = (
        await session.execute(select(Sku.product_id).where(Sku.id == sku_id))
    ).scalar_one_or_none()
    if product_id is None:
        return None
    product = await lock_product(session, int(product_id))
    if product is None:
        return None
    sku = (
        await session.execute(
            select(Sku)
            .where(Sku.id == sku_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if sku is None:
        return None
    return sku, product


async def delete_product(session: AsyncSession, product: Product) -> list[Sku]:
    """软删产品，并连同它名下还没删的 SKU 一起软删。**返回这些被连坐删掉的 SKU**。

    ⚠️ 调用方必须先 `lock_product`。这里扫 SKU 时也带行锁，理由同
    `recycle.service.restore_product`：不加锁的话"正在删产品"与"同时恢复某个 SKU"
    会各看各的旧世界，收尾时留下一个挂在已删产品下的有效 SKU。

    为什么要把"被删掉的那些 SKU"交出去：**这些 SKU 各自也需要一条删除留痕**
    （由调用方写，见 `product.router.delete_product`）。从前只写产品那一条，
    回收站要判断"某条 SKU 是不是被这次删产品带走的"，只能拿产品留痕的时间去和
    SKU 自己的删除时间比谁近 —— 那会张冠李戴（回收站复审 RB07：一条一个月前
    就删掉的 SKU，被算到今天删产品的人头上）。
    """
    product.deleted_at = datetime.now(UTC)
    # 产品下的 SKU 一并软删除，避免出现挂在不存在的产品上的孤儿 SKU
    skus = (
        await session.execute(
            select(Sku)
            .where(Sku.product_id == product.id, Sku.deleted_at.is_(None))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    now = datetime.now(UTC)
    for sku in skus:
        sku.deleted_at = now
    return list(skus)


# ---------------------------------------------------------------- SKU 可用状态

#: 「允许新业务」的状态白名单。**只有 active 能接新业务。**
#:
#: 为什么要有统一判据（issue #7 实测）：停用 SKU 之后，查价仍返回
#: `status=ok` 与有效适用价、还能加进报价、手工建单也成功 ——
#: "停售"这个操作对实际销售完全失效。四处入口各自只判 `deleted_at`、
#: 谁都没看 `status`，所以修的时候必须**接到同一份判据上**，
#: 否则下次新加一个入口又会漏。
SKU_AVAILABLE_STATUSES = ("active",)


async def cleared_code_ids(session: AsyncSession, sku_ids) -> set[int]:
    """从旧单带入新业务时，只过滤已清除编码，不改变原单快照。"""
    ids = {i for i in sku_ids if i is not None}
    if not ids:
        return set()
    rows = (await session.execute(select(Sku).where(Sku.id.in_(ids)))).scalars()
    return {sku.id for sku in rows if not sku.crm_code}


def sku_blocked_reason(sku: Sku) -> str | None:
    """这个 SKU 现在能不能接**新业务**；能则返回 None，不能则返回给用户看的原因。

    只判"能不能接新业务"，**不管历史单据**：已经发出去的报价、已建的订单
    引用的还是它，照常能打开、能看 —— 停用不该让历史记录变成打不开的空白。
    """
    if sku.deleted_at is not None:
        return f"SKU {sku.sku_code} 已删除，不能用于新业务"
    if not sku.crm_code:
        return "商品编码未维护，请重新选择商品"
    if sku.status == "jst_missing":
        return f"聚水潭已查不到商品 {sku.sku_code}，请重新选择商品"
    if sku.jst_enabled not in (None, 1):
        return f"SKU {sku.sku_code} 在聚水潭已停用或备用，不能用于新业务（历史单据不受影响）"
    if (sku.status or "").strip().lower() not in SKU_AVAILABLE_STATUSES:
        return f"SKU {sku.sku_code} 已停用，不能用于新业务（历史单据不受影响）"
    return None


async def require_available_sku(session: AsyncSession, sku_id: int) -> Sku:
    """取 SKU 并校验"允许新业务"。查价 / 加入需求 / 报价 / 手工订单共用这一份。"""
    sku = await session.get(Sku, sku_id)
    if sku is None:
        raise AppError(ErrorCode.NOT_FOUND, f"SKU id={sku_id} 不存在", 404)
    reason = sku_blocked_reason(sku)
    if reason is not None:
        # 409：状态不允许，不是"找不到"。用户要能分清"这个 SKU 没了"
        # 和"这个 SKU 停售了，换个在用型号"。
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, reason, 409)
    return sku


def product_blocked_reason(product: Product | None) -> str | None:
    """所属产品还能不能接新业务；能则 None。判据与 SKU 那条**并列且同源**。"""
    if product is None:
        return "所属产品不存在，不能用于新业务"
    if product.deleted_at is not None:
        return f"产品「{product.name}」已删除，不能用于新业务"
    if (product.status or "").strip().lower() not in SKU_AVAILABLE_STATUSES:
        return f"产品「{product.name}」已停用，不能用于新业务（历史单据不受影响）"
    return None


async def require_sku_for_new_business(session: AsyncSession, sku_id: int) -> Sku:
    """**新业务入口的完整判据**：SKU 可用 **且** 所属产品可用。

    新建手工订单、添加或复制商机商品、复购等入口使用此校验。
    历史报价回看、新版和刷新使用 `require_available_sku`，沿用原业务校验。
    """
    sku = await require_available_sku(session, sku_id)
    product = await session.get(Product, sku.product_id)
    reason = product_blocked_reason(product)
    if reason is not None:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, reason, 409)
    return sku


async def ensure_skus_for_new_business(
    session: AsyncSession, sku_ids: list[int | None]
) -> None:
    """整批判定，**把所有不可用项一次点全**再拒绝。

    为什么不是"遇到第一个就抛"：复制商机 / 订单复购都是"一次写一批"的动作，
    逐个报错会让人改一个跑一次、再撞下一个（一批 20 行要跑 20 遍）。
    判据仍然只有 `require_sku_for_new_business` 一份，这里只负责收集与措辞。
    """
    problems: list[str] = []
    codes: set[int] = set()
    for sku_id in sorted({int(x) for x in sku_ids if x is not None}):
        try:
            await require_sku_for_new_business(session, sku_id)
        except AppError as error:
            problems.append(error.message)
            codes.add(error.code)
    if problems:
        # 整批汇总仍要分清「不存在」和「停用」：前者是找不到（404），
        # 后者是状态不允许（409）。混在一批里时按 404 处理 ——
        # 引用了根本不存在的商品，比"停售了"更需要先纠正数据。
        missing = ErrorCode.NOT_FOUND in codes
        raise AppError(
            ErrorCode.NOT_FOUND if missing else ErrorCode.STATUS_NOT_ALLOWED,
            "以下商品当前不能用于新业务，本次操作已整单取消（没有写入任何数据）："
            + "；".join(problems),
            404 if missing else 409,
        )
