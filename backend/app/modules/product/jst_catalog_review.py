"""Read-only weekly comparison of linked JST items. No watermark or price writes."""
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
from app.modules.pricing.service import effective_costs_for_skus
from . import jst_catalog_read as gateway
from .jst_reconcile import validate_identities, lookup
from .jst_sync import LOCAL, normalize_record
from .model import Product, Sku

log = logging.getLogger(__name__)
DIRECTORY = Path('/opt/crm-sales-agent/catalog-review')
PRICES = {'cost_price': 'factory_cost', 'sale_price': 'sale_price', 'market_price': 'market_price'}


def signature():
    # If the allowlist or parser changes, do not wait until next Monday.
    code = ''.join(inspect.getsource(fn) for fn in
                   (gateway.parse_page, gateway.checked_catalog, normalize_record, compare))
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
        state = 'absent' if key not in raw else 'empty'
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
                details.append(dict(kind=kind, code=code, category=category, status=sku.status, **data))
            log.info('聚水潭商品只读核对 %s %d/%d', kind, start+len(batch), len(selected))
        totals[kind] = dict(count)
    return dict(totals=totals, details=details)


async def review(*, directory=DIRECTORY, now=None, scanner=scan):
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
            if previous.get('week') == week and previous.get('version') == version:
                return
        report = await scanner()
        report.update(week=week, version=version, started=now.isoformat())
        with tempfile.NamedTemporaryFile(dir=directory, mode='w', delete=False) as tmp:
            json.dump(report, tmp, default=str, ensure_ascii=False)
        os.replace(tmp.name, target)
        log.info('聚水潭商品只读核对完成 %s', report['totals'])
        return report['totals']


if __name__ == '__main__':
    from app.core.config import settings
    if not settings.jst_product_sync_enabled:
        raise SystemExit('商品同步未启用')
    logging.basicConfig(level=logging.INFO)
    print(asyncio.run(review()))
