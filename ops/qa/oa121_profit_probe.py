"""Offline cross-check. Costs are supplied separately, never inferred from the seven report cells."""
from decimal import Decimal
from app.modules.order.jst_sales_review import money, reconcile


def compare(records, report, costs):
    verified = reconcile(records, report)
    rows = {}
    for members in records.values():
        for oid in members:
            sales = money(verified[oid]['amount']) if oid in verified else None
            cost = money(costs[oid]) if costs.get(oid) is not None else None
            if cost is not None and cost < 0:
                raise ValueError('invalid fixture cost')
            rows[oid] = dict(sales=sales, cost=cost,
                             report_gross=sales-cost if None not in (sales, cost) else None)
    return rows


def sample():
    records = {'demo': {7173450: dict(status='Sent', currency='CNY', shop_id='demo',
                                      items=[dict(quantity='2875')])},
               'missing': {2: dict(status='Sent', currency='CNY', shop_id='demo',
                                   items=[dict(quantity='1')])}}
    # The adjustment is synthetic and does not describe the real order.
    report = [['demo', '7173450', '2875', '90662.50', '90562.50', '-100.00', '0']]
    return records, report, {7173450: Decimal('84812.50')}


if __name__ == '__main__':
    print(compare(*sample()))


def check_report(records, rows):
    """Reject ambiguous groups. Never allocate report-level cost across child orders."""
    from decimal import InvalidOperation
    import re
    def clean(cell):
        if isinstance(cell, str) and re.fullmatch(r'-?[0-9]{1,3}(?:,[0-9]{3})+(?:[.][0-9]+)?', cell):
            return cell.replace(',', '')
        return cell
    reviewed = reconcile(records, [
        [*r['review'][:2], *map(clean, r['review'][2:])] for r in rows
    ])
    result = {oid: None for group in records.values() for oid in group}
    for row in rows:
        ref, representative, *_ = row['review']
        group = records.get(ref, {})
        if len(group) != 1:
            continue
        oid = next(iter(group))
        if oid not in reviewed or str(oid) != representative:
            continue
        try:
            cost = Decimal(row['salesCost'])
            gross = Decimal(row['grossProfit'])
        except (InvalidOperation, TypeError, KeyError):
            continue
        sale = money(reviewed[oid]['amount'])
        if cost.is_finite() and gross.is_finite() and cost >= 0 and sale-cost == gross:
            result[oid] = dict(sales=sale, report_cost=cost, report_gross=gross)
    return result
