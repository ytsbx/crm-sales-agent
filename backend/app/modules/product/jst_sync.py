"""Import JST-owned code/name/image/status, plus cost_price/sale_price, and placeholder parent names.

只有聚水潭主数据进入这里：商品身份、图片、启用状态和两个价格。
采购/生产/包装/加工四项成本不再从本地维护，也不在这里做任何拆分。
"""
import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import delete, select

from app.core.audit import write_audit
from app.core.config import settings
from app.core.database import SessionLocal
from app.modules.erp.collection import get_or_create_cursor, _claim_cursor, _lock_owned_cursor
from app.modules.notification import service as notification_service
from app.modules.product.field_overrides import (
    display_value,
    field_label,
    has_manual_override,
    json_value,
)
from app.modules.product.model import Product, Sku, SkuIdentitySource, SkuBundleComponent
from app.modules.product.name_changes import (
    notify_pending_field_changes,
    record_field_change,
)
from app.modules.pricing.model import ProductCost
from app.modules.product.service import lock_product, lock_sku_with_product

LOCAL = ZoneInfo('Asia/Shanghai')
FORMAT = '%Y-%m-%d %H:%M:%S'
LEASE = 120


def _image_url(value):
    """Only accept a bare HTTPS picture URL; empty/bad values become None."""
    candidate = str(value or '').strip()
    if not candidate:
        return None
    try:
        url = urlsplit(candidate)
    except ValueError:
        return None
    if url.scheme != 'https' or not url.hostname or url.username or url.password:
        return None
    return candidate


def _image_candidates(*values):
    """Deduplicate usable HTTPS picture URLs while preserving preference order."""
    result = []
    for value in values:
        if isinstance(value, (list, tuple)):
            nested = value
        else:
            nested = [value]
        for raw in nested:
            candidate = _image_url(raw)
            if candidate and candidate not in result:
                result.append(candidate)
    return result


async def check_image_url(url, *, client=None):
    """Return False only when the source definitely says 404/410.

    True/None both mean "keep the URL": 403 is commonly a hotlink rule,
    timeouts/5xx are transient, and a missing HEAD support is not a missing
    image. A 404 from HEAD is confirmed with a ranged GET before rejecting it,
    because some image hosts answer HEAD incorrectly.
    """
    headers = {'User-Agent': 'crm-product-image-check/1.0'}
    owns_client = client is None
    if client is None:
        client = httpx.AsyncClient(timeout=4.0, follow_redirects=True, headers=headers)
    try:
        response = await client.head(url)
        if response.status_code not in (404, 410, 405):
            return True
        request = client.stream('GET', url, headers={**headers, 'Range': 'bytes=0-0'})
        async with request as checked:
            return checked.status_code not in (404, 410)
    except Exception:
        return None
    finally:
        if owns_client:
            await client.aclose()


async def _resolved_image(candidates, checker, *, fallback=None):
    if not candidates:
        return fallback
    if checker is None:
        return candidates[0]
    for url in candidates:
        try:
            verdict = await checker(url)
        except Exception:
            verdict = None
        if verdict is not False:
            return url
    return fallback


def _optional_price(value):
    """聚水潭金额字段 → Decimal 或 None；非法/负数按“未维护”处理，不阻断整页同步。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not amount.is_finite() or amount < 0:
        return None
    return amount.quantize(Decimal("0.0001"))


def _optional_weight(value):
    """聚水潭单重 → Decimal(kg) 或 None；非法/非正/超范围按“未维护”处理，不阻断整页同步。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        weight = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    # 与 skus.weight Numeric(12,3) 对齐：只接受 0.001 ~ 999999999.999，
    # 超过三位小数不静默四舍五入，直接当来源没给。
    if not weight.is_finite() or weight < Decimal('0.001') or weight >= Decimal('1000000000'):
        return None
    quantized = weight.quantize(Decimal('0.001'))
    if weight != quantized:
        return None
    return quantized


