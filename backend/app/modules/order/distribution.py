"""Distribution tab, grouped by the upstream partner ID after original-order filtering."""
from collections import defaultdict
from decimal import Decimal

from sqlalchemy import select

from app.core.timebase import to_business
from app.modules.analytics.customer_margin import financials, shipment_costs
from .sku_margin import has_zero_cost_sale
from app.modules.shipment.outbound_cost import fee_codes, actual_web_totals
from app.modules.analytics.performance_snapshot import grouped_amounts
from app.modules.shipment.model import JstDrpPartner, JstShipment
from .jst_order_read import SERVICE_TYPES
from .jst_order_store import JstOrder, grouped_outbound, shipment_order_key


def service_type(*types):
    return any(part.strip() in SERVICE_TYPES for value in types for part in (value or '').split(','))


def total(rows, field):
    values = [r[field] for r in rows]
    return None if None in values else str(sum(map(Decimal, values), Decimal(0)))


async def distributor_summary(session, listing, owners, cancelled, keyword, page, size, *,
                              summary_only=False, detail_code=None, refresh_roots=None):
    keys = (await session.execute(listing.order_by(listing.selected_columns.ordered_at.desc(),
                                                   listing.selected_columns.record_id.desc()))).all()
    groups = {}
    term = (keyword or '').strip().casefold()
    count = 0
    visible = set()
    detail = detail_code is not None
    # Keep whole original orders together and avoid repeated joins on small slices.
    batch_size = 6000
    selected = {}
    for pos in range(0, len(keys), batch_size):
        part = keys[pos:pos + batch_size]
        roots = [k.record_id for k in part]
        stmt = grouped_outbound(roots, owner_ids=owners, include_cancelled=cancelled)
        batches = defaultdict(list)
        # Resolve partners without fetching the raw shipment payload for every page.
        slim = stmt.with_only_columns(shipment_order_key(), JstShipment.o_id,
                                      JstShipment.drp_co_id_from).order_by(None)
        for row in await session.execute(slim):
            batches[row[0]].append(row)
        ids = set(roots) | {b.o_id for rows in batches.values() for b in rows}
        fields = select(JstOrder.order_id, JstOrder.payload['distributor_id'].as_string(),
                        JstOrder.payload['distributor_name'].as_string()).where(JstOrder.order_id.in_(ids))
        metadata = {oid: dict(distributor_id=code, distributor_name=name)
                    for oid, code, name in await session.execute(fields)}
        indexed = {}
        for root, rows in batches.items():
            sources = [metadata.get(i, {}) for i in {root, *(b.o_id for b in rows)}]
            codes = {str(v).strip() for v in [*(b.drp_co_id_from for b in rows),
                     *(m.get('distributor_id') for m in sources)] if v and str(v).strip() not in ('', '0')}
            names = {m['distributor_name'] for m in sources if m.get('distributor_name')}
            code = next(iter(codes)) if len(codes) == 1 else None
            indexed[root] = (code, next(iter(names)) if code and len(names) == 1 else None)
        partners = dict((await session.execute(select(JstDrpPartner.drp_co_id, JstDrpPartner.name)
                         .where(JstDrpPartner.drp_co_id.in_({c for c, _ in indexed.values() if c})))).all())
        for key in part:
            root = key.record_id
            if root not in indexed:
                continue
            code, name = indexed[root]
            label = (partners.get(code) if refresh_roots is None else None) or name or ('名称待同步' if code else '分销商待核实')
            if term and not any(term in str(x).casefold() for x in (code or '', label, root)):
                continue
            if detail:
                if (code or '') != detail_code:
                    continue
                count += 1
                if (page - 1) * size < count <= page * size:
                    selected[root] = groups.setdefault(code, dict(orders=[]))
                continue
            count += 1
            if code not in groups:
                if (page - 1) * size <= len(groups) < page * size:
                    visible.add(code)
                groups[code] = dict(code=code, name=label, orders=[])
            if code in visible:
                selected[root] = groups[code]
                if refresh_roots is not None:
                    selected[root] = dict(code=code, name=label, orders=groups[code]['orders'])
    await calculate_groups(session, selected, owners, cancelled, refresh_roots)
    if detail:
        return dict(items=next(iter(groups.values()))['orders'] if groups else [], total=count)
    return summarize(groups, page, size, summary_only, count)


