"""销售套装的来源组成及按产品查询；按实际组成计算净重。"""
from decimal import Decimal
from .packing_links import PACKING_COLUMNS, overlays

from pydantic import BaseModel, Field, ValidationError, field_validator
from sqlalchemy import or_, select

from app.core.response import page_data, paginate
from app.modules.pricing.service import effective_costs_for_skus, sku_cost_statuses
from app.modules.product.model import Product, Sku, SkuBundleComponent, SkuIdentitySource
from app.modules.product.service import product_display_details, serialize_sku


class _Component(BaseModel):
    src_sku_id: str = Field(min_length=1, max_length=64)
    qty: Decimal = Field(gt=0, max_digits=12, decimal_places=3)

    @field_validator('qty', mode='before')
    @classmethod
    def reject_bool(cls, value):
        if isinstance(value, bool):
            raise ValueError('数量不能是布尔值')
        return value


def normalize_components(raw) -> dict[str, Decimal]:
    rows = raw.get('items')
    if not isinstance(rows, list) or not rows:
        raise ValueError('组合套装缺少组成明细，本页未导入')
    result = {}
    for row in rows:
        try:
            component = _Component.model_validate(row)
        except ValidationError as error:
            raise ValueError('组合套装的组成编码或数量无效，本页未导入') from error
        code = component.src_sku_id.strip()
        if not code or code == str(raw.get('sku_id', '')).strip() or code in result:
            raise ValueError('组合套装存在空白、重复或自身组成，本页未导入')
        result[code] = component.qty
    return result


async def _components_by_bundle(session, bundles: list[Sku], *, resolved=None) -> dict[int, list[dict]]:
    """批量解析套装组成，避免列表逐行查询（N+1）。

    组成编码先按当前 SKU 编码找，再按聚水潭历史别名找；找不到时保留来源编码，
    不虚建商品，也不把已删除的 SKU 链回来。
    """
    if not bundles:
        return {}
    components = (await session.execute(select(
        SkuBundleComponent.bundle_sku_id, SkuBundleComponent.component_code, SkuBundleComponent.quantity,
    ).where(
        SkuBundleComponent.bundle_sku_id.in_([sku.id for sku in bundles])
    ).order_by(SkuBundleComponent.id))).all()
    codes = list({item.component_code for item in components})
    # 包装继承复用已核实身份的子件，避免按 ID 再读一遍全部 SKU。
    fields = PACKING_COLUMNS if resolved is not None else (Sku.id, Sku.sku_code, Sku.product_id, Sku.name, Sku.unit)
    visible = select(*fields).join(Product, Product.id == Sku.product_id).where(
        Sku.in_catalog(), Product.deleted_at.is_(None),
    )
    lookup = {}
    for start in range(0, len(codes), 8000):
        batch = codes[start:start + 8000]
        lookup.update({
            sku.sku_code: sku
            for sku in (await session.execute(visible.where(Sku.sku_code.in_(batch)))).all()
        })
        aliases = (await session.execute(select(SkuIdentitySource.external_code, *fields).join(
            Sku, Sku.id == SkuIdentitySource.sku_id).join(Product, Product.id == Sku.product_id).where(
            SkuIdentitySource.external_code.in_(batch), SkuIdentitySource.system_type == 'JST',
            SkuIdentitySource.shop_id == '*', SkuIdentitySource.match_status.in_(('matched', 'renamed')),
            # 同码同一 SKU 已由上面的唯一编码查询覆盖。异码仍须核查冲突。
            SkuIdentitySource.external_code != Sku.sku_code,
            Sku.in_catalog(), Product.deleted_at.is_(None),
        ))).all()
        for sku in aliases:
            code = sku.external_code
            if code in lookup and lookup[code] is not None and lookup[code].id != sku.id:
                lookup[code] = None  # 身份有歧义时不把它链接到错误商品。
            elif code not in lookup:
                lookup[code] = sku
    if resolved is not None:
        resolved.update((sku.id, sku) for sku in lookup.values() if sku is not None)
    grouped: dict[int, list[dict]] = {}
    for item in components:
        sku = lookup.get(item.component_code)
        grouped.setdefault(item.bundle_sku_id, []).append({
            'code': item.component_code, 'quantity': str(item.quantity),
            'sku_id': sku.id if sku else None, 'product_id': sku.product_id if sku else None,
            'name': sku.name if sku else None, 'unit': sku.unit if sku else None,
        })
    return grouped


async def bundle_auto_price_issue(session, sku: Sku) -> str | None:
    if not sku.jst_bundle_code:
        return None
    components = (await _components_by_bundle(session, [sku])).get(sku.id, [])
    if not components:
        return f"套装 {sku.sku_code} 缺少组成资料，请人工核价"
    missing = [item['code'] for item in components if item['sku_id'] is None]
    if missing:
        return f"套装 {sku.sku_code} 有未匹配子件（{'、'.join(missing)}），请人工核价"
    return None