def normalize_record(raw, *, kind="sku"):
    """Metadata is for identity/filtering; only approved catalog fields are retained."""
    if type(raw.get('enabled')) is not int or raw['enabled'] not in (-1, 0, 1):
        raise ValueError('聚水潭商品启用状态不完整，本页未导入')
    uid = str(raw.get('autoid' if kind == 'sku' else 'sku_id') or '').strip()
    code = str(raw.get('sku_id') or '').strip()
    name = str(raw.get('name') or '').strip()
    style = str(raw.get('i_id') or code).strip()
    if not uid or len(uid) > 64 or not code or len(code) > 64 or not name or len(name) > 200 or len(style) > 64:
        raise ValueError('聚水潭商品身份、编码或名称不完整，请核对来源数据')
    style_name = raw.get('style_name')
    if style_name is not None and (not isinstance(style_name, str) or not style_name.strip() or len(style_name.strip()) > 200):
        raise ValueError('聚水潭父级名称无效，本页未导入')
    image_candidates = _image_candidates(raw.get('pic_big'), raw.get('pic'))
    image = image_candidates[0] if image_candidates else None
    style_candidates = _image_candidates(raw.get('style_images'), raw.get('style_image'))
    style_image = style_candidates[0] if style_candidates else None
    image_invalid = image is None and bool(raw.get('pic_big') or raw.get('pic'))

    record = {'uid':uid, 'code':code, 'name':name, 'style':style, 'image':image,
              'image_candidates':image_candidates, 'image_invalid':image_invalid,
              'style_image':style_image, 'style_image_candidates':style_candidates,
              'enabled':raw['enabled'], 'style_name':style_name.strip() if style_name else None}
    # 只有上游真的返回了价格字段才写进记录：老的窄接口/测试夹具没有这两列，
    # 不应凭空多出两个 None 键，也不应去碰不存在的 product_costs 表。
    if 'cost_price' in raw:
        record['cost_price'] = _optional_price(raw.get('cost_price'))
    if 'sale_price' in raw:
        record['sale_price'] = _optional_price(raw.get('sale_price'))
    # 市场价/吊牌价：产品信息卡的「建议零售价」来源。
    if 'market_price' in raw:
        record['market_price'] = _optional_price(raw.get('market_price'))
    # 普通 SKU 的商品重量对应单件净重。既有试算仍读取原重量字段。
    if 'weight' in raw:
        record['weight'] = _optional_weight(raw.get('weight'))
        if kind == 'sku' and record['weight'] is not None:
            record['unit_net_weight'] = record['weight']
    if kind == 'sku':
        for source, target, max_length in (
            ('properties_value', 'specification', 200),
            ('color', 'color', 64),
            ('unit', 'unit', 16),
        ):
            raw_value = raw.get(source)
            if isinstance(raw_value, str):
                cleaned = raw_value.strip()
                if cleaned and len(cleaned) <= max_length and '\0' not in cleaned:
                    record[target] = '个' if target == 'unit' and cleaned == '一个' else cleaned
    if 'remark' in raw and (raw['remark'] is None or isinstance(raw['remark'], str)):
        record['jst_remark'] = (raw['remark'] or '').replace('\0', '').strip() or None
    return record


def fill_product_style_name(product, name, *, apply=True):
    """Only replace our generated placeholder; never overwrite a maintained name."""
    if name and product.deleted_at is None and product.name == f"款式 {product.jst_style_code}":
        if apply:
            product.name = name
        return True
    return False