async def calculate_groups(session, selected, owners, cancelled, refresh_roots=None):
    roots = list(selected)
    for pos in range(0, len(roots), 2000):
        part = roots[pos:pos + 2000]
        batches = defaultdict(list)
        stmt = grouped_outbound(part, owner_ids=owners, include_cancelled=cancelled)
        for root, batch in await session.execute(stmt):
            batches[root].append(batch)
        ships = [s for rows in batches.values() for s in rows]
        if not ships:
            continue
        async def load(db, pending):
            if refresh_roots is not None:
                from app.modules.shipment.service import _board_amounts
                return await _board_amounts(db, pending)
            ids = {s.id for s in pending}
            return await grouped_amounts(db, [rows for rows in batches.values() if rows[0].id in ids])

        net, first, refunds, costs, fees, personal, adjustments, reports = await financials(
            session, ships, load, load_costs=shipment_costs)
        unverified = set()
        codes = await fee_codes(session)
        zero_sales = [s for s in ships if s.id not in reports and has_zero_cost_sale(s, codes)]
        if zero_sales:
            verified = await actual_web_totals(session, zero_sales)
            unverified = {s.id for s in zero_sales if s.id not in verified}
        for root in part:
            rows = batches[root]
            if not rows:
                continue
            group = selected[root]
            if 'shops' in group:
                for ship in rows:
                    label = (ship.shop_name or '').strip()
                    key = ship.shop_id or label
                    if key and not group['shops'].get(key):
                        group['shops'][key] = label
            if 'latest_order' in group and not group['orders']:
                group.update(latest_order=str(root), shop=rows[0].shop_name,
                             staff=rows[0].sales_staff_name, latest_buyer=rows[0].shop_buyer_id)
            # The board excludes service batches. Do not let one hide a sale in a mixed root.
            sale_rows = [s for s in rows if not service_type(s.order_type)]
            amounts = [net.get(s.id, Decimal(0) if first.get(s.o_id, s.id) != s.id else None) for s in sale_rows]
            sales = None if not amounts or None in amounts else sum(amounts)
            goods = [costs.get(s.id) for s in rows]
            freight = [fees.get(s.id) for s in rows]
            report = reports.get(rows[0].id) if len(rows) == 1 else None
            product_gross = report['product_gross'] if report else (
                None if sales is None or None in goods else sales - sum(goods))
            # Do not turn a fully refunded order or a free gift into missing sales.
            if (sales is not None and sales > 0
                    and any(ship.id in unverified for ship in rows)):
                if 'missing_cost' in group:
                    group['zero_cost'] = True
                product_gross = None
            gross = None if product_gross is None or None in freight else product_gross - sum(freight)
            group['orders'].append(dict(id=str(root), batches=len(rows), service_only=not sale_rows,
                date=to_business(rows[0].io_date).date().isoformat(),
                net=None if sales is None else str(sales), gross=None if gross is None else str(gross),
                refund=str(sum(refunds.get(s.id, Decimal(0)) for s in rows))))
            if len(rows) == 1 and rows[0].id in adjustments:
                group['orders'][-1]['cost_adjustment'] = adjustments[rows[0].id]
            group['orders'][-1]['product_gross'] = None if product_gross is None else str(product_gross)
            if 'missing_cost' in group:
                group['orders'][-1]['freight'] = None if None in freight else str(sum(freight))
                group['missing_cost'] += goods.count(None)
                group['missing_freight'] += freight.count(None)
            if refresh_roots is not None:
                group['orders'][-1].update(first_at=to_business(rows[0].io_date).isoformat(), source_name=group['name'])
                for field, values in (('cost', costs), ('freight', fees)):
                    parts = [values.get(s.id) for s in rows]
                    unknown = field == 'cost' and any(ship.id in unverified for ship in rows) and sales is not None and sales > 0
                    group['orders'][-1][field] = None if unknown or None in parts else str(sum(parts))


def summarize(groups, page, size, summary_only, count):
    items = list(groups.values())[(page-1)*size:page*size]
    for item in items:
        sales = [r for r in item['orders'] if not r.get('service_only')]
        item['service_count'] = len(item['orders']) - len(sales)
        for field in ('net', 'gross', 'refund', 'product_gross'):
            relevant = item['orders'] if field == 'refund' else sales
            item[field] = total(relevant, field) if relevant else None
            if item[field] is None and relevant:
                known = [Decimal(r[field]) for r in relevant if r[field] is not None]
                item[field + '_missing'] = len(relevant) - len(known)
                item[field + '_known'] = str(sum(known)) if known else None
        if summary_only:
            rows = item.pop('orders')
            if 'latest_order' in item:
                shops = item['shops']
                item['shops'] = [label or f'店铺 {key}' for key, label in shops.items()]
                item['freight'] = total(rows, 'freight')
                item.update(batch_count=sum(r['batches'] for r in rows),
                            refund_count=sum(Decimal(r['refund']) != 0 for r in rows))
            item.update(count=len(rows), latest=rows[0]['date'] if rows else None)
    return dict(items=items, total=len(groups), count=count)


