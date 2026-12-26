"""客户订单页。金额取自同一批次的毛利报表，单价只取原单。"""
from collections import defaultdict
from datetime import datetime
from types import SimpleNamespace
from app.modules.order.distribution_evidence import direct_supply_line, lookup, CHECK, checked_item
from app.modules.order import freight_evidence
from decimal import Decimal

from sqlalchemy import select

from app.core.timebase import to_business
from .distribution_prices import customer_prices, check_prices, distribution_rates

from app.modules.order.jst_order_store import JstOrder, grouped_outbound
from app.modules.order.jst_quotes import priced_quantities, quantities
from app.modules.order.sku_margin import has_zero_cost_sale
from app.modules.shipment.outbound_cost import fee_codes, actual_web_totals
from app.modules.product.model import Sku
from app.modules.quote.model import Quote, QuoteItem, QuoteVersion
from app.modules.shipment.model import JstShipmentItem


def prices(lines):
    result = defaultdict(set)
    for sku, price in priced_quantities(lines) or {}:
        result[sku].add(price)
    return {k: next(iter(v)) for k, v in result.items() if len(v) == 1}


def display_prices(items):
    """订单展示单价：沿用原单明示单价，含组合装子件分摊价，赠品不参与。"""
    result = defaultdict(set)
    for item in items or []:
        if item.get('gift') not in (False, 0, '0', None):
            continue
        line = (item.get('sku'), item.get('quantity'), item.get('price'))
        for sku, price in priced_quantities([line]) or {}:
            result[sku].add(price)
    return {k: next(iter(v)) for k, v in result.items() if len(v) == 1}


def _number(value):
    try:
        parsed = Decimal(str(value))
    except Exception:
        return None
    return parsed if parsed.is_finite() and parsed >= 0 else None


def _combo_quantity(parent, children):
    """组合装件数：优先取原单组合装数量，为 0 时按子件数量最大公约数还原。"""
    from math import gcd
    values = []
    for item in [parent, *children]:
        if not item:
            continue
        qty = _number(item.get('quantity'))
        if qty is not None and qty > 0 and qty == qty.to_integral_value():
            values.append(int(qty))
    if not values:
        return Decimal(0)
    value = values[0]
    for other in values[1:]:
        value = gcd(value, other)
    return Decimal(value)


def order_sale_items(items, fulfillment_lines=None):
    """原单实际售出的商品行：组合装按原单组合装 SKU 与成交价整体展示，不拆子件。"""
    from collections import defaultdict

    items = list(items or [])
    combine_codes = {
        str(line.get('sku') or '').strip()
        for line in (fulfillment_lines or [])
        if str(line.get('type') or '').strip().lower() == 'combine'
    }
    bundles = defaultdict(list)
    for index, item in enumerate(items):
        parent = str(item.get('bundle') or '').strip()
        if parent:
            bundles[parent].append((index, item))
    skipped, result = set(), []
    for parent_code, entries in bundles.items():
        parent_entry = next((
            (index, item) for index, item in enumerate(items)
            if str(item.get('sku') or '').strip() == parent_code and not item.get('bundle')
        ), None)
        children = [item for _, item in entries]
        if parent_entry:
            skipped.add(parent_entry[0])
        skipped.update(index for index, _ in entries)
        parent = parent_entry[1] if parent_entry else None
        qty = _combo_quantity(parent, children)
        price = _number(parent.get('price')) if parent else None
        if not price:
            child_total = Decimal(0)
            for child in children:
                child_price = _number(child.get('price'))
                child_qty = _number(child.get('quantity'))
                if child_price is not None and child_qty is not None:
                    child_total += child_price * child_qty
            price = child_total / qty if qty and child_total else None
        if qty <= 0 or price is None or price <= 0:
            continue
        name = (parent or children[0]).get('name') or parent_code
        result.append(dict(code=parent_code, name=str(name), qty=format(qty, 'f'),
                           price=format(price, 'f'), combo=True))
    for index, item in enumerate(items):
        if index in skipped or item.get('gift') not in (False, 0, '0', None):
            continue
        line = (item.get('sku'), item.get('quantity'), item.get('price'))
        priced = priced_quantities([line])
        if not priced:
            continue
        (code, unit), qty = next(iter(priced.items()))
        result.append(dict(code=code, name=str(item.get('name') or code),
                           qty=format(qty, 'f'), price=format(unit, 'f'),
                           combo=code in combine_codes))
    return result


