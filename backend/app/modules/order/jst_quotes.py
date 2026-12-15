"""Connect a confirmed outbound group to an accepted CRM quote, without creating an order."""
from collections import defaultdict
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy import select

from app.core.timebase import to_business
from app.core.data_scope import scoped_owner_ids
from app.core.errors import AppError, ErrorCode
from app.modules.customer.model import Customer
from app.modules.order.jst_order_store import JstOrder, grouped_outbound
from app.modules.order.model import SalesOrder
from app.modules.quote.model import Quote, QuoteItem, QuoteVersion


def quantities(lines):
    totals = defaultdict(Decimal)
    for code, qty in lines:
        code = str(code or '').strip()
        try:
            qty = Decimal(str(qty))
        except InvalidOperation:
            return None
        if not code or not qty.is_finite() or qty <= 0:
            return None
        totals[code] += qty
    return dict(totals) or None


def priced_quantities(lines):
    result = defaultdict(Decimal)
    for code, qty, price in lines:
        if not str(code or '').strip() or price is None:
            return None
        try:
            unit_price = Decimal(str(price))
            count = Decimal(str(qty))
        except InvalidOperation:
            return None
        if not unit_price.is_finite() or unit_price < 0 or not count.is_finite() or count <= 0:
            return None
        result[str(code).strip(), unit_price] += count
    return dict(result) or None


def unavailable():
    raise AppError(ErrorCode.NOT_FOUND, '未找到可关联的订单或报价', 404)


