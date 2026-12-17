"""Distribution tab, grouped by the upstream partner ID after original-order filtering."""
from collections import defaultdict
from decimal import Decimal

from sqlalchemy import select

from app.core.timebase import to_business
from app.modules.analytics.customer_margin import shipment_costs, snapshot_amounts
from app.modules.shipment.model import JstDrpPartner
from .jst_order_store import JstOrder, grouped_outbound


def total(rows, field):
    values = [r[field] for r in rows]
    return None if None in values else str(sum(map(Decimal, values), Decimal(0)))


async def distributor_summary(session, listing, owners, cancelled, keyword, page, size):
    keys = (await session.execute(listing.order_by(listing.selected_columns.ordered_at.desc(),
                                                   listing.selected_columns.record_id.desc()))).all()
    groups = {}
    term = (keyword or '').strip().casefold()
    for pos in range(0, len(keys), 500):
        part = keys[pos:pos + 500]
        roots = [k.record_id for k in part]
        stmt = grouped_outbound(roots, owner_ids=owners, include_cancelled=cancelled)
        batches = defaultdict(list)
        for root, batch in await session.execute(stmt):
            batches[root].append(batch)
        ids = set(roots) | {b.o_id for rows in batches.values() for b in rows}
        metadata = dict((await session.execute(select(JstOrder.order_id, JstOrder.payload)
                                               .where(JstOrder.order_id.in_(ids)))).all())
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
        selected = {}
        for key in part:
            root = key.record_id
            if root not in indexed:
                continue
            code, name = indexed[root]
            label = partners.get(code) or name or ('名称待同步' if code else '分销商待核实')
            if term and not any(term in str(x).casefold() for x in (code or '', label, root)):
                continue
            group = groups.setdefault(code, dict(code=code, name=label, orders=[]))
            selected[root] = group
        ships = [s for root in selected for s in batches[root]]
        if not ships:
            continue
        net, first, refunds = await snapshot_amounts(session, ships)
        costs, fees, _ = await shipment_costs(session, ships)
        for root, group in selected.items():
            rows = batches[root]
            amounts = [net.get(s.id, Decimal(0) if first.get(s.o_id, s.id) != s.id else None) for s in rows]
            sales = None if None in amounts else sum(amounts)
            expenses = [v for s in rows for v in (costs.get(s.id), fees.get(s.id))]
            gross = None if sales is None or None in expenses else sales - sum(expenses)
            group['orders'].append(dict(id=str(root), batches=len(rows),
                date=to_business(rows[0].io_date).date().isoformat(),
                net=None if sales is None else str(sales), gross=None if gross is None else str(gross),
                refund=str(sum(refunds.get(s.id, Decimal(0)) for s in rows))))
    items = list(groups.values())[(page-1)*size:page*size]
    for item in items:
        for field in ('net', 'gross', 'refund'):
            item[field] = total(item['orders'], field)
    return dict(items=items, total=len(groups), count=sum(len(g['orders']) for g in groups.values()))
