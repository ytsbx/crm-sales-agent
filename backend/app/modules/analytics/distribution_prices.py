"""分销核价只读报价，不占用报价、不建立订单关联。"""
from collections import defaultdict
from decimal import Decimal

from sqlalchemy import select

from app.core.timebase import to_business
from app.modules.order.jst_quotes import priced_quantities
from app.modules.quote.model import Quote, QuoteItem, QuoteVersion


def price_index(rows):
    grouped = defaultdict(list)
    for version, number, line in rows:
        grouped[version.id].append((version, number, line))
    index = defaultdict(list)
    for group in grouped.values():
        version, number, _ = group[0]
        by_sku = defaultdict(list)
        for _, _, item in group:
            code = str(item.sku_code_snapshot or '').strip()
            if code:
                by_sku[code].append((code, item.quantity, item.quoted_price))
        for code, rows_for_sku in by_sku.items():
            rates = priced_quantities(rows_for_sku)
            unit = None
            # 一款多价或旧报价另收运费时，不猜测应核单价。
            if rates and len(rates) == 1 and version.logistics_amount == 0:
                unit = next(iter(rates))[1]
            index[code].append((to_business(version.accepted_at), version.valid_until_snapshot, number, unit))
    for values in index.values():
        values.sort(key=lambda v: v[0], reverse=True)
    return index


async def customer_prices(session, customer_id, owners):
    stmt = (select(QuoteVersion, Quote.quote_no, QuoteItem)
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


def check_prices(pairs, hidden, times, index):
    checked = unavailable = 0
    differences = []
    latest = None
    latest_time = None
    for record, item in pairs:
        oid = record['id']
        if oid not in hidden or oid not in times:
            continue
        when = times[oid]
        candidates = index.get(item['code'], ())
        ref = next((r for r in candidates if r[0] <= when and
                    (r[1] is None or when.date() <= r[1])), None)
        if ref is None:
            continue
        _, _, number, expected = ref
        if expected is None or item['price'] is None:
            unavailable += 1
            continue
        checked += 1
        actual = Decimal(item['price'])
        if actual != expected or latest_time is None or when > latest_time:
            pair = dict(order=oid, number=number, actual=str(actual), expected=str(expected),
                        delta=str(actual - expected))
            if actual != expected:
                differences.append((when, pair))
            if latest_time is None or when > latest_time:
                latest_time, latest = when, pair
    differences.sort(key=lambda entry: entry[0], reverse=True)
    rows = [pair for _, pair in differences]
    return dict(checked=checked, unavailable=unavailable, mismatches=len(rows),
                example=rows[0] if rows else latest, differences=rows)