async def _sync_jst_price(session, sku_id, item):
    """把聚水潭两个价格写入当前生效价格行；返回真正变化的价格字段。

    返回值是 [(字段, 旧值, 新值)]。没有当前价格行时只建基线，不算“更新”，
    避免第一次全量同步给每个 SKU 都发一条价格通知。

    - 当天已有价格行：原地更新（同日导入/同步幂等）；
    - 跨天价格变化：封旧行到昨天，插今天的新行，保留可解释的生效区间；
    - 两个字段都为空：不新建行；已有行则关闭到昨天，业务端显示“未维护”。
    """
    today = datetime.now(LOCAL).date()
    stmt = (
        select(ProductCost)
        .where(
            ProductCost.sku_id == sku_id,
            ProductCost.stopped_at.is_(None),
            ProductCost.effective_from <= today,
            (ProductCost.effective_to.is_(None)) | (ProductCost.effective_to >= today),
        )
        .order_by(ProductCost.effective_from.desc(), ProductCost.id.desc())
    )
    rows = list((await session.execute(stmt)).scalars().all())
    if rows and len([row for row in rows if row.effective_from == rows[0].effective_from]) > 1:
        # 同日多版本属于历史歧义，交给价格中心人工处理；同步不擅自挑一条。
        return []
    current = rows[0] if rows else None
    # 字段缺席 = 本次不提供这个价格（保留旧值）；字段存在但为 null = 聚水潭清空了它。
    factory_cost = item['cost_price'] if 'cost_price' in item else (current.factory_cost if current else None)
    sale_price = item['sale_price'] if 'sale_price' in item else (current.sale_price if current else None)
    market_price = item['market_price'] if 'market_price' in item else (current.market_price if current else None)

    def changes():
        if current is None:
            return []
        result = []
        if current.factory_cost != factory_cost:
            result.append(('factory_cost', current.factory_cost, factory_cost))
        if current.sale_price != sale_price:
            result.append(('sale_price', current.sale_price, sale_price))
        if current.market_price != market_price:
            result.append(('market_price', current.market_price, market_price))
        return result

    if current is not None and current.effective_from == today:
        result = changes()
        if result:
            current.factory_cost = factory_cost
            current.sale_price = sale_price
            current.market_price = market_price
            current.cost_complete = factory_cost is not None
            current.remark = current.remark or '聚水潭同步'
        return result

    if (current is not None and current.factory_cost == factory_cost
            and current.sale_price == sale_price and current.market_price == market_price):
        return []
    result = changes()
    if current is not None:
        current.effective_to = today - timedelta(days=1)
    if factory_cost is None and sale_price is None and market_price is None:
        return []
    session.add(ProductCost(
        sku_id=sku_id,
        factory_cost=factory_cost,
        sale_price=sale_price,
        market_price=market_price,
        cost_complete=factory_cost is not None,
        currency='CNY',
        effective_from=today,
        remark='聚水潭同步',
    ))
    return result


async def _bundle_parent_product(session, item, *, current_product_id: int | None = None):
    """找组合装真正该挂的产品，只认聚水潭明确给出的 ``i_id``。

    优先级必须是确定的，不能拿组件反推父产品：

    1. ``i_id`` 命中产品款号：直接挂该产品（组合装自己的款号）；
    2. ``i_id`` 命中普通 SKU 编码：挂该 SKU 的产品（聚水潭主商品编码）；
    3. 都没有：已有套装保留当前产品，新套装才建 ``款式 {i_id}`` 占位产品。

    组件的职责只是算组成，不能决定套装归谁。否则“充气泳池套餐”会被
    挂到“充气泵”下面，产品页的 SKU 数就永远对不上。
    """
    product = await session.scalar(
        select(Product).where(
            Product.jst_style_code == item['style'],
            Product.deleted_at.is_(None),
        )
    )
    if product is not None:
        return product

    parent_sku = await session.scalar(
        select(Sku).where(
            Sku.sku_code == item['style'],
            Sku.deleted_at.is_(None),
            Sku.jst_bundle_code.is_(None),
        )
    )
    if parent_sku is not None:
        return await session.scalar(
            select(Product).where(
                Product.id == parent_sku.product_id,
                Product.deleted_at.is_(None),
            )
        )

    # 存量套装：没有精确目标就保持现状，不重新猜；新套装由调用方建占位产品。
    if current_product_id is not None:
        return await session.scalar(
            select(Product).where(
                Product.id == current_product_id,
                Product.deleted_at.is_(None),
            )
        )
    return None


def _is_placeholder_product(product: Product) -> bool:
    """只允许自动搬走“自动生成的占位产品”，不碰人工维护过名字的产品。"""
    return bool(
        product is not None
        and product.jst_style_code
        and (product.name or '') == f"款式 {product.jst_style_code}"
    )


