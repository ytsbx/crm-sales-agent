"""Import JST-owned code/name/image/status/weight, plus cost_price/sale_price, and placeholder parent names.

只有聚水潭主数据进入这里：商品身份、图片、启用状态、单重和两个价格。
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
from app.modules.product.model import Product, Sku, SkuIdentitySource, SkuBundleComponent
from app.modules.product.name_changes import notify_pending_name_changes, record_name_change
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
    # 组合装的“重量”没有可靠口径，只同步普通 SKU 的单重。
    if kind == 'sku' and 'weight' in raw:
        record['weight'] = _optional_weight(raw.get('weight'))
    return record


def fill_product_style_name(product, name, *, apply=True):
    """Only replace our generated placeholder; never overwrite a maintained name."""
    if name and product.deleted_at is None and product.name == f"款式 {product.jst_style_code}":
        if apply:
            product.name = name
        return True
    return False


async def _sync_jst_price(session, sku_id, item):
    """把聚水潭两个价格写入当前生效价格行；价格没变不制造新版本。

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
        return False
    current = rows[0] if rows else None
    # 字段缺席 = 本次不提供这个价格（保留旧值）；字段存在但为 null = 聚水潭清空了它。
    factory_cost = item['cost_price'] if 'cost_price' in item else (current.factory_cost if current else None)
    sale_price = item['sale_price'] if 'sale_price' in item else (current.sale_price if current else None)

    if current is not None and current.effective_from == today:
        changed = (
            current.factory_cost != factory_cost
            or current.sale_price != sale_price
            or current.cost_complete != (factory_cost is not None)
        )
        if changed:
            current.factory_cost = factory_cost
            current.sale_price = sale_price
            current.cost_complete = factory_cost is not None
            current.remark = current.remark or '聚水潭同步'
        return changed

    if current is not None and current.factory_cost == factory_cost and current.sale_price == sale_price:
        return False
    if current is not None:
        current.effective_to = today - timedelta(days=1)
    if factory_cost is None and sale_price is None:
        return True
    session.add(ProductCost(
        sku_id=sku_id,
        factory_cost=factory_cost,
        sale_price=sale_price,
        cost_complete=factory_cost is not None,
        currency='CNY',
        effective_from=today,
        remark='聚水潭同步',
    ))
    return True


