"""按出库单建单日展示聚水潭净业绩，按实际账单及产品成本估算毛利。"""
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from sqlalchemy import select

from app.core.data_scope import scoped_owner_ids
from app.modules.customer.model import Customer
from app.modules.order.jst_freight import matches
from app.modules.pricing.model import ProductCost
from app.modules.product.model import Sku
from app.modules.shipment.model import JstFreightBill, JstShipment, JstShipmentItem
from app.modules.shipment.service import (
    _board_amounts, _board_created_column, _board_date_filters, _board_filters,
    _board_time, _missing_board_dates,
)
from app.modules.user.model import User


async def margin_report(session, *, date_from: date, date_to: date, user) -> dict:
    start = datetime.combine(date_from, time.min)
    end = datetime.combine(date_to + timedelta(days=1), time.min)
    owners = await scoped_owner_ids(session, user)
    scope = _board_filters(owners)
    ships = (await session.scalars(select(JstShipment).where(
        *scope, *_board_date_filters(start, end)).order_by(JstShipment.id))).all()
    net, first, refunds = await _board_amounts(session, ships)
    customer_ids = {s.customer_id for s in ships if s.customer_id}
    owner_ids = {s.sales_owner_id for s in ships if s.sales_owner_id}
    names = dict((await session.execute(select(Customer.id, Customer.name).where(
        Customer.id.in_(customer_ids), Customer.deleted_at.is_(None)))).all()) if customer_ids else {}
    users = dict((await session.execute(select(User.id, User.name).where(
        User.id.in_(owner_ids)))).all()) if owner_ids else {}
    old = set((await session.scalars(select(JstShipment.customer_id).where(
        *scope, JstShipment.customer_id.in_(customer_ids), _board_created_column() < _board_time(start),
        _board_created_column() > "").distinct())).all()) if customer_ids else set()
    new = sorted(names.keys() - old)

    costs = {}
    bills = {}
    for offset in range(0, len(ships), 3000):
        batch = ships[offset:offset+3000]
        items = (await session.scalars(select(JstShipmentItem).where(
            JstShipmentItem.shipment_id.in_([s.id for s in batch])))).all()
        prices = {}
        if items:
            for code, price, currency in await session.execute(select(Sku.sku_code, ProductCost.factory_cost, ProductCost.currency)
                    .join(ProductCost, ProductCost.sku_id == Sku.id)
                    .where(Sku.sku_code.in_({i.sku_id for i in items if i.sku_id}),
                           ProductCost.effective_from <= date_to, ProductCost.stopped_at.is_(None),
                           (ProductCost.effective_to.is_(None) | (ProductCost.effective_to >= date_to)))
                    .order_by(ProductCost.effective_from.desc(), ProductCost.id.desc())):
                prices.setdefault(code, price if currency == "CNY" else None)
        for item in items:
            cost = prices.get(item.sku_id)
            total = costs.get(item.shipment_id, Decimal(0))
            costs[item.shipment_id] = (total + cost * item.qty
                if total is not None and cost is not None and item.qty is not None else None)
        bills.update({b.io_id: b for b in (await session.scalars(select(JstFreightBill).where(
            JstFreightBill.io_id.in_([s.io_id for s in batch])))).all()})

    customers, sellers, details = {}, {}, []
    missing = 0
    for s in ships:
        refund = refunds.get(s.id, Decimal(0))
        later = first.get(s.o_id, s.id) != s.id
        sales = net[s.id] + refund if s.id in net else (Decimal(0) if later else None)
        cost = costs.get(s.id)
        bill = bills.get(s.io_id)
        freight = bill.amount if bill and matches(s, bill) else None
        gross = None if None in (sales, cost, freight) else sales - refund - cost - freight
        missing += int(gross is None)
        amounts = dict(sales=sales, cost=cost, freight=freight, refund=refund, gross=gross)
        details.append(dict(name=str(s.io_id), count=1, **amounts))
        for table, key, label in (
            (customers, s.customer_id, names.get(s.customer_id)),
            (sellers, s.sales_owner_id, users.get(s.sales_owner_id)),
        ):
            row = table.setdefault(key, dict(name=label or "未归属", count=0))
            row["count"] += 1
            for field, value in amounts.items():
                current = row.get(field, Decimal(0))
                row[field] = current + value if current is not None and value is not None else None

    def render(rows):
        result = []
        for row in rows:
            rate = round(row["gross"] / row["sales"], 4) if row["sales"] and row["gross"] is not None else None
            result.append({**{k: float(v) if isinstance(v, Decimal) else v for k, v in row.items()},
                           "margin_rate": float(rate) if rate is not None else None})
        return sorted(result, key=lambda r: (r["gross"] is not None, r["gross"] or 0), reverse=True)

    return {
        "period": {"date_from": date_from.isoformat(), "date_to": date_to.isoformat()},
        "shipment_count": len(ships), "missing_margin_count": missing,
        "missing_created_count": await _missing_board_dates(session, owners),
        "new_customer_count": len(new),
        "new_customers": [{"id": cid, "name": names[cid]} for cid in new[:20]],
        "refund_total": float(sum(refunds.values())),
        "by_customer": render(customers.values()), "by_owner": render(sellers.values()),
        "by_shipment": render(details)[:50],
        "note": "按出库单建单日统计，含待出库。原单应付和已确认售后归首张有效单，分批成本按各批计算。毛利＝销售－退款－出厂成本－实际账单运费。缺金额、成本或账单时对应项显示待核实。新客户按首次有效建单计算。",
    }