async def apply_records(session, records, *, kind="sku", image_checker=None):
    """Caller owns transaction. A conflicting page rolls back without advancing its cursor.

    默认行为：聚水潭有值就覆盖 CRM；只有带“人工维护”标记的字段不覆盖，
    改为登记资料待确认。自动覆盖会按产品合并发一条管理员通知。
    """
    if kind not in ('sku', 'bundle'):
        raise ValueError('未知商品同步类型')
    identity_key = 'jst_id' if kind == 'sku' else 'jst_bundle_code'
    counts = {'created': 0, 'updated': 0, 'skipped': 0}
    touched: set[int] = set()
    auto_changes: dict[int, list[dict]] = {}

    def add_auto(product_id: int, entity_type: str, entity_code: str, field: str,
                 old_value, new_value) -> None:
        auto_changes.setdefault(product_id, []).append({
            'entity_type': entity_type,
            'entity_code': entity_code,
            'field_name': field,
            'field_label': field_label(entity_type, field),
            'old_value': json_value(old_value),
            'new_value': json_value(new_value),
        })

    async def add_pending(product_id: int, entity_type: str, entity_id: int, field: str,
                          local_value, external_value) -> bool:
        row, changed = await record_field_change(
            session,
            entity_type=entity_type,
            entity_id=entity_id,
            product_id=product_id,
            field_name=field,
            local_value=local_value,
            external_value=external_value,
        )
        if row is not None:
            touched.add(product_id)
        return changed

    for raw in records:
        item = normalize_record(raw, kind=kind)
        if item is None:
            counts['skipped'] += 1
            continue
        components = None
        if kind == 'bundle':
            from app.modules.product.bundles import normalize_components
            components = normalize_components(raw)
        sku = await session.scalar(select(Sku).where(getattr(Sku, identity_key) == item['uid']))
        collision = await session.scalar(select(Sku).where(Sku.sku_code == item['code']))
        if collision is not None and (sku is None or collision.id != sku.id):
            raise ValueError('商品编码与CRM现有或已删除记录冲突，请人工核对；本页未导入')
        if kind == 'bundle':
            product = await _bundle_parent_product(
                session, item, current_product_id=sku.product_id if sku is not None else None,
            )
        else:
            product = await session.scalar(select(Product).where(Product.jst_style_code == item['style']))
        moved_from = None
        if sku is not None:
            locked = await lock_sku_with_product(session, sku.id)
            sku, parent = locked if locked else (sku, None)
            if sku.deleted_at is not None or parent is None or parent.deleted_at is not None:
                counts['skipped'] += 1
                continue
            if product is None:
                counts['skipped'] += 1
                continue
            if product.id != sku.product_id:
                if kind != 'bundle' or not _is_placeholder_product(parent):
                    raise ValueError('聚水潭商品款式归属发生变化，请人工核对；本页未导入')
                # 组合装从旧的占位产品搬到真实产品：锁目标产品，搬完再把空占位产品软删。
                target = await lock_product(session, product.id)
                if target is None or target.deleted_at is not None:
                    counts['skipped'] += 1
                    continue
                moved_from = parent
                sku.product_id = target.id
                product = target
        elif product is not None:
            product = await lock_product(session, product.id)
            if product is None or product.deleted_at is not None:
                counts['skipped'] += 1
                continue
        product_is_new = product is None
        if product is None:
            product = Product(name=f"款式 {item['style']}", jst_style_code=item['style'],
                              source_image_url=None)
            session.add(product)
            await session.flush()

        if moved_from is not None:
            # 搬完最后一个组合装后，旧占位产品就空了；软删掉，别让它继续出现在产品列表。
            remaining = await session.scalar(
                select(Sku.id).where(
                    Sku.product_id == moved_from.id,
                    Sku.deleted_at.is_(None),
                ).limit(1)
            )
            if remaining is None:
                moved_from.deleted_at = datetime.now(UTC)

        style_name = (item['style_name'] or '').strip() or None
        style_candidates = item['style_image_candidates']
        verified_style_image = product.jst_style_image_url
        if style_candidates and style_candidates[0] != verified_style_image:
            resolved = await _resolved_image(style_candidates, image_checker)
            if resolved:
                product.jst_style_image_url = resolved
        elif not style_candidates and style_name and verified_style_image:
            # 只有实际返回父级记录且没有主图时，才清掉已确认的款式主图。
            product.jst_style_image_url = None

        # ---- 产品通用预览图：保留人工图的待确认逻辑。
        style_image_changed = False
        product_pending = False
        if style_candidates:
            resolved = product.jst_style_image_url
            if resolved in style_candidates and resolved != product.source_image_url:
                if has_manual_override(product, 'source_image_url'):
                    product_pending = await add_pending(
                        product.id, 'product', product.id, 'source_image_url',
                        product.source_image_url, resolved,
                    ) or product_pending
                else:
                    old_image = product.source_image_url
                    product.source_image_url = resolved
                    style_image_changed = True
                    if not product_is_new and old_image is not None:
                        add_auto(product.id, 'product', product.jst_style_code or '',
                                 'source_image_url', old_image, resolved)

        # ---- 产品名称：首次只建基线，不制造历史差异；之后聚水潭改名默认覆盖。
        name_filled = False
        if style_name:
            placeholder_name = f"款式 {product.jst_style_code}"
            if not product.jst_style_name:
                # 第一次建立基线：本地已有业务名就保留，绝不拿首次全量把人工名洗掉。
                product.jst_style_name = style_name
                if product.name == placeholder_name or not (product.name or '').strip():
                    product.name = style_name
                    name_filled = True
            elif product.jst_style_name != style_name:
                product.jst_style_name = style_name
                if product.name == placeholder_name or not (product.name or '').strip():
                    product.name = style_name
                    name_filled = True
                elif product.name != style_name:
                    if has_manual_override(product, 'name'):
                        product_pending = await add_pending(
                            product.id, 'product', product.id, 'name',
                            product.name, style_name,
                        ) or product_pending
                    else:
                        old_name = product.name
                        product.name = style_name
                        name_filled = True
                        if not product_is_new:
                            add_auto(product.id, 'product', product.jst_style_code or '',
                                     'name', old_name, style_name)
            elif product.name == placeholder_name:
                product.name = style_name
                name_filled = True

        is_new = sku is None
        previous_external_name: str | None = None
        if sku is not None:
            previous_source = await session.scalar(
                select(SkuIdentitySource)
                .where(
                    SkuIdentitySource.system_type == 'JST',
                    SkuIdentitySource.shop_id == '*',
                    SkuIdentitySource.sku_id == sku.id,
                )
                .order_by(SkuIdentitySource.id.desc())
                .limit(1)
            )
            previous_external_name = previous_source.external_name if previous_source else None

        sku_pending = False
        previous_code = None
        if sku is None:
            sku = Sku(product_id=product.id, sku_code=item['code'], unit=item.get('unit', ''),
                      color=item.get('color'),
                      weight=item.get('weight'), specification=item.get('specification'),
                      unit_net_weight=item.get('unit_net_weight'),
                      jst_remark=item.get('jst_remark'), **{identity_key: item['uid']})
            session.add(sku)
            applied_code = item['code']
            applied_name = item['name']
            applied_image = item['image']
            if item['image_candidates']:
                applied_image = await _resolved_image(
                    item['image_candidates'], image_checker, fallback=None,
                )
            applied_enabled = item['enabled']
            counts['created'] += 1
        else:
            old_code = sku.sku_code
            previous_code = old_code
            old_name = sku.name or ''
            old_image = sku.source_image_url
            old_enabled = sku.jst_enabled
            old_weight = sku.weight
            old_remark = sku.jst_remark

            # 名称
            applied_name = old_name
            incoming_name = item['name']
            if not old_name.strip():
                applied_name = incoming_name
            elif previous_external_name is None:
                # 第一次见到这个来源名：只建基线，不覆盖已有本地名。
                applied_name = old_name
            elif previous_external_name == incoming_name:
                applied_name = old_name
            elif old_name == incoming_name:
                applied_name = incoming_name
            elif has_manual_override(sku, 'name'):
                sku_pending = await add_pending(
                    product.id, 'sku', sku.id, 'name', old_name, incoming_name,
                ) or sku_pending
                applied_name = old_name
            else:
                applied_name = incoming_name
                add_auto(product.id, 'sku', old_code, 'name', old_name, incoming_name)

            # 编码
            applied_code = old_code
            if old_code != item['code']:
                if has_manual_override(sku, 'sku_code'):
                    sku_pending = await add_pending(
                        product.id, 'sku', sku.id, 'sku_code', old_code, item['code'],
                    ) or sku_pending
                else:
                    applied_code = item['code']
                    add_auto(product.id, 'sku', old_code, 'sku_code', old_code, item['code'])

            # 图片
            applied_image = old_image
            incoming_image = item['image']
            if item['image_candidates']:
                if item['image_candidates'][0] != old_image:
                    incoming_image = await _resolved_image(
                        item['image_candidates'], image_checker, fallback=old_image,
                    )
                else:
                    incoming_image = old_image
            elif old_image is not None:
                incoming_image = old_image
            if incoming_image is None and (item['image_candidates'] or item['image_invalid']):
                item['image_invalid'] = True
            item['image'] = incoming_image
            if incoming_image != old_image:
                if has_manual_override(sku, 'source_image_url'):
                    sku_pending = await add_pending(
                        product.id, 'sku', sku.id, 'source_image_url', old_image, incoming_image,
                    ) or sku_pending
                else:
                    applied_image = incoming_image
                    if old_image is not None:
                        add_auto(product.id, 'sku', old_code, 'source_image_url', old_image, incoming_image)

            # 启停
            applied_enabled = old_enabled
            if old_enabled != item['enabled']:
                if has_manual_override(sku, 'jst_enabled'):
                    sku_pending = await add_pending(
                        product.id, 'sku', sku.id, 'jst_enabled', old_enabled, item['enabled'],
                    ) or sku_pending
                else:
                    applied_enabled = item['enabled']
                    add_auto(product.id, 'sku', old_code, 'jst_enabled', old_enabled, item['enabled'])

            # 商品重量：默认覆盖；人工维护的有效值进入资料待确认。
            if item.get('weight') is not None:
                incoming_weight = item['weight']
                if old_weight is None or old_weight <= 0:
                    sku.weight = incoming_weight
                elif old_weight != incoming_weight:
                    if has_manual_override(sku, 'weight'):
                        sku_pending = await add_pending(
                            product.id, 'sku', sku.id, 'weight', old_weight, incoming_weight,
                        ) or sku_pending
                    else:
                        sku.weight = incoming_weight
                        add_auto(product.id, 'sku', old_code, 'weight', old_weight, incoming_weight)

            # 普通 SKU 的这些字段由聚水潭维护，空值保留上次的有效数据。
            catalog_fields_changed = False
            for field in ('specification', 'color', 'unit', 'unit_net_weight'):
                incoming = item.get(field)
                previous = getattr(sku, field)
                if incoming and incoming != previous:
                    setattr(sku, field, incoming)
                    add_auto(product.id, 'sku', old_code, field, previous, incoming)
                    catalog_fields_changed = True

            if 'jst_remark' in item:
                sku.jst_remark = item['jst_remark']

            changed = (
                old_code, old_name, old_image, old_enabled, old_weight, old_remark
            ) != (
                applied_code, applied_name, applied_image, applied_enabled, sku.weight, sku.jst_remark
            )
            if changed or sku_pending or catalog_fields_changed:
                counts['updated'] += 1

        if item['image_invalid']:
            import logging
            logging.getLogger(__name__).warning('商品图片地址不可用，保留原图片，编码=%s', item['code'])
            item['image'] = sku.source_image_url
        sku.sku_code = applied_code
        sku.name = applied_name
        sku.source_image_url = applied_image
        sku.jst_enabled = applied_enabled
        sku.status = 'active' if applied_enabled == 1 else 'disabled'
        await session.flush()
        if 'cost_price' in item or 'sale_price' in item:
            price_changes = await _sync_jst_price(session, sku.id, item)
            for field, old_value, new_value in price_changes:
                add_auto(product.id, 'sku', sku.sku_code, field, old_value, new_value)
            if price_changes:
                counts['updated'] += 1

        now = datetime.now(UTC)
        if previous_code and previous_code != item['code'] and applied_code == item['code']:
            old = await session.scalar(select(SkuIdentitySource).where(
                SkuIdentitySource.system_type == 'JST', SkuIdentitySource.shop_id == '*',
                SkuIdentitySource.external_code == previous_code))
            if old:
                old.match_status, old.superseded_by_code = 'renamed', item['code']
        source = await session.scalar(select(SkuIdentitySource).where(
            SkuIdentitySource.system_type == 'JST', SkuIdentitySource.shop_id == '*',
            SkuIdentitySource.external_code == item['code']))
        if source is not None and source.sku_id not in (None, sku.id):
            raise ValueError('聚水潭商品来源已绑定其他SKU，请人工核对')
        if source is None:
            source = SkuIdentitySource(system_type='JST', shop_id='*', external_code=item['code'],
                                       first_seen_at=now, last_seen_at=now)
            session.add(source)
        source.sku_id, source.external_name = sku.id, item['name']
        source.match_status, source.match_basis, source.last_seen_at = 'matched', 'external_code', now
        source.source_payload = {'name': item['name']}
        if components is not None:
            previous = dict((await session.execute(select(SkuBundleComponent.component_code, SkuBundleComponent.quantity)
                              .where(SkuBundleComponent.bundle_sku_id == sku.id))).all())
            if previous != components:
                if not is_new:
                    add_auto(product.id, 'sku', sku.sku_code, 'components', previous, components)
                await session.execute(delete(SkuBundleComponent).where(SkuBundleComponent.bundle_sku_id == sku.id))
                for code, qty in components.items():
                    session.add(SkuBundleComponent(bundle_sku_id=sku.id, component_code=code, quantity=qty))
                if not is_new and not sku_pending:
                    counts['updated'] += 1
        if style_image_changed or name_filled or product_pending:
            counts['updated'] += 1

    if touched:
        # 通知失败不能把整页商品同步回滚；待确认记录已落库，下次同步会补发。
        try:
            async with session.begin_nested():
                await notify_pending_field_changes(session, touched)
        except Exception as error:
            import logging
            logging.getLogger(__name__).warning('聚水潭资料待确认通知生成失败：%s', type(error).__name__)
    if auto_changes:
        try:
            async with session.begin_nested():
                await _notify_auto_changes(session, auto_changes)
        except Exception as error:
            import logging
            logging.getLogger(__name__).warning('聚水潭自动覆盖通知生成失败：%s', type(error).__name__)
    return counts