async def customer_overview(session, roots, owners, cancelled):
    # Use the same original orders as the list, independently of its pagination.
    ids = (await session.scalars(select(roots.c.record_id))).all()
    result = {}
    for field in ('net', 'refund', 'product_gross'):
        result[field] = Decimal(0)
        result[field + '_missing'] = 0
    for pos in range(0, len(ids), 2000):
        chunk = ids[pos:pos + 2000]
        bucket = dict(orders=[], missing_cost=0, missing_freight=0)
        await calculate_groups(session, dict.fromkeys(chunk, bucket), owners, cancelled)
        for field in ('net', 'refund', 'product_gross'):
            values = [Decimal(r[field]) for r in bucket['orders'] if r[field] is not None]
            result[field] += sum(values)
            result[field + '_missing'] += len(chunk) - len(values)
    for field in ('net', 'refund', 'product_gross'):
        result[field] = None if ids and result[field + '_missing'] == len(ids) else str(result[field])
    return result


async def customer_listing(session, listing, batches, view, key, owners, cancelled, page, size, *, overview=False, include_overview=False):
    """Group visible business roots without changing attribution or distribution rules."""
    from sqlalchemy import func, literal, case, cast, String
    from app.modules.customer.model import Customer

    b = batches.c
    single_customer = func.count(func.distinct(b.customer)) == 1
    customer = func.min(b.customer)
    single_buyer = ((func.count(b.buyer) == func.count()) &
                    (func.count(func.distinct(b.buyer)) == 1))
    # A missing or contradictory identity must never merge unrelated orders.
    fallback = literal('order:') + cast(b.order_key, String)
    code = case(
        (single_customer, literal('customer:') + cast(customer, String)),
        ((func.count(b.customer) == 0) & single_buyer, literal('buyer:') + func.min(b.buyer)),
        else_=fallback)
    grouped = listing
    if view != 'all':
        grouped = grouped.having(single_customer if view == 'customers' else ~single_customer)
    if key is not None:
        grouped = grouped.having(code == key)
        if not overview:
            return grouped
    roots = grouped.add_columns(code.label('code'), customer.label('customer'),
                                func.max(b.account).label('account')).cte()
    if overview and key is None:
        return await customer_overview(session, roots, owners, cancelled)
    # Page by identity first. Only load orders for the displayed customers.
    accounts = select(roots.c.code, func.max(roots.c.ordered_at).label('latest'),
                      func.max(roots.c.record_id).label('tie')).group_by(roots.c.code)
    visible = accounts.order_by(accounts.selected_columns.latest.desc(),
                                accounts.selected_columns.tie.desc()).offset((page-1)*size).limit(size).cte()
    # One statement shares the filtered roots between totals and the page.
    # Preserve totals even when a concurrent claim empties the last page.
    from sqlalchemy import true
    totals = select(func.count(func.distinct(roots.c.code)).label("total"),
                    func.count().label("count")).select_from(roots).cte()
    page_rows = (select(roots, visible.c.latest, visible.c.tie)
                 .join(visible, visible.c.code == roots.c.code)).cte()
    source = page_rows
    if include_overview:
        # Only fold small result sets into a single pass. Large histories retain
        # the paginated path and the independent chunked overview.
        source = (select(roots, visible.c.latest, visible.c.tie)
                  .select_from(roots.join(totals, true()).outerjoin(visible, visible.c.code == roots.c.code))
                  .where((totals.c["count"] <= 5000) | visible.c.code.is_not(None))).cte()
    stmt = (select(source, totals.c.total, totals.c["count"].label("order_count"), Customer.name.label('customer_name'))
            .select_from(totals.outerjoin(source, true()))
            .outerjoin(Customer, (Customer.id == source.c.customer) & Customer.deleted_at.is_(None))
            .order_by(source.c.latest.desc(), source.c.tie.desc(),
                      source.c.ordered_at.desc(), source.c.record_id.desc()))
    groups, selected = {}, {}
    other = dict(orders=[], missing_cost=0, missing_freight=0)
    total = count = 0
    for row in await session.execute(stmt):
        total, count = row.total, row.order_count
        if row.record_id is None:
            continue
        if row.tie is None:
            selected[row.record_id] = other
            continue
        name = (row.customer_name or '客户名称待核实') if row.code.startswith('customer:') else (
            row.account or '买家账号待核实')
        selected[row.record_id] = groups.setdefault(row.code, dict(code=row.code, name=name, orders=[], latest_order=None, shops={},
                                                                 missing_cost=0, missing_freight=0))
    await calculate_groups(session, selected, owners, cancelled)
    summary = {}
    if include_overview and count <= 5000:
        orders = [order for g in [other, *groups.values()] for order in g['orders']]
        for field in ('net', 'refund', 'product_gross'):
            values = [Decimal(r[field]) for r in orders if r[field] is not None]
            summary[field] = str(sum(values)) if values or not count else None
            summary[field + '_missing'] = count - len(values)
    result = summarize(groups, 1, size, True, count)
    result['total'] = total
    if summary:
        result['overview'] = summary
    return result
