"""Compare linked JST items weekly and refresh only current catalog cost and sale prices."""
import asyncio
from collections import Counter
from datetime import datetime
from decimal import Decimal, InvalidOperation
import fcntl
import hashlib
import inspect
import json
import logging
import os
from pathlib import Path
import tempfile

from sqlalchemy import select, text

from app.core.database import SessionLocal
from app.core.audit import write_audit
from app.modules.pricing.model import ProductCost
from app.modules.pricing.service import effective_costs_for_skus
from . import jst_catalog_read as gateway
from .jst_reconcile import validate_identities, lookup
from .jst_sync import LOCAL, normalize_record, _sync_jst_price
from .model import Product, Sku

log = logging.getLogger(__name__)
DIRECTORY = Path('/opt/crm-sales-agent/catalog-review')
PRICES = {'cost_price': 'factory_cost', 'sale_price': 'sale_price', 'market_price': 'market_price'}


def signature():
    # If the allowlist or parser changes, do not wait until next Monday.
    code = ''.join(inspect.getsource(fn) for fn in
                   (gateway.parse_page, gateway.checked_catalog, normalize_record, compare, update_prices))
    return hashlib.sha256(code.encode()).hexdigest()


def compare(sku, price, raw, kind):
    result = {}
    for key in ('currency', 'currency_code'):
        if raw.get(key) not in (None, '', 'CNY'):
            return {'error': 'non_cny'}
    if price and price.currency != 'CNY':
        return {'error': 'non_cny'}
    for key, column in PRICES.items():
        value = raw.get(key)
        old = getattr(price, column, None)
        state = 'absent' if key not in raw else 'empty' if value is None else 'invalid'
        if value is not None and str(value).strip():
            try:
                value = Decimal(str(value))
                if (not value.is_finite() or value < 0 or value >= 10**10
                        or value != value.quantize(Decimal('0.0001'))):
                    raise ValueError
                state = 'missing' if old is None else 'same' if old == value else 'different'
            except (InvalidOperation, ValueError):
                state = 'invalid'
        result[key] = dict(state=state, crm=old, jst=value if state in ('missing','same','different') else None)
    item = normalize_record(raw, kind=kind)
    if not item:
        return {'error': 'invalid_record'}
    result['enabled'] = item['enabled']
    result['differences'] = [key for key, field in (
        ('name','name'), ('enabled','jst_enabled'), ('image','source_image_url'),
        ('weight','weight'), ('specification','specification'), ('color','color'),
        ('unit','unit'), ('unit_net_weight','unit_net_weight'), ('jst_remark','jst_remark'))
        if item.get(key) is not None and item[key] != getattr(sku, field)]
    return result


async def snapshot(sessions):
    async with sessions() as session:
        if session.get_bind().dialect.name == 'postgresql':
            await session.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY'))
        rows = (await session.execute(select(Sku, Product.product_category_code)
                .join(Product, Product.id == Sku.product_id)
                .where(Sku.deleted_at.is_(None), Product.deleted_at.is_(None),
                       (Sku.jst_id.is_not(None) | Sku.jst_bundle_code.is_not(None)))
                .order_by(Sku.id))).all()
        prices = await effective_costs_for_skus(session, [s.id for s, _ in rows])
        return rows, prices


async def fetch(reader, codes, kind):
    # One delayed retry for a busy bridge. Never infer a missing price on failure.
    try:
        return await reader(codes, kind)
    except (ValueError, TimeoutError):
        await asyncio.sleep(10)
        return await reader(codes, kind)


async def scan(sessions=SessionLocal, reader=lookup):
    rows, prices = await snapshot(sessions)
    details = []
    totals = {}
    for kind in ('sku', 'bundle'):
        selected = [(s, category) for s, category in rows if bool(s.jst_bundle_code) == (kind == 'bundle')]
        count = Counter(total=len(selected))
        for start in range(0, len(selected), 50):
            batch = selected[start:start+50]
            codes = [s.sku_code for s, _ in batch if s.sku_code.strip() and ',' not in s.sku_code]
            records = await fetch(reader, codes, kind) if codes else []
            identities = validate_identities(records, codes)
            by_code = {r['sku_id']: r['catalog'] for r in records}
            for sku, category in batch:
                code = sku.sku_code
                uid = sku.jst_bundle_code if kind == 'bundle' else sku.jst_id
                if code not in codes:
                    data = {'error':'invalid_code'}
                elif code not in identities:
                    data = {'error':'not_returned'}
                elif identities[code][0] != uid or (sku.jst_id and sku.jst_bundle_code):
                    data = {'error':'identity_conflict'}
                else:
                    try:
                        raw = by_code[code]
                        count.update('provided_'+k for k,v in raw.items() if v is not None and v != '')
                        data = compare(sku, prices.get(sku.id), raw, kind)
                    except (ValueError, InvalidOperation):
                        data = {'error':'invalid_record'}
                if 'error' in data:
                    count[data['error']] += 1
                else:
                    for key in PRICES:
                        count[key+'_'+data[key]['state']] += 1
                    count.update('diff_'+k for k in data['differences'])
                details.append(dict(kind=kind, code=code, category=category, status=sku.status,
                                    sku_id=sku.id, uid=uid, **data))
            log.info('聚水潭商品只读核对 %s %d/%d', kind, start+len(batch), len(selected))
        totals[kind] = dict(count)
    return dict(totals=totals, details=details)