def total(rows, key):
    if not rows or any(r[key] is None for r in rows):
        return None
    return str(sum(Decimal(r[key]) for r in rows))


def is_distribution_shipment(ship) -> bool:
    """分销/供销渠道判定，与客户渠道统计保持同一口径。"""
    from app.core.config import settings

    drp_key = str(ship.drp_co_id_from or "").strip()
    return (settings.jst_shipment_drp_keyword in (ship.order_type or "")
            or drp_key not in ("", "0"))


async def order_prices(session, roots, customer_id, owners, can_quote, *, zero_candidates=None):
    actual, quoted, single = {}, {}, {}
    linked, supply = set(), set()
    times, rates, charges = {}, {}, {}
    for pos in range(0, len(roots), 500):
        chunk = roots[pos:pos+500]
        orders = (await session.scalars(select(JstOrder).where(JstOrder.order_id.in_(chunk)))).all()
        linked.update(o.order_id for o in orders if o.quote_version_id is not None)
        supply.update(o.order_id for o in orders if (o.payload or {}).get("channel") == "供销分销")
        proofs = await lookup(session, chunk)
        checks = await lookup(session, chunk, kind=CHECK)
        existing = {o.order_id for o in orders}
        orders.extend(SimpleNamespace(order_id=oid, payload=proof, quote_version_id=None, quote_customer_id=None,
                                      ordered_at=datetime.fromisoformat(proof['ordered_at']))
                      for oid, proof in proofs.items() if oid not in existing)
        supply.update(proofs)
        batches = (await session.execute(grouped_outbound(chunk, include_cancelled=False))).all()
        supply.update(key for key, batch in batches if "供销Plus" in (batch.order_type or ""))
        blocked = set(chunk) - {key for key, _ in batches}
        blocked.update(key for key, batch in batches if batch.customer_id != customer_id
                       or (owners is not None and batch.sales_owner_id not in owners))
        if owners is not None:
            visible = {batch.id for _, batch in await session.execute(
                grouped_outbound(chunk, owner_ids=owners, include_cancelled=False))}
            blocked.update(key for key, batch in batches if batch.id not in visible)
        visible_batches = defaultdict(list)
        for key, batch in batches:
            if key not in blocked and batch.status == 'Confirmed':
                visible_batches[key].append(batch)
        reports = await freight_evidence.lookup(session, [s for group in visible_batches.values() for s in group])
        payloads = {o.order_id: o.payload for o in orders}
        verified = await freight_evidence.verified_splits(session, visible_batches, payloads)
        for root, group in visible_batches.items():
            p = payloads.get(root) or {}
            if (zero_candidates is not None and len(group) == 1 and group[0].o_id == root
                    and (not p.get('is_split') or root in verified)
                    and freight_evidence.privacy_zero_candidate(
                        group[0], p, reports.get(group[0].io_id, {}), proofs.get(root, {}))):
                zero_candidates.add(root)
            if p.get('is_split'):
                if root in verified:
                    # Never allocate the parent's income or profit formula across child orders.
                    charges[root] = (None, reports.get(group[0].io_id, {}).get('estimated'))
                continue
            if (len(group) != 1 or group[0].o_id != root or p.get('original_order_id')
                    or p.get('unsupported_currency') or p.get('currency') not in (None, 'RMB', 'CNY')
                    or p.get('status') in ('Cancelled', 'SentCancelled', 'Delete', 'Merged')):
                continue
            fee, estimate, _ = freight_evidence.amounts(p, proofs.get(root, {}), [reports.get(group[0].io_id, {})])
            charges[root] = (str(fee) if fee is not None else None, str(estimate) if estimate is not None else None)
        versions = {o.quote_version_id for o in orders if can_quote and o.quote_customer_id == customer_id
                    and o.quote_version_id and o.order_id not in blocked}
        lines = defaultdict(list)
        if versions:
            stmt = select(QuoteItem).join(QuoteVersion, QuoteVersion.id == QuoteItem.quote_version_id).join(
                Quote, Quote.id == QuoteVersion.quote_id).where(
                QuoteVersion.id.in_(versions), QuoteVersion.accepted_at.is_not(None),
                QuoteVersion.currency == 'CNY', Quote.customer_id == customer_id, Quote.deleted_at.is_(None))
            if owners is not None:
                stmt = stmt.where(Quote.owner_id.in_(owners))
            for line in await session.scalars(stmt):
                lines[line.quote_version_id].append((line.sku_code_snapshot, line.quantity, line.quoted_price))
        for order in orders:
            root, p = order.order_id, order.payload

            items = p.get('items') or []
            if (root in blocked or p.get('unsupported_currency') or p.get('currency') not in (None, 'RMB', 'CNY')
                    or p.get('original_order_id') or p.get('status') in ('Cancelled', 'SentCancelled', 'Delete', 'Merged')):
                continue
            if root in supply and root not in linked:
                # Only use explicit SKU prices, never allocate the amount or freight of a split.
                if can_quote and order.ordered_at:
                    times[str(root)] = to_business(order.ordered_at)
                group = visible_batches.get(root, [])
                if root in checks and len(group) == 1 and group[0].o_id == root and root in existing:
                    sale = checked_item(group[0], p, checks[root])
                    if sale:
                        if can_quote:
                            rates[str(root)] = distribution_rates([sale])
                        actual[root] = display_prices([sale])
                        continue
                if (len(items) == 1 and items[0].get('bundle') and len(group) == 1
                        and group[0].o_id == root and direct_supply_line(group[0], p)):
                    values_by_code = distribution_rates([{**items[0], 'bundle': None}])
                else:
                    values_by_code = distribution_rates(items)
                if can_quote:
                    rates[str(root)] = values_by_code
                actual[root] = display_prices(items)
                if p.get('is_split') or any(i.get('bundle') or i.get('gift') not in (False, 0, '0', None) for i in items):
                    continue
                counts = quantities((i.get('sku'), i.get('quantity')) for i in items)
                if counts and len(counts) == 1:
                    single[root] = next(iter(counts))
                continue
            if p.get('is_split') or any(i.get('bundle') or i.get('gift') not in (False, 0, '0', None) for i in items):
                continue
            goods = [(i.get('sku'), i.get('quantity'), i.get('price')) for i in items]
            counts = quantities((k, n) for k, n, _ in goods)
            if counts and len(counts) == 1:
                single[root] = next(iter(counts))
            actual[root] = prices(goods)
            rates[str(root)] = distribution_rates(items)
            ref = lines.get(order.quote_version_id)
            if (ref and order.quote_customer_id == customer_id and actual[root]
                    and quantities((k, n) for k, n, _ in goods) == quantities((k, n) for k, n, _ in ref)):
                quoted[root] = prices(ref)
    return actual, quoted, single, linked, supply, charges, times, rates