async def apply_records(session, records, *, kind="sku", image_checker=None):
    """Caller owns transaction. A conflicting page rolls back without advancing its cursor.

    `image_checker` is injected by the real sync path; direct imports/tests can
    leave it None so importing catalog rows never performs network I/O.
    """
    if kind not in ('sku', 'bundle'):
        raise ValueError('未知商品同步类型')
    identity_key = 'jst_id' if kind == 'sku' else 'jst_bundle_code'
    counts = {'created':0, 'updated':0, 'skipped':0}
    touched = set()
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
        product = await session.scalar(select(Product).where(Product.jst_style_code == item['style']))
        if sku is not None:
            locked = await lock_sku_with_product(session, sku.id)
            sku, parent = locked if locked else (sku, None)
            if sku.deleted_at is not None or parent is None or parent.deleted_at is not None:
                counts['skipped'] += 1
                continue
            if product is None or product.id != sku.product_id:
                raise ValueError('聚水潭商品款式归属发生变化，请人工核对；本页未导入')
        elif product is not None:
            product = await lock_product(session, product.id)
            if product is None or product.deleted_at is not None:
                counts['skipped'] += 1
                continue
        if product is None:
            product = Product(name=f"款式 {item['style']}", jst_style_code=item['style'],
                              source_image_url=None)
            session.add(product)
            await session.flush()
        # ---- 产品图：聚水潭款图优先；新地址失效时保留已有图，页面再回退到 SKU 图。
        style_image_changed = False
        # 只有首选地址真的变了才探测；同一张图每分钟重复 HEAD 没有意义。
        if item['style_image_candidates'] and item['style_image_candidates'][0] != product.source_image_url:
            resolved = await _resolved_image(
                item['style_image_candidates'], image_checker, fallback=product.source_image_url,
            )
            if resolved != product.source_image_url:
                product.source_image_url = resolved
                style_image_changed = True
        # ---- SKU 图：新地址只在变化时探测；404/410 时退回上一张好图。
        incoming_image = item['image']
        if item['image_candidates']:
            if sku is None or item['image_candidates'][0] != sku.source_image_url:
                incoming_image = await _resolved_image(
                    item['image_candidates'], image_checker,
                    fallback=sku.source_image_url if sku is not None else None,
                )
            else:
                incoming_image = sku.source_image_url
        elif sku is not None:
            incoming_image = sku.source_image_url
        else:
            incoming_image = None
        if incoming_image is None and (item['image_candidates'] or item['image_invalid']):
            item['image_invalid'] = True
        item['image'] = incoming_image
        # ---- 产品名称：聚水潭父级款名只做“这次改没改”的基线，不覆盖 CRM 业务名。
        style_name = (item['style_name'] or '').strip() or None
        name_filled = False
        product_name_changed = False
        if style_name:
            placeholder_name = f"款式 {product.jst_style_code}"
            if not product.jst_style_name:
                # 第一次建立基线：本地已有业务名就保留，绝不拿同步把人工名洗掉。
                product.jst_style_name = style_name
                if product.name == placeholder_name:
                    product.name = style_name
                    name_filled = True
            elif product.jst_style_name != style_name:
                # 聚水潭这次确实改名了。本地名不一致就挂待确认，由管理员拍板。
                product.jst_style_name = style_name
                if product.name == placeholder_name or not (product.name or '').strip():
                    product.name = style_name
                    name_filled = True
                elif product.name != style_name:
                    _, product_name_changed = await record_name_change(
                        session,
                        entity_type="product",
                        entity_id=product.id,
                        product_id=product.id,
                        local_name=product.name,
                        external_name=style_name,
                    )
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

        weight_filled = False
        if sku is None:
            # Unit is intentionally unknown: importing catalog fields does not approve a quote.
            sku = Sku(product_id=product.id, sku_code=item['code'], unit='',
                      weight=item.get('weight'), **{identity_key:item['uid']})
            session.add(sku)
            applied_name = item['name']
            counts['created'] += 1
        else:
            local_name = (sku.name or '').strip()
            incoming_name = item['name']
            name_change_recorded = False
            if not local_name:
                # 本地没有名字可保护，直接用聚水潭的。
                applied_name = incoming_name
            elif previous_external_name is None:
                # 第一次见到这个来源名：只建基线，不把本地名洗掉，也不制造历史差异。
                applied_name = local_name
            elif previous_external_name == incoming_name:
                # 聚水潭没改名：本地名可能是管理员选过“保留 CRM”，继续保留。
                applied_name = local_name
            elif local_name == incoming_name:
                applied_name = incoming_name
            else:
                # 聚水潭改了名，本地名不同：登记待确认，先保留本地。
                _, name_change_recorded = await record_name_change(
                    session,
                    entity_type="sku",
                    entity_id=sku.id,
                    product_id=product.id,
                    local_name=local_name,
                    external_name=incoming_name,
                )
                applied_name = local_name
            # 单重只在本地为空/旧脏值(<=0)时补：管理员手工维护过的重量不被同步洗掉。
            if item.get('weight') is not None and (sku.weight is None or sku.weight <= 0):
                sku.weight = item['weight']
                weight_filled = True
            if weight_filled or style_image_changed or name_filled or product_name_changed or name_change_recorded or (
                sku.sku_code, sku.name, sku.source_image_url, sku.jst_enabled, sku.status
            ) != (item['code'], applied_name, item['image'], item['enabled'], 'active' if item['enabled'] == 1 else 'disabled'):
                counts['updated'] += 1
        if item['image_invalid']:
            import logging
            logging.getLogger(__name__).warning('商品图片地址不可用，保留原图片，编码=%s', item['code'])
            item['image'] = sku.source_image_url
        changed_identity = (sku.sku_code, sku.name, sku.source_image_url) != (item['code'], applied_name, item['image'])
        sku.jst_enabled = item['enabled']
        sku.status = 'active' if item['enabled'] == 1 else 'disabled'
        old_code = sku.sku_code
        sku.sku_code, sku.name, sku.source_image_url = item['code'], applied_name, item['image']
        await session.flush()
        if ('cost_price' in item or 'sale_price' in item) and await _sync_jst_price(session, sku.id, item):
            counts['updated'] += 1
        now = datetime.now(UTC)
        if old_code != item['code']:
            old = await session.scalar(select(SkuIdentitySource).where(
                SkuIdentitySource.system_type == 'JST', SkuIdentitySource.shop_id == '*',
                SkuIdentitySource.external_code == old_code))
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
        source.source_payload = {'name':item['name']}
        if components is not None:
            previous = dict((await session.execute(select(SkuBundleComponent.component_code, SkuBundleComponent.quantity)
                              .where(SkuBundleComponent.bundle_sku_id == sku.id))).all())
            if previous != components:
                await session.execute(delete(SkuBundleComponent).where(SkuBundleComponent.bundle_sku_id == sku.id))
                for code, qty in components.items():
                    session.add(SkuBundleComponent(bundle_sku_id=sku.id, component_code=code, quantity=qty))
                if not is_new and not changed_identity:
                    counts['updated'] += 1
        touched.add(product.id)
    # A SKU may supply a preview, never the parent name: one style can contain different sizes.
    if touched:
        # 产品图只认聚水潭款图；没有款图时保持为空，由展示层回退到 SKU 图。
        # 改名通知失败不能把整页商品同步回滚；待确认记录已落库，下次同步会补发。
        try:
            async with session.begin_nested():
                await notify_pending_name_changes(session, touched)
        except Exception as error:
            import logging
            logging.getLogger(__name__).warning('聚水潭改名通知生成失败：%s', type(error).__name__)
    return counts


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