async def _notify_auto_changes(session, changes_by_product: dict[int, list[dict]]) -> int:
    """按产品合并一条“聚水潭已自动覆盖”通知。"""
    if not changes_by_product:
        return 0
    products = {
        row.id: row.name
        for row in (await session.execute(
            select(Product).where(Product.id.in_(changes_by_product.keys()))
        )).scalars().all()
    }
    sent = 0
    for product_id, changes in changes_by_product.items():
        product_name = products.get(product_id) or f"产品 {product_id}"
        labels = []
        for change in changes[:5]:
            prefix = '产品' if change['entity_type'] == 'product' else f"SKU {change['entity_code']}"
            old = display_value(change['entity_type'], change['field_name'], change['old_value'])
            new = display_value(change['entity_type'], change['field_name'], change['new_value'])
            labels.append(f"{prefix} {change['field_label']}「{old}」→「{new}」")
        more = f" 等 {len(changes)} 项" if len(changes) > 5 else ""
        content = (
            f"「{product_name}」聚水潭资料已自动更新：{'；'.join(labels)}{more}。"
        )
        sent += await notification_service.notify_approvers(
            session,
            permission_code="product:manage",
            type_="product_jst_auto_update",
            title="聚水潭资料已自动更新",
            content=content,
            business_type="product_jst_auto_update",
            business_id=product_id,
        )
    return sent