async def customer_orders(session, ships, details, customer_id, owners, user):
    by_id = {s.id: s for s in ships if s.customer_id == customer_id}
    orders, months, parents = defaultdict(list), defaultdict(list), {}
    supply, linked = set(), set()
    ids = list(by_id)
    items = defaultdict(list)
    payloads, root_payloads = {}, {}
    for pos in range(0, len(ids), 1000):
        chunk = ids[pos:pos+1000]
        for line in await session.scalars(select(JstShipmentItem).where(JstShipmentItem.shipment_id.in_(chunk))):
            items[line.shipment_id].append(line)
        for oid, payload, version in await session.execute(select(JstOrder.order_id, JstOrder.payload, JstOrder.quote_version_id).where(
                JstOrder.order_id.in_([by_id[k].o_id for k in chunk]))):
            parents[oid] = int(payload.get('original_order_id') or oid)
            payloads[oid] = payload
            if payload.get("channel") == "供销分销":
                supply.add(parents[oid])
            if version is not None:
                linked.add(parents[oid])
    for ship, detail in zip(by_id.values(), details, strict=True):
        root = parents.get(ship.o_id, ship.o_id) or f'io-{ship.io_id}'
        root_payloads.setdefault(root, payloads.get(ship.o_id) or {})
        if "供销Plus" in (ship.order_type or ""):
            supply.add(root)
        orders[root].append(detail)
        months[detail['created'][:7]].append(detail)
    zero_candidates = set()
    provisional_count = 0
    no_logistics_pending = 0
    actual, quoted, single, root_links, root_supply, charges, times, rates = await order_prices(
        session, [k for k in orders if isinstance(k, int)], customer_id, owners, user.has('quote:view'),
        zero_candidates=zero_candidates)
    # Classify the whole order, keeping linked quotes in business details.
    hidden = {str(k) for k in (supply | root_supply) - linked - root_links}
    records = []
    attributable = set()
    by_io = {str(s.io_id): s.id for s in by_id.values()}
    distribution_roots = set()
    codes = await fee_codes(session)
    zero_sales = [s for s in by_id.values() if has_zero_cost_sale(s, codes)] if hidden or charges else []
    verified = await actual_web_totals(session, zero_sales) if zero_sales else {}
    unverified = {s.id for s in zero_sales if s.id not in verified}
    for root, rows in orders.items():
        channel = ("distribution" if any(
            is_distribution_shipment(by_id[by_io[r['io_id']]]) for r in rows
        ) else "offline")
        if channel == "distribution":
            distribution_roots.add(str(root))
        products = defaultdict(list)
        for r in rows:
            for line in items[by_io[r['io_id']]]:
                products[(line.sku_id or '').strip() or f'#{line.id}'].append(line)
        if len(products) == 1 and single.get(root) in products:
            attributable.add(str(root))
        goods = []
        for code, lines in products.items():
            qty = None if any(i.qty is None for i in lines) else str(sum(i.qty for i in lines))
            price = actual.get(root, {}).get(code)
            quote = quoted.get(root, {}).get(code)
            goods.append(dict(code=code, name=lines[0].name or code, qty=qty,
                              price=str(price) if price is not None else None,
                              difference=str(price - quote) if price is not None and quote is not None else None,
                              quote=str(quote) if quote is not None and price is not None else None))
        sales, cost = total(rows, 'net_sales'), total(rows, 'cost')
        product_gross = None
        report = rows[0].get('profit_report') if len(rows) == 1 else None
        if report:
            product_gross = report['product_gross']
        elif (hidden or charges.get(root, (None, None))[1] is not None) and sales is not None and cost is not None:
            uncertain = Decimal(sales) > 0 and any(by_io[r['io_id']] in unverified for r in rows)
            if not uncertain:
                product_gross = str(Decimal(sales) - Decimal(cost))
        extra, estimated = charges.get(root, (None, None))
        if report and report.get('estimatedFreight') is not None:
            estimated = report['estimatedFreight']
        if len(rows) != 1 or by_id[by_io[rows[0]['io_id']]].o_id != root:
            extra = estimated = None
        elif (root in zero_candidates and estimated is None and rows[0]['freight'] is None
              and not rows[0].get('main_billed') and rows[0].get('service_estimate', 0) is not None):
            # 仅主单暂估为零，补发仍按核实的运费计算。
            estimated = str(rows[0].get('service_estimate', 0))
            provisional_count += int(str(root) in hidden)
        elif 'service_estimate' in rows[0]:
            additional = rows[0]['service_estimate']
            estimated = (str(Decimal(estimated) + additional)
                         if estimated is not None and additional is not None else None)
        if (str(root) in hidden and not rows[0].get("main_billed") and len(rows) == 1
                and rows[0]['freight'] is None
                and (by_id[by_io[rows[0]['io_id']]].raw or {}).get("logistics_company") == "无需物流"):
            no_logistics_pending += 1
        estimated_gross = (str(Decimal(product_gross) - Decimal(estimated))
                           if product_gross is not None and estimated is not None else None)
        payload = root_payloads.get(root) or {}
        records.append(dict(id=str(root), channel=channel, extra=extra, estimated=estimated,
                            estimated_gross=estimated_gross, product_gross=product_gross,
                            date=min(r['created'] for r in rows)[:10], batches=len(rows),
                            products=goods,
                            sale_items=order_sale_items(payload.get('items') or [],
                                                        payload.get('fulfillment_lines') or []),
                            **{k: total(rows, k) for k in ('net_sales', 'gross', 'freight')}))
    records.sort(key=lambda r: (r['date'], r['id']), reverse=True)
    grouped = defaultdict(list)
    for record in records:
        for product in record['products']:
            grouped[product['code']].append((record, product))
    images = {}
    if user.has('product:view'):
        codes = list(grouped)
        for pos in range(0, len(codes), 500):
            rows = await session.execute(select(Sku.sku_code, Sku.source_image_url).where(
                Sku.deleted_at.is_(None), Sku.sku_code.in_(codes[pos:pos + 500])))
            images.update(dict(rows.all()))
    index = await customer_prices(session, customer_id, owners) if hidden and user.has('quote:view') else {}
    summaries = []
    for pairs in grouped.values():
        latest, product = pairs[0]
        standalone = all(rec['id'] in attributable for rec, _ in pairs)
        amounts = [rec for rec, _ in pairs] if standalone else []
        summaries.append({**product, 'price_check': check_prices(pairs, hidden, times, index, rates) if index else None, 'source_image_url': images.get(product['code']), 'date': latest['date'], 'count': len(pairs),
                          'qty': total([item for _, item in pairs], 'qty'),
                          'product_gross': total(amounts, 'product_gross'),
                          'net_sales': total(amounts, 'net_sales'), 'gross': total(amounts, 'gross')})
    distribution = [r for r in records if r['id'] in hidden]
    kits = defaultdict(list)
    for rec in distribution:
        physical = {p['code'] for p in rec['products']}
        for code in rates.get(rec['id'], {}):
            if code in index and code not in physical:
                kits[code].append((rec, dict(code=code, price=None)))
    checks = [dict(code=code, name=code, price_check=check_prices(pairs, hidden, times, index, rates))
              for code, pairs in kits.items()]
    def coverage(field):
        known = [r for r in distribution if r[field] is not None
                 and (field != 'gross' or (r['product_gross'] is not None and r['freight'] is not None))]
        return dict(amount=total(known, field), missing=len(distribution)-len(known), count=len(known))
    return dict(no_logistics_pending=no_logistics_pending, provisional_freight_count=provisional_count, kit_checks=[c for c in checks if c["price_check"]], distribution_fees={key:coverage(key) for key in ('extra','estimated','estimated_gross','freight','gross')},
                latest=max((d["created"][:10] for d in details), default="—"), products=summaries, net_sales=total(details, 'net_sales'), gross=total(details, 'gross'),
                months=[dict(month=k, value=total(months[k], 'net_sales')) for k in sorted(months)],
                product_gross=total(records, 'product_gross'),
                order_count=sum(isinstance(k, int) for k in orders),
                has_sales=bool(records),
                has_distribution=bool(hidden) or bool(distribution_roots),
                orders=records)