def price_changes(row):
    if row.get('error') or row['status'] != 'active' or row['enabled'] != 1:
        return {}
    return {key: row[key]['jst'] for key in ('cost_price', 'sale_price')
            if row[key]['state'] in ('missing', 'different')
            or (row[key]['state'] == 'empty' and row[key]['crm'] is not None)}


async def update_prices(report, sessions=SessionLocal):
    # Never replay the on-disk JSON. Only accept results from this completed scan.
    pending = [(row, change) for row in report['details'] if (change := price_changes(row))]
    counts = Counter()
    for offset in range(0, len(pending), 50):
        batch = pending[offset:offset+50]
        ids = [row['sku_id'] for row, _ in batch]
        async with sessions() as session:
            skus = {s.id:s for s in (await session.scalars(select(Sku).join(Product)
                    .where(Sku.id.in_(ids), Sku.deleted_at.is_(None), Product.deleted_at.is_(None),
                           Sku.status == 'active', Sku.jst_enabled == 1)
                    .order_by(Sku.id).with_for_update(of=Sku))).all()}
            today = datetime.now(LOCAL).date()
            prices = (await session.scalars(select(ProductCost).where(
                ProductCost.sku_id.in_(ids), ProductCost.stopped_at.is_(None),
                (ProductCost.effective_to.is_(None)) | (ProductCost.effective_to >= today)
            ).order_by(ProductCost.id).with_for_update())).all()
            current = {p.sku_id:p for p in prices}
            duplicate = {key for key, n in Counter(p.sku_id for p in prices).items() if n > 1}
            applied = {}
            for row, changes in batch:
                key = row['sku_id']
                sku, price = skus.get(key), current.get(key)
                if (not sku or sku.sku_code != row['code'] or
                        (sku.jst_bundle_code or sku.jst_id) != row['uid'] or
                        bool(sku.jst_bundle_code) != (row['kind'] == 'bundle') or
                        (sku.jst_id and sku.jst_bundle_code) or key in duplicate or
                        (price and (price.currency != 'CNY' or price.effective_from > today
                                    or price.effective_to is not None)) or
                        any(getattr(price, PRICES[k], None) != row[k]['crm'] for k in changes)):
                    row['outcome'] = 'conflict'
                    counts['conflict'] += 1
                    continue
                await _sync_jst_price(session, key, changes)
                await write_audit(session, operator_id=None, action='jst_catalog_prices',
                                  business_type='sku', business_id=key, source='INTEGRATION',
                                  before={k:row[k]['crm'] for k in changes}, after=changes)
                applied[key] = changes
                row['outcome'] = 'updated'
                counts['updated'] += 1
                counts.update(changes.keys())
            await session.flush()
            fresh = await effective_costs_for_skus(session, list(applied))
            if any(getattr(fresh.get(key), PRICES[k], None) != value
                   for key, changes in applied.items() for k, value in changes.items()):
                raise ValueError('商品价格回读不一致，本批已回滚')
            await session.commit()
    return dict(counts)


async def review(*, directory=DIRECTORY, now=None, scanner=scan, apply=False):
    now = now or datetime.now(LOCAL)
    week = now.strftime('%G-W%V')
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = directory / 'latest.json'
    with (directory / 'review.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        version = signature()
        if target.exists():
            try:
                previous = json.loads(target.read_text())
            except json.JSONDecodeError:
                previous = {}
            if previous.get('week') == week and previous.get('version') == version and (not apply or 'updates' in previous):
                return
        report = await scanner()
        if apply:
            report['updates'] = await update_prices(report)
            report['totals']['updates'] = report['updates']
        report.update(week=week, version=version, started=now.isoformat())
        with tempfile.NamedTemporaryFile(dir=directory, mode='w', delete=False) as tmp:
            json.dump(report, tmp, default=str, ensure_ascii=False)
        os.replace(tmp.name, target)
        log.info('聚水潭商品核对完成 %s', report['totals'])
        return report['totals']


if __name__ == '__main__':
    from app.core.config import settings
    if not settings.jst_product_sync_enabled:
        raise SystemExit('商品同步未启用')
    logging.basicConfig(level=logging.INFO)
    print(asyncio.run(review()))
