"""分销核价只读报价，不占用报价、不建立订单关联。"""
from collections import defaultdict
from decimal import Decimal

from sqlalchemy import func, select

from app.core.timebase import to_business
from app.modules.order.jst_quotes import priced_quantities
from app.modules.quote.model import Quote, QuoteItem, QuoteVersion


def price_index(rows):
    grouped = defaultdict(list)
    for version, number, line, *expiry in rows:
        grouped[version.id].append((version, number, line, expiry[0] if expiry else version.valid_until_snapshot))
    index = defaultdict(list)
    for group in grouped.values():
        version, number, _, valid_until = group[0]
        by_sku = defaultdict(list)
        for _, _, item, _ in group:
            code = str(item.sku_code_snapshot or '').strip()
            if code:
                by_sku[code].append((code, item.quantity, item.quoted_price))
        for code, rows_for_sku in by_sku.items():
            rates = priced_quantities(rows_for_sku)
            unit = None
            # 一款多价或旧报价另收运费时，不猜测应核单价。
            if rates and len(rates) == 1 and version.logistics_amount == 0:
                unit = next(iter(rates))[1]
            index[code].append((to_business(version.accepted_at), valid_until, number, unit))
    for values in index.values():
        values.sort(key=lambda v: v[0], reverse=True)
    return index


async def customer_prices(session, customer_id, owners):
    stmt = (select(QuoteVersion, Quote.quote_no, QuoteItem,
                   func.coalesce(QuoteVersion.valid_until_snapshot, Quote.valid_until))
            .join(Quote, Quote.id == QuoteVersion.quote_id)
            .join(QuoteItem, QuoteItem.quote_version_id == QuoteVersion.id)
            .where(Quote.customer_id == customer_id, Quote.deleted_at.is_(None),
                   Quote.status == 'accepted', Quote.archived.is_not(True),
                   QuoteVersion.distribution_pricing.is_(True),
                   Quote.current_version_id == QuoteVersion.id,
                   QuoteVersion.accepted_at.is_not(None), QuoteVersion.currency == 'CNY'))
    if owners is not None:
        stmt = stmt.where(Quote.owner_id.in_(owners))
    return price_index(await session.execute(stmt))


def distribution_rates(items):
    """Keep every distinct selling price. Gifts and kit components have no standalone price."""
    rates = defaultdict(set)
    for item in items:
        if item.get('bundle') or item.get('gift') not in (False, 0, '0', None):
            continue
        line = (item.get('sku'), item.get('quantity'), item.get('price'))
        for code, price in priced_quantities([line]) or {}:
            rates[code].add(price)
    return {code: sorted(values) for code, values in rates.items()}


def applicable_price(index, code, when):
    eligible = (r for r in index.get(code, ()) if r[0] <= when and
                (r[1] is None or when.date() <= r[1]))
    ref = next(eligible, None)
    if ref is None:
        return None
    accepted_at, _, number, expected = ref
    for other_time, _, _, other_price in eligible:
        if other_time != accepted_at:
            break
        if other_price != expected:
            return number, None
    return number, expected


def check_prices(pairs, hidden, times, index, rates=None):
    checked = unavailable = 0
    differences = []
    latest = None
    latest_time = None
    for record, item in pairs:
        oid = record['id']
        if oid not in hidden or oid not in times:
            continue
        when = times[oid]
        ref = applicable_price(index, item['code'], when)
        if ref is None:
            continue
        number, expected = ref
        values = (rates or {}).get(oid, {}).get(item['code'])
        # 提供原单时只核对原单明示的单价，不能用出库均价填补赠品、拆件或缺失单价。
        if rates is None and item['price'] is not None:
            fallback = priced_quantities([(item['code'], 1, item['price'])])
            values = [price for _, price in fallback] if fallback else []
        if expected is None or not values:
            unavailable += 1
            continue
        for actual in values:
            checked += 1
            pair = dict(order=oid, number=number, actual=str(actual), expected=str(expected),
                        delta=str(actual - expected))
            if 'extra' in record:
                pair['extra'] = record['extra']
            if actual != expected:
                differences.append((when, pair))
            if latest_time is None or when > latest_time:
                latest_time, latest = when, pair
    differences.sort(key=lambda entry: (Decimal(entry[1]['delta']) < 0, entry[0]), reverse=True)
    rows = [pair for _, pair in differences]
    return dict(checked=checked, unavailable=unavailable, mismatches=len(rows),
                example=rows[0] if rows else latest, differences=rows)