async def list_related_bundles(session, product_id: int, page: int, page_size: int, *,
                               bundle_id: int | None = None, can_read_cost: bool = False):
    own_codes = select(Sku.sku_code).where(Sku.product_id == product_id, Sku.in_catalog())
    own_aliases = select(SkuIdentitySource.external_code).join(Sku, Sku.id == SkuIdentitySource.sku_id).where(
        Sku.product_id == product_id, Sku.in_catalog(),
        SkuIdentitySource.system_type == 'JST', SkuIdentitySource.shop_id == '*',
        SkuIdentitySource.match_status.in_(('matched', 'renamed')),
    )
    related = select(SkuBundleComponent.bundle_sku_id).where(or_(
        SkuBundleComponent.component_code.in_(own_codes),
        SkuBundleComponent.component_code.in_(own_aliases),
    ))
    stmt = select(Sku).join(Product, Product.id == Sku.product_id).where(
        Sku.jst_bundle_code.is_not(None), Sku.in_catalog(), Product.deleted_at.is_(None),
        or_(Sku.product_id == product_id, Sku.id.in_(related)),
    ).order_by(Sku.id)
    if bundle_id is not None:
        stmt = stmt.where(Sku.id == bundle_id)
    bundles, total = await paginate(session, stmt, page, page_size)
    if not bundles:
        return page_data([], total, page, page_size)
    grouped = await _components_by_bundle(session, bundles)
    packing = await overlays(session, bundles, grouped)
    ids = [sku.id for sku in bundles]
    prices = await effective_costs_for_skus(session, ids)
    price_states = await sku_cost_statuses(session, ids)
    owners = dict((await session.execute(select(Product.id, Product.name).where(
        Product.id.in_({sku.product_id for sku in bundles})
    ))).all())
    items = []
    for sku in bundles:
        price_state = price_states[sku.id]['state']
        price = prices.get(sku.id) if price_state not in ('conflict', 'invalid') else None
        items.append({
            **serialize_sku(sku, product_name=owners.get(sku.product_id)),
            **packing[sku.id],
            'components': grouped.get(sku.id, []),
            'sale_price': price.sale_price if price is not None else None,
            'factory_cost': price.factory_cost if price is not None and can_read_cost else None,
            'price_issue': price_state if price_state in ('conflict', 'invalid') else None,
        })
    return page_data(items, total, page, page_size)


async def get_bundle(session, bundle_id: int):
    """套装详情独立页用：按套装 SKU id 取单条，并带上完整组成。

    只认 `jst_bundle_code` 非空的 SKU，避免把普通商品当成套装详情打开。
    """
    bundle = await session.scalar(select(Sku).join(Product, Product.id == Sku.product_id).where(
        Sku.id == bundle_id,
        Sku.jst_bundle_code.is_not(None),
        Sku.in_catalog(),
        Product.deleted_at.is_(None),
    ))
    if bundle is None:
        return None
    grouped = await _components_by_bundle(session, [bundle])
    product = await session.get(Product, bundle.product_id)
    display = {}
    if product:
        display = (await product_display_details(session, [product])).get(product.id, {})
    product_name = display.get('display_name') or (product.name if product else None)
    components = grouped.get(bundle.id, [])
    return {
        **serialize_sku(bundle, product_name=product_name),
        **(await overlays(session, [bundle], grouped))[bundle.id],
        'components': components,
        'component_count': len(components),
    }


async def list_bundles(
    session,
    *,
    keyword: str | None = None,
    status: str | None = None,
    page: int = 1,
    page_size: int = 20,
):
    """产品中心「组合套装」页签的全局列表。

    这里按套装 SKU 列出，而不是按所属产品列出：一个套装可能包含多个产品，
    挂在任意一个产品下都会让其它参与产品找不到它。
    """
    stmt = select(Sku).join(Product, Product.id == Sku.product_id).where(
        Sku.jst_bundle_code.is_not(None),
        Sku.in_catalog(),
        Product.deleted_at.is_(None),
    )
    if status:
        stmt = stmt.where(Sku.available_for_sale() if status == "active" else Sku.status == status)
    if keyword and keyword.strip():
        like = f'%{keyword.strip()}%'
        matched_component = select(SkuBundleComponent.id).where(
            SkuBundleComponent.bundle_sku_id == Sku.id,
            SkuBundleComponent.component_code.ilike(like),
        ).exists()
        stmt = stmt.where(or_(
            Sku.name.ilike(like),
            Sku.sku_code.ilike(like),
            Sku.jst_bundle_code.ilike(like),
            Product.name.ilike(like),
            matched_component,
        ))
    stmt = stmt.order_by(Sku.id.desc())
    bundles, total = await paginate(session, stmt, page, page_size)
    if not bundles:
        return page_data([], total, page, page_size)
    grouped = await _components_by_bundle(session, bundles)
    packing = await overlays(session, bundles, grouped)
    products = list((await session.scalars(select(Product).where(
        Product.id.in_({sku.product_id for sku in bundles})
    ))).all())
    display_by_product = await product_display_details(session, products)
    product_names = {
        product.id: display_by_product.get(product.id, {}).get('display_name') or product.name
        for product in products
    }
    return page_data([
        {
            **serialize_sku(sku, product_name=product_names.get(sku.product_id)),
            # 列表显示组成数量，详情侧栏用完整 components。
            **packing[sku.id],
            'components': grouped.get(sku.id, []),
            'component_count': len(grouped.get(sku.id, [])),
        }
        for sku in bundles
    ], total, page, page_size)