async def _read_catalog(*arguments):
    helper = Path(__file__).with_name('jst_catalog_read.py')
    process = await asyncio.create_subprocess_exec(settings.jst_product_reader_python, str(helper),
        '--bridge-root', settings.jst_product_bridge_root, *arguments, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        env={k:v for k,v in os.environ.items() if k in ('PATH','LANG','LC_ALL','TZ')})
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=45)
    except BaseException:
        if process.returncode is None:
            process.kill()
        await process.wait()
        raise
    if process.returncode or len(stdout) > 2_000_000:
        raise ValueError('聚水潭商品读取失败，请查看同步状态后重试')
    return json.loads(stdout)


async def read_style_names(style_ids):
    data = await _read_catalog('--style-ids', ','.join(style_ids))
    names = data.get('style_names')
    if not isinstance(names, dict) or any(code not in style_ids or not isinstance(name, str) or not name.strip() or len(name) > 200 for code, name in names.items()):
        raise ValueError('聚水潭父级名称返回不完整')
    return names


async def read_page(begin, end, page, *, kind="sku"):
    data = await _read_catalog('--begin', begin, '--end', end, '--page', str(page), '--kind', kind)
    if (data.get('page') != page or type(data.get('has_next')) is not bool
            or not isinstance(data.get('records'), list) or len(data['records']) > 100
            or (data['has_next'] and not data['records'])):
        raise ValueError('聚水潭商品分页返回不完整，本次未推进同步进度')
    return data