async def resolve(session, root, *, user=None, confirm=None, automatic=False):
    """Only sync runs automatic matching. A scoped reader never narrows the uniqueness test."""
    if (user is None) != automatic or (automatic and confirm is not None):
        unavailable()
    owners = await scoped_owner_ids(session, user) if user else None
    query = select(JstOrder).where(JstOrder.order_id == root)
    writing = automatic or confirm is not None
    if writing:
        query = query.with_for_update().execution_options(populate_existing=True)
    order = await session.scalar(query)
    empty = {'linked': None, 'candidates': []}
    if not order or order.payload.get('original_order_id'):
        return empty
    p = order.payload
    if p.get('unsupported_currency') or p.get('status') in ('Cancelled', 'SentCancelled', 'Delete'):
        return empty
    if p.get('is_split'):
        return empty
    batches = [b for _, b in (await session.execute(grouped_outbound([root], include_cancelled=False))).all()]
    customers = {b.customer_id for b in batches}
    if owners is not None:
        # Order detail suppresses parent snapshots for scoped split-order readers.
        if any(b.o_id != root for b in batches):
            return empty
        visible = (await session.execute(grouped_outbound([root], owner_ids=owners, include_cancelled=False))).all()
        if {b.id for _, b in visible} != {b.id for b in batches}:
            return empty
    if not batches:
        return empty
    if len(customers) != 1 or None in customers:
        if p.get('channel') == '供销分销':
            return empty
        return {**empty, 'notice': '请先核对出库批次的客户归属，再关联报价。'}
    customer = customers.pop()
    if not await session.scalar(select(Customer.id).where(Customer.id == customer, Customer.deleted_at.is_(None))):
        return empty
    linked = order.quote_version_id
    if linked and order.quote_customer_id != customer:
        return empty
    if not linked:
        ids = {str(root), *(str(b.o_id) for b in batches)}
        if await session.scalar(select(SalesOrder.id).where(SalesOrder.jst_o_id.in_(ids)).limit(1)):
            return empty
    stmt = (select(Quote, QuoteVersion).join(QuoteVersion, QuoteVersion.quote_id == Quote.id)
            .where(Quote.customer_id == customer, Quote.deleted_at.is_(None),
                   QuoteVersion.currency == 'CNY', QuoteVersion.accepted_at.is_not(None)))
    if linked:
        stmt = stmt.where(QuoteVersion.id == linked)
    else:
        stmt = stmt.where(Quote.status == 'accepted', Quote.current_version_id == QuoteVersion.id)
    if owners is not None:
        stmt = stmt.where(Quote.owner_id.in_(owners))
    if writing:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    pairs = (await session.execute(stmt.order_by(Quote.id))).all()
    if not pairs:
        return empty
    versions = [v.id for _, v in pairs]
    used = set((await session.scalars(select(JstOrder.quote_version_id).where(
        JstOrder.quote_version_id.in_(versions), JstOrder.order_id != root))).all())
    used.update((await session.scalars(select(SalesOrder.quote_version_id).where(
        SalesOrder.quote_version_id.in_(versions)))).all())
    lines = defaultdict(list)
    for vid, code, qty, price in (await session.execute(select(
            QuoteItem.quote_version_id, QuoteItem.sku_code_snapshot, QuoteItem.quantity, QuoteItem.quoted_price
    ).where(QuoteItem.quote_version_id.in_(versions)))).all():
        lines[vid].append((code, qty, price))
    source = p.get('items') or []
    items = quantities((i.get('sku'), i.get('quantity')) for i in source)
    priced = priced_quantities((i.get('sku'), i.get('quantity'), i.get('price')) for i in source)
    special = any(i.get('bundle') or i.get('gift') not in (False, 0, '0', None) for i in source)
    try:
        amount = Decimal(str(p.get('amount')))
    except InvalidOperation:
        amount = None
    exact, choices = [], []
    for quote, version in pairs:
        goods = bool(items and items == quantities((c,q) for c,q,_ in lines[version.id]))
        prices = bool(priced and priced == priced_quantities(lines[version.id]))
        later = to_business(version.accepted_at) > to_business(order.ordered_at)
        total = bool(amount is not None and amount.is_finite() and amount == version.total_amount)
        choices.append(dict(quote_id=quote.id, quote_no=quote.quote_no, version_id=version.id,
                            version_no=version.version_no, amount=str(version.total_amount),
                            goods_match=goods, amount_match=total, prices_match=prices, special=special,
                            already_used=version.id in used, accepted_later=later))
        if goods and total and prices and not special and not later:
            exact.append(version)
    if linked:
        if confirm is not None and confirm != linked:
            raise AppError(ErrorCode.VERSION_CONFLICT, '订单已关联其他版本，请刷新', 409)
        return {'linked': choices[0], 'candidates': []}
    if automatic:
        if len(exact) != 1:
            return empty
        selected = exact[0]
        if selected.id in used:
            return empty
    elif confirm is not None:
        selected = next((v for _, v in pairs if v.id == confirm), None)
        if not selected:
            unavailable()
    else:
        return {'linked': None, 'candidates': sorted(choices, key=lambda c: (
            c['goods_match'], c['amount_match'], c['prices_match'], c['version_id']), reverse=True)}
    order.quote_version_id = selected.id
    order.quote_customer_id = customer
    order.quote_linked_by = user.id if user else None
    order.quote_linked_at = datetime.now(UTC)
    order.quote_freight = selected.logistics_amount
    await session.flush()
    return {'linked': next(c for c in choices if c['version_id'] == selected.id), 'candidates': []}


async def match_pending(session, after=0, limit=50):
    """Cycle through confirmed roots, including late customer assignments and split metadata."""
    from app.modules.order.jst_order_store import confirmed_outbound_filters, shipment_order_key
    from app.modules.shipment.model import JstShipment

    roots = (select(shipment_order_key().label('root')).select_from(JstShipment)
             .outerjoin(JstOrder, JstOrder.order_id == JstShipment.o_id)
             .join(Quote, Quote.customer_id == JstShipment.customer_id)
             .where(*confirmed_outbound_filters(), Quote.status == 'accepted', Quote.deleted_at.is_(None),
                    shipment_order_key() > after).distinct().subquery())
    keys = (await session.scalars(select(JstOrder.order_id).join(roots, roots.c.root == JstOrder.order_id)
            .where(JstOrder.quote_version_id.is_(None)).order_by(JstOrder.order_id).limit(limit))).all()
    for root in keys:
        await resolve(session, root, automatic=True)
    return keys[-1] if len(keys) == limit else 0


async def linked_orders(session, version_id, user):
    orders = (await session.scalars(select(JstOrder.order_id)
              .where(JstOrder.quote_version_id == version_id).order_by(JstOrder.order_id))).all()
    result = []
    for root in orders:
        if (await resolve(session, root, user=user))['linked']:
            result.append(str(root))
    return result