def _amount_text(value: Decimal) -> str:
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _freight_basis(extra):
    """运费口径：单价含基础运费 / 另收运费X / 待核实，不猜缺失金额。"""
    if extra is None or str(extra).strip() == "":
        return "unknown", None
    try:
        value = Decimal(str(extra))
    except Exception:
        return "unknown", None
    if not value.is_finite() or value < 0:
        return "unknown", None
    if value == 0:
        return "included", Decimal(0)
    return "extra", value


async def customer_transaction_prices(session, *, customer_id, user, summary_only=False):
    """客户历史成交价：仅已确认分销出库，按 SKU + 单价 + 运费口径去重。

    单价只取订单/核价凭证里的明示 SKU 单价，不使用赠品、套装子件或分摊金额；
    同一 SKU 多档价分别保留，同一订单同价只计一次。
    """
    from collections import defaultdict
    from datetime import datetime
    from sqlalchemy import and_, func, or_, select

    from app.core.config import settings
    from app.core.data_scope import scoped_owner_ids
    from app.core.timebase import to_business
    from app.modules.order.jst_order_store import JstOrder
    from app.modules.product.model import Sku
    from app.modules.shipment.model import JstShipment, JstShipmentItem
    from app.modules.shipment.service import _board_filters, daily_fee_ids

    owners = await scoped_owner_ids(session, user)
    drp_key = settings.jst_shipment_drp_keyword
    distribution = or_(
        func.coalesce(JstShipment.order_type, "").contains(drp_key),
        and_(
            JstShipment.drp_co_id_from.is_not(None),
            func.trim(func.coalesce(JstShipment.drp_co_id_from, "")).notin_(("", "0")),
        ),
    )
    ships = (await session.scalars(select(JstShipment).where(
        *_board_filters(owners),
        JstShipment.customer_id == customer_id,
        distribution,
    ).order_by(JstShipment.id))).all()
    excluded = await daily_fee_ids(session, ships) if ships else set()
    ships = [ship for ship in ships if ship.id not in excluded]
    if not ships:
        return dict(items=[], order_count=0)

    oids = {ship.o_id for ship in ships if ship.o_id}
    payloads = {}
    if oids:
        payloads = dict((await session.execute(
            select(JstOrder.order_id, JstOrder.payload).where(JstOrder.order_id.in_(oids))
        )).all())

    by_root = defaultdict(list)
    for ship in ships:
        payload = payloads.get(ship.o_id) or {}
        parent = payload.get("original_order_id") or ship.o_id
        try:
            root = int(parent) if parent is not None else None
        except (TypeError, ValueError):
            root = None
        if root:
            by_root[root].append(ship)
    roots = list(by_root)
    if not roots:
        return dict(items=[], order_count=0)

    # 复用订单页的金额/凭证口径：已过滤范围、取消、拆分、非人民币与未确认单据。
    *_, charges, times, rates = await order_prices(session, roots, customer_id, owners, True)

    names, sku_ids = {}, {}
    codes = {str(code).strip() for root in roots
             for code in (rates.get(str(root)) or {}) if str(code).strip()}
    ship_ids = [ship.id for ship in ships]
    if ship_ids:
        for pos in range(0, len(ship_ids), 1000):
            for code, name in await session.execute(select(
                JstShipmentItem.sku_id, JstShipmentItem.name
            ).where(JstShipmentItem.shipment_id.in_(ship_ids[pos:pos + 1000]))):
                code = str(code or "").strip()
                if code and name and code not in names:
                    names[code] = name
    if codes:
        for sku_id, sku_code, name in await session.execute(select(
            Sku.id, Sku.sku_code, Sku.name
        ).where(Sku.deleted_at.is_(None), Sku.sku_code.in_(codes))):
            code = str(sku_code or "").strip()
            if not code:
                continue
            sku_ids.setdefault(code, sku_id)
            if name and code not in names:
                names[code] = name

    groups = {}
    priced_orders = set()
    for root in roots:
        root_rates = rates.get(str(root)) or {}
        if not root_rates:
            continue
        priced_orders.add(root)
        extra, _estimated = charges.get(root, (None, None))
        basis, extra_amount = _freight_basis(extra)
        extra_text = (str(extra) if basis == "extra" else None)
        extra_key = _amount_text(extra_amount) if extra_amount is not None else ""

        order_date = ""
        dates = [
            str((ship.raw or {}).get("created") or "").strip()[:10]
            for ship in by_root[root]
            if len(str((ship.raw or {}).get("created") or "").strip()) >= 10
            and str((ship.raw or {}).get("created") or "").strip()[4:5] == "-"
        ]
        if dates:
            order_date = min(dates)
        if not order_date:
            payload = payloads.get(by_root[root][0].o_id) or {}
            if payload.get("ordered_at"):
                try:
                    order_date = to_business(datetime.fromisoformat(
                        str(payload["ordered_at"]))).date().isoformat()
                except ValueError:
                    pass
        if not order_date:
            io_date = by_root[root][0].io_date
            order_date = to_business(io_date).date().isoformat() if io_date else ""

        for code, prices in root_rates.items():
            code = str(code or "").strip()
            if not code:
                continue
            for price in prices:
                if price is None or price <= 0:
                    continue
                price_text = _amount_text(price)
                key = (code, price_text, basis, extra_key)
                group = groups.setdefault(key, dict(
                    sku_code=code,
                    sku_name=names.get(code) or code,
                    sku_id=sku_ids.get(code),
                    unit_price=price_text,
                    extra_freight=extra_text,
                    freight_basis=basis,
                    orders={},
                ))
                group["orders"][str(root)] = order_date

    items = []
    for group in groups.values():
        orders = group.pop("orders")
        group.update(count=len(orders), last_date=max(orders.values()))
        if not summary_only:
            order_list = sorted(
                (dict(id=oid, date=date) for oid, date in orders.items()),
                key=lambda item: (item["date"], item["id"]),
                reverse=True,
            )
            group.update(last_order_id=order_list[0]["id"], orders=order_list)
        items.append(group)
    items.sort(key=lambda row: (row["last_date"], row["sku_code"], Decimal(row["unit_price"])), reverse=True)
    return dict(items=items, order_count=len(priced_orders))