async def run_sync(*, sessions=SessionLocal, reader=None, max_pages=20, now=None, kind="sku",
                   image_checker=check_image_url):
    """No database connection is held while the external request runs. Lease fences old workers."""
    if kind not in ('sku', 'bundle'):
        raise ValueError('未知商品同步类型')
    if reader is None:
        async def reader(begin, end, page):
            return await read_page(begin, end, page, kind=kind)
    clock = now or datetime.now(LOCAL)
    if clock.tzinfo is None:
        clock = clock.replace(tzinfo=LOCAL)
    until = clock.astimezone(LOCAL).replace(tzinfo=None) - timedelta(seconds=30)
    totals = {'created':0, 'updated':0, 'skipped':0, 'pages':0}
    async with sessions() as session:
        cursor = await get_or_create_cursor(session, system_type='JST', shop_id='*', object_type='product_sku_all_states' if kind == 'sku' else 'product_bundle_all_states')
        token = await _claim_cursor(session, cursor, now=datetime.now(UTC), lease_seconds=LEASE)
        cursor_id = cursor.id
    try:
        for _ in range(max_pages):
            async with sessions() as session:
                cursor = await _lock_owned_cursor(session, cursor_id, token, lease_seconds=LEASE)
                start = datetime.strptime(cursor.watermark or settings.jst_product_initial_since, FORMAT)
                if cursor.watermark:
                    start -= timedelta(seconds=60)  # replay boundaries; stable identities deduplicate
                end = datetime.strptime(cursor.page_token, FORMAT) if cursor.page_token else min(start + timedelta(days=6, hours=23), until)
                if end <= start:
                    await session.commit()
                    break
                page = cursor.page_no or 1
                await session.commit()
            data = await reader(start.strftime(FORMAT), end.strftime(FORMAT), page)
            async with sessions() as session:
                cursor = await _lock_owned_cursor(session, cursor_id, token, lease_seconds=LEASE)
                counts = await apply_records(session, data['records'], kind=kind, image_checker=image_checker)
                if data['has_next']:
                    cursor.page_no, cursor.page_token = page + 1, end.strftime(FORMAT)
                else:
                    cursor.watermark, cursor.page_no, cursor.page_token = end.strftime(FORMAT), 1, None
                cursor.records_collected += len(data['records'])
                cursor.last_error, cursor.retry_count = None, 0
                if counts['created'] or counts['updated']:
                    await write_audit(session, operator_id=None, action='sku_master_ingest', business_type='product',
                                      business_id=None, after=counts, source='INTEGRATION')
                await session.commit()
                for key in counts:
                    totals[key] += counts[key]
                totals['pages'] += 1
            if not data['has_next'] and end == until:
                break
            await asyncio.sleep(0.25)
        async with sessions() as session:
            cursor = await _lock_owned_cursor(session, cursor_id, token, lease_seconds=LEASE)
            cursor.status, cursor.lease_expires_at, cursor.last_finished_at = 'idle', None, datetime.now(UTC)
            await session.commit()
    except BaseException as error:
        async with sessions() as session:
            # A superseded worker must not overwrite the new worker's status.
            cursor = await session.scalar(select(type(cursor)).where(type(cursor).id == cursor_id)
                                          .with_for_update().execution_options(populate_existing=True))
            if cursor is not None and cursor.last_batch_id == token:
                cursor.status, cursor.lease_expires_at = 'failed', None
                cursor.retry_count += 1
                cursor.last_error = str(error) if isinstance(error, ValueError) else '同步中断，本页进度保留，下次重试'
                await session.commit()
        raise
    return totals
