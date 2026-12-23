"""按同客户最近一次相同 SKU 的聚水潭订单对比，独立于报价关联。"""
from decimal import Decimal, InvalidOperation

from sqlalchemy import func, select

from app.core.timebase import to_business
from app.modules.order.jst_order_read import assigned_orders_stmt
from app.modules.order.jst_order_store import JstOrder, confirmed_outbound_filters, shipment_order_key
from app.modules.shipment.model import JstShipment as Batch


def _valid(payload):
    if any(tag in (payload.get('order_type') or '') for tag in ('补发', '换货', '退货')):
        return False
    return not (payload.get('unsupported_currency') or payload.get('is_split')
                or payload.get('status') in ('Cancelled', 'SentCancelled', 'Delete'))


def _goods(payload):
    goods = {}
    for line in payload.get('items') or []:
        sku = str(line.get('sku') or '').strip()
        if not sku or line.get('bundle') or line.get('gift') not in (False, 0, '0', None):
            continue
        try:
            qty = Decimal(str(line.get('quantity')))
        except InvalidOperation:
            continue
        if not qty.is_finite() or qty <= 0:
            continue
        try:
            price = Decimal(str(line.get('price')))
        except InvalidOperation:
            price = None
        if price is not None and (not price.is_finite() or price < 0):
            price = None
        prev = goods.get(sku)
        if prev:
            qty += prev[0]
            if prev[1] != price:
                price = None
        goods[sku] = (qty, price)
    return goods


async def repeat_info(session, order, customer_id, owner_ids):
    if not order or not customer_id or not order.ordered_at or not _valid(order.payload):
        return None
    key = shipment_order_key()
    roots = (select(key).outerjoin_from(Batch, JstOrder, JstOrder.order_id == Batch.o_id)
             .where(*confirmed_outbound_filters(), key.is_not(None)).group_by(key)
             .having(func.min(Batch.customer_id) == customer_id, func.max(Batch.customer_id) == customer_id,
                     func.count(Batch.customer_id) == func.count(Batch.id)))
    if owner_ids is not None:
        roots = roots.having(func.min(Batch.o_id) == key, func.max(Batch.o_id) == key,
                             key.in_(assigned_orders_stmt(owner_ids)))
    stmt = (select(JstOrder.order_id, JstOrder.ordered_at, JstOrder.payload)
            .where(JstOrder.order_id.in_(roots), JstOrder.order_id != order.order_id,
                   JstOrder.ordered_at < order.ordered_at)
            .order_by(JstOrder.ordered_at.desc(), JstOrder.order_id.desc()))
    current = _goods(order.payload)
    matches = []
    found = False
    offset = 0
    while True:
        page = (await session.execute(stmt.limit(100).offset(offset))).all()
        for oid, date, payload in page:
            if not _valid(payload):
                continue
            found = True
            for sku, (qty, price) in _goods(payload).items():
                if sku not in current:
                    continue
                n, p = current.pop(sku)
                matches.append(dict(sku=sku, order_id=str(oid), date=to_business(date).strftime('%Y-%m-%d'),
                                    previous_qty=str(qty), qty=str(n), qty_change=str(n-qty),
                                    previous_price=str(price) if price is not None else None,
                                    price=str(p) if p is not None else None,
                                    price_change=str(p-price) if p is not None and price is not None else None))
            if not current:
                break
        if len(page) < 100 or (found and not current):
            break
        offset += len(page)
    return {'matches': matches} if found else None


async def order_indicators(session, user, owners, ids=None):
    """按原单批量查询。工作台仅检查最近 100 笔可见出库订单。"""
    from collections import defaultdict
    from app.modules.customer.model import Customer
    from app.modules.order.jst_quotes import resolve
    from app.modules.quote.model import Quote

    key = shipment_order_key()
    grouped = (select(key.label('oid'), func.min(Batch.customer_id).label('cid'),
                      func.min(Batch.io_date).label('shipped'))
               .outerjoin_from(Batch, JstOrder, JstOrder.order_id == Batch.o_id)
               # Check the customer before grouping. A deleted/missing customer must
               # invalidate the entire root, not silently drop just one shipment.
               .outerjoin(Customer, (Customer.id == Batch.customer_id) & Customer.deleted_at.is_(None))
               .where(*confirmed_outbound_filters(), key.is_not(None))
               .group_by(key)
               .having(func.count(Customer.id) == func.count(Batch.id),
                       func.min(Batch.customer_id) == func.max(Batch.customer_id)))
    if owners is not None:
        grouped = grouped.having(key.in_(assigned_orders_stmt(owners)),
                                 func.min(Batch.o_id) == key, func.max(Batch.o_id) == key)
    roots = grouped.subquery()
    visible = select(JstOrder, roots.c.cid).join(roots, roots.c.oid == JstOrder.order_id)
    targets = (visible.where(JstOrder.order_id.in_(ids)) if ids is not None else
               visible.order_by(roots.c.shipped.desc(), JstOrder.order_id.desc()).limit(100))
    rows = [(o, cid) for o, cid in (await session.execute(targets)).all()
            if o.ordered_at and _valid(o.payload)]
    if not rows:
        return {}
    customers = {cid for _, cid in rows}
    quoted = set()
    if user.has('quote:view'):
        q = select(Quote.customer_id).where(Quote.customer_id.in_(customers), Quote.deleted_at.is_(None),
                                            Quote.status == 'accepted')
        if owners is not None:
            q = q.where(Quote.owner_id.in_(owners))
        quoted = set((await session.scalars(q.distinct())).all())
    history = defaultdict(list)
    if ids is not None:
        stmt = visible.where(roots.c.cid.in_(customers)).order_by(JstOrder.ordered_at.desc(), JstOrder.order_id.desc())
        for prev, cid in (await session.execute(stmt)).all():
            if prev.ordered_at and _valid(prev.payload):
                history[cid].append((prev.ordered_at, _goods(prev.payload)))
    result = {}
    for order, cid in rows:
        reason = None
        quote = None
        if cid in quoted or (order.quote_version_id and user.has('quote:view')):
            link = await resolve(session, order.order_id, user=user)
            if link['linked']:
                if link['linked'].get('discount_alert') or link['linked'].get('discount_review'):
                    reason = '优惠待核对'
                if link['linked'].get('lower_prices'):
                    reason = '成交单价低于报价'
                quote = '报价待核对' if reason else '报价已关联'
            else:
                choices = [c for c in link['candidates'] if c['goods_match'] and not c['already_used']
                           and not c['accepted_later'] and not c['special']]
                if choices:
                    reason = ('多份报价符合' if len(choices) > 1 else
                              '优惠待核对' if choices[0].get('discount_alert') or choices[0].get('discount_review') else
                              '单价待核对' if not choices[0]['prices_match'] else
                              '应付待核对' if not choices[0]['amount_match'] else None)
                    quote = '报价待核对' if reason else '待关联报价'
        if ids is None:
            if reason:
                result[str(order.order_id)] = dict(reason=reason)
            continue
        remaining = _goods(order.payload)
        changes = []
        count = 0
        for date, goods in history[cid]:
            if date >= order.ordered_at:
                continue
            count += 1
            for sku in sorted(remaining.keys() & goods.keys()):
                _, price = remaining.pop(sku)
                _, old = goods[sku]
                changes.append(dict(sku=sku, previous=str(old) if old is not None else None,
                                    price=str(price) if price is not None else None))
        result[str(order.order_id)] = dict(count=count, changes=changes, quote=quote, reason=reason)
    return result
