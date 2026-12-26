"""Trace verified CRM submissions and match other outbound groups to accepted quotes."""
from collections import defaultdict
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy import func, or_, select

from app.core.money import jst_line_matches, line_amount
from app.core.timebase import to_business
from app.core.data_scope import scoped_owner_ids
from app.core.errors import AppError, ErrorCode
from app.modules.customer.model import Customer
from app.modules.order.jst_order_store import JstOrder, grouped_outbound
from app.modules.order.model import SalesOrder
from app.modules.quote.model import Quote, QuoteItem, QuoteVersion


def _match_code():
    return func.coalesce(QuoteItem.fulfillment_sku_code, QuoteItem.sku_code_snapshot)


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


def _number(value):
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() and number >= 0 else None


def _discount_check(payload, version, priced, goods):
    """仅对可对平的商品净额作判断。平台补贴不视为商家让价。"""
    # priced 已校验原始行，合并同编码同价行后再舍入会丢掉分位。
    gross = Decimal(0)
    if priced:
        for item in payload['items']:
            qty, price = Decimal(str(item['quantity'])), Decimal(str(item['price']))
            if 'amount' not in item:  # 历史快照
                gross += line_amount(qty, price)
                continue
            amount = _number(item['amount'])
            if amount is None or amount != amount.quantize(Decimal('0.01')):
                return None, True
            # 防止错误的回传行金额掩盖实际降价。已核对的 CRM 含税单允许分税尾差。
            if (not jst_line_matches(qty, price, amount)
                    and not (payload.get('gross_quote_version_id') is not None
                             and payload['gross_quote_version_id'] == version.id)):
                return None, True
            gross += amount
    approved = max(Decimal(0), -(version.discount_amount or 0))
    total = _number(payload.get('free_amount'))
    shop = _number(payload.get('shop_free_amount'))
    platform = _number(payload.get('platform_free_amount')) or Decimal(0)
    freight = _number(payload.get('freight'))
    payable = _number(payload.get('amount'))
    # 没有金额证据时，不把运费、税费或历史缺失字段猜成优惠。
    if total is None and shop is None:
        if goods and priced and freight is not None and payable is not None and not version.other_charge_amount:
            return None, gross + freight - payable - platform - approved > Decimal('0.01')
        return None, False
    if shop is not None and shop > 0:
        merchant = shop
    elif total is not None and total > platform and payload.get('channel') in ('线下批发', '业务月结'):
        merchant = total - platform
    else:
        merchant = Decimal(0)
    if merchant <= approved:
        if priced and goods and payable is not None and freight is not None and not version.other_charge_amount:
            if gross + freight - payable - platform - approved > Decimal('0.01'):
                return None, True
        return None, bool(total and total > approved + platform)
    uncertain = (not goods or not priced or payable is None or total is None
                 or merchant + platform > total or version.other_charge_amount
                 or (payload.get('freight') is not None and freight is None))
    if not uncertain:
        uncertain = abs(gross + (freight or 0) - total - payable) > Decimal('0.01')
    if uncertain:
        return None, True
    return (f'商家优惠 ¥{merchant:.2f}，报价已含优惠 ¥{approved:.2f}，'
            f'额外优惠 ¥{merchant-approved:.2f}'), False


def _lower_prices(quoted, actual):
    if not quoted or not actual:
        return []

    def prices(rows):
        result = defaultdict(set)
        for sku, price in rows:
            result[sku].add(price)
        return result

    def amounts(values):
        return '/'.join('¥' + format(p, '.2f') if p == p.quantize(Decimal('0.01'))
                        else '¥' + format(p.normalize(), 'f') for p in sorted(values))

    before, after = prices(quoted), prices(actual)
    changes = []
    for sku in sorted(before.keys() & after.keys()):
        # 同款多档报价无法逐行配对时，只报低于所有报价的成交价。
        floor = min(before[sku])
        lower = {price for price in after[sku] if price < floor}
        for price in sorted(lower):
            changes.append(f'{sku} 报价 {amounts({floor})}，聚水潭 {amounts({price})}，每件低 {amounts({floor - price})}')
    return changes


async def owner_can_view_order(session, owner_id, root):
    from types import SimpleNamespace
    from app.modules.user.model import User
    from app.modules.user.service import get_user_roles_and_permissions, resolve_data_scope

    account = await session.get(User, owner_id)
    if not account or account.status != 'active':
        return False
    roles, permissions = await get_user_roles_and_permissions(session, owner_id)
    if not {'quote:view', 'order:view'} <= permissions:
        return False
    scope = await scoped_owner_ids(session, SimpleNamespace(
        id=owner_id, department_id=account.department_id, data_scope=resolve_data_scope(roles)))
    if scope is None:
        return True
    all_batches = (await session.execute(grouped_outbound([root], include_cancelled=False))).all()
    visible = (await session.execute(grouped_outbound([root], owner_ids=scope, include_cancelled=False))).all()
    return bool(all_batches) and {b.id for _, b in all_batches} == {b.id for _, b in visible}


async def _alert_price(session, order, customer, choice, quoted, actual):
    """调用者已锁定原单。按管理员、原单和单价差异去重，不按出库批次发通知。"""
    from app.modules.notification.model import Notification
    from app.modules.notification.service import channel_settings, notify
    from app.modules.user.model import Role, User, user_roles

    changes = _lower_prices(quoted, actual)
    if not changes:
        return
    event = 'jst_price_mismatch' if customer else 'jst_price_possible'
    root = order.order_id
    body = f"订单 {root} · {choice['quote_no']} V{choice['version_no']}\n" + '\n'.join(changes)
    sent = select(Notification.user_id).where(
        Notification.type == event, Notification.business_id == root, Notification.content == body)
    admins = (await session.scalars(select(User.id).join(user_roles, user_roles.c.user_id == User.id)
              .join(Role, Role.id == user_roles.c.role_id)
              .where(Role.code == 'admin', Role.status == 'active', User.status == 'active',
                     User.id.notin_(sent)).distinct())).all()
    if customer:
        owner_id = await session.scalar(select(Quote.owner_id).where(Quote.id == choice['quote_id']))
        if (owner_id and owner_id not in admins and owner_id not in (await session.scalars(sent)).all()
                and await owner_can_view_order(session, owner_id, root)):
            admins.append(owner_id)
    if not admins:
        return
    settings = await channel_settings(session)
    title = ('成交单价低于报价 · ' + (await session.get(Customer, customer)).name
             if customer else '疑似低价成交 · 同款商品，请核实客户')
    for uid in admins:
        await notify(session, user_id=uid, type_=event, business_type='jst_order', business_id=root,
                     title=title[:200], content=body,
                     level_override='urgent', channel_settings_override={'inapp_enabled': settings.get('inapp_enabled', True)})
    await session.flush()


def unavailable():
    raise AppError(ErrorCode.NOT_FOUND, '未找到可关联的订单或报价', 404)


def _linked_version():
    # 无客户反馈的版本只能用于追溯已核实的 CRM 下单，不能据此推荐或新建关联。
    return or_(QuoteVersion.accepted_at.is_not(None),
               (QuoteVersion.approval_status == 'approved') &
               QuoteVersion.distribution_pricing.is_not(True) & QuoteVersion.declined_at.is_(None))


async def _verified_submissions(session, quote_versions):
    if not quote_versions:
        return {}
    from app.modules.quote.jst_order_submit import VERIFIED, submission_records

    # 按报价与版本取最新结果。后续撤单或待回查时，不能继续使用旧的核实记录。
    records = await submission_records(session, quote_versions)
    return {qid: (data['version_id'], str(data['order_id']), data.get('customer_id'))
            for qid, (action, data) in records.items() if action == VERIFIED}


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
    if (p.get('unsupported_currency') or p.get('currency') not in (None, '', 'CNY', 'RMB')
            or p.get('status') in ('Cancelled', 'SentCancelled', 'Delete', 'Merged')):
        return empty
    if any(tag in (p.get('order_type') or '') for tag in ('补发', '换货', '退货')):
        return empty
    if p.get('is_split') and not automatic:
        return empty
    batches = [b for _, b in (await session.execute(grouped_outbound([root], include_cancelled=False))).all()]
    # 供销单按商品重复核价，不占用报价。已有的正式回执仍可追溯。
    if order.quote_version_id is None and (
        p.get('channel') == '供销分销' or '供销Plus' in (p.get('order_type') or '')
        or any('供销Plus' in (b.order_type or '') for b in batches)
    ):
        return empty
    customers = {b.customer_id for b in batches}
    if owners is not None:
        # 拆单沿用普通订单的关联规则，按出库批次核对可见范围。
        visible = (await session.execute(grouped_outbound([root], owner_ids=owners, include_cancelled=False))).all()
        if {b.id for _, b in visible} != {b.id for b in batches}:
            return empty
    if not batches:
        return empty
    unassigned = automatic and customers == {None} and not order.quote_version_id
    if not unassigned and (len(customers) != 1 or None in customers):
        return {**empty, 'notice': '请先核对出库批次的客户归属，再关联报价。'}
    customer = customers.pop()
    if customer and not await session.scalar(select(Customer.id).where(Customer.id == customer, Customer.deleted_at.is_(None))):
        return empty
    linked = order.quote_version_id
    if linked and order.quote_customer_id != customer:
        return empty
    if not linked:
        ids = {str(root), *(str(b.o_id) for b in batches)}
        if await session.scalar(select(SalesOrder.id).where(SalesOrder.jst_o_id.in_(ids)).limit(1)):
            return empty
    stmt = (select(Quote, QuoteVersion).join(QuoteVersion, QuoteVersion.quote_id == Quote.id)
            .where(Quote.deleted_at.is_(None), QuoteVersion.currency == 'CNY'))
    if unassigned:
        codes = {str(i.get('sku') or '').strip() for i in p.get('items') or []} - {''}
        if not codes:
            return empty
        stmt = stmt.join(Customer, Customer.id == Quote.customer_id).where(
            Customer.deleted_at.is_(None),
            QuoteVersion.id.in_(select(QuoteItem.quote_version_id).where(_match_code().in_(codes))))
    else:
        stmt = stmt.where(Quote.customer_id == customer)
    if linked:
        stmt = stmt.where(QuoteVersion.id == linked, _linked_version())
    else:
        eligible = (Quote.status == 'accepted') & QuoteVersion.accepted_at.is_not(None)
        if automatic:
            eligible = or_(eligible, (Quote.status.in_(('approved', 'sent'))) &
                           (QuoteVersion.approval_status == 'approved') & QuoteVersion.approved_at.is_not(None))
        stmt = stmt.where(eligible, Quote.current_version_id == QuoteVersion.id,
                          Quote.archived.is_not(True), QuoteVersion.distribution_pricing.is_not(True))
    if owners is not None:
        stmt = stmt.where(Quote.owner_id.in_(owners))
    if writing and not unassigned:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    pairs = (await session.execute(stmt.order_by(Quote.id))).all()
    if not linked:
        order_day = to_business(order.ordered_at).date()
        pairs = [(q, v) for q, v in pairs
                 if not (v.valid_until_snapshot or q.valid_until)
                 or (v.valid_until_snapshot or q.valid_until) >= order_day]
    if not pairs:
        if not linked and not writing:
            return {**empty, 'notice': '未找到可关联的已接受报价，本单仅记录成交。'}
        return empty
    if linked and pairs[0][1].accepted_at is None:
        qid = pairs[0][0].id
        verified = await _verified_submissions(session, {qid: linked})
        if verified.get(qid) != (linked, str(root), customer):
            return empty
    versions = [v.id for _, v in pairs]
    used = set((await session.scalars(select(JstOrder.quote_version_id).where(
        JstOrder.quote_version_id.in_(versions), JstOrder.order_id != root))).all())
    used.update((await session.scalars(select(SalesOrder.quote_version_id).where(
        SalesOrder.quote_version_id.in_(versions)))).all())
    from app.modules.quote.tax import inclusive_price
    gross_rates = {v.id: v.invoice_tax_rate for _, v in pairs if not v.price_includes_tax and v.id == p.get("gross_quote_version_id")}
    lines = defaultdict(list)
    for vid, code, qty, price in (await session.execute(select(
            QuoteItem.quote_version_id, _match_code(), QuoteItem.quantity, QuoteItem.quoted_price
    ).where(QuoteItem.quote_version_id.in_(versions)))).all():
        if vid in gross_rates and price is not None:
            price = inclusive_price(price, gross_rates[vid])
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
    reviews = defaultdict(list)
    # 提醒逐款比较，不要求数量相同。整单绑定仍需核对数量、总额和所有明细。
    sale = {}
    for i in source:
        if not i.get('bundle') and i.get('gift') in (False, 0, '0', None):
            sale.update(priced_quantities([(i.get('sku'), i.get('quantity'), i.get('price'))]) or {})
    sale_codes = {sku for sku, _ in sale}
    for quote, version in pairs:
        goods = bool(items and items == quantities((c,q) for c,q,_ in lines[version.id]))
        prices = bool(priced and priced == priced_quantities(lines[version.id]))
        accepted = quote.status == "accepted" and version.accepted_at is not None
        effective = version.approved_at or version.sent_at or version.accepted_at
        later = not accepted or to_business(version.accepted_at) > to_business(order.ordered_at)
        total = bool(amount is not None and amount.is_finite() and amount == version.total_amount)
        alert, review = _discount_check(p, version, priced, goods) if not special else (None, False)
        choices.append(dict(discount_alert=alert, discount_review=review,
                            lower_prices=_lower_prices(priced_quantities(lines[version.id]), priced) if not special else [],
                            comparable=bool(priced and priced_quantities(lines[version.id]) and not special and goods),
                            quote_id=quote.id, quote_no=quote.quote_no, version_id=version.id,
                            version_no=version.version_no, amount=str(version.total_amount),
                            goods_match=goods, amount_match=total, prices_match=prices, special=special,
                            already_used=version.id in used, accepted_later=later))
        if automatic and not linked and effective and to_business(effective) <= to_business(order.ordered_at):
            for code in sale_codes.intersection(c for c, _, _ in lines[version.id]):
                reviews[quote.customer_id, code].append((to_business(effective), version.id))
        if goods and total and prices and not special and not later and not alert and not review and version.id not in used:
            exact.append(version)
    if linked:
        if confirm is not None and confirm != linked:
            raise AppError(ErrorCode.VERSION_CONFLICT, '订单已关联其他版本，请刷新', 409)
        if writing:
            await _alert_price(session, order, customer, choices[0], priced_quantities(lines[linked]), sale)
        return {'linked': choices[0], 'candidates': []}
    if automatic:
        # 审批通过即可预警，只有已接受且整单一致的报价才能绑定。
        selected_codes = defaultdict(set)
        for (_, code), options in reviews.items():
            latest = max(stamp for stamp, _ in options)
            current = [vid for stamp, vid in options if stamp == latest]
            if len(current) == 1:
                selected_codes[current[0]].add(code)
        low = False
        for candidate in choices:
            vid = candidate['version_id']
            if vid not in selected_codes:
                continue
            reference = priced_quantities(line for line in lines[vid] if line[0] in selected_codes[vid])
            if _lower_prices(reference, sale):
                await _alert_price(session, order, customer, candidate, reference, sale)
                low = True
        if unassigned or p.get('is_split') or low or len(exact) != 1:
            return empty
        selected = exact[0]
    elif confirm is not None:
        selected = next((v for _, v in pairs if v.id == confirm), None)
        if not selected:
            unavailable()
        if selected.id in used:
            raise AppError(ErrorCode.VERSION_CONFLICT, '这版报价已成交，不能用于新订单', 409)
    else:
        return {'linked': None, 'missing_items': not source, 'candidates': sorted(choices, key=lambda c: (
            c['goods_match'], c['amount_match'], c['prices_match'], c['version_id']), reverse=True)}
    if confirm is not None:
        candidate = next(c for c in choices if c['version_id'] == confirm)
        if candidate['lower_prices'] or candidate['discount_alert'] or candidate['discount_review']:
            raise AppError(ErrorCode.VERSION_CONFLICT, '请先核对降价或优惠并更新报价', 409)
        if not candidate['comparable']:
            raise AppError(ErrorCode.VERSION_CONFLICT, '商品、数量或单价无法核实，不能关联', 409)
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
    from app.modules.shipment.model import JstShipment, JstShipmentItem
    available = (select(_match_code()).join(QuoteVersion, QuoteVersion.id == QuoteItem.quote_version_id)
                 .join(Quote, Quote.current_version_id == QuoteVersion.id)
                 .where(Quote.status.in_(('approved', 'sent', 'accepted')), Quote.deleted_at.is_(None),
                        Quote.archived.is_not(True), QuoteVersion.distribution_pricing.is_not(True)))
    possible = select(JstShipmentItem.shipment_id).where(JstShipmentItem.sku_id.in_(available))
    known = select(Quote.customer_id).where(Quote.status.in_(('approved', 'sent', 'accepted')),
                                           Quote.deleted_at.is_(None), Quote.archived.is_not(True))
    roots = (select(shipment_order_key().label('root')).select_from(JstShipment)
             .outerjoin(JstOrder, JstOrder.order_id == JstShipment.o_id)
             .where(*confirmed_outbound_filters(),
                    or_(JstShipment.customer_id.in_(known), JstOrder.quote_version_id.is_not(None),
                        JstShipment.customer_id.is_(None) & JstShipment.id.in_(possible)),
                    or_(JstShipment.order_type.is_(None), ~JstShipment.order_type.contains("供销Plus")),
                    shipment_order_key() > after).distinct().subquery())
    keys = (await session.scalars(select(JstOrder.order_id).join(roots, roots.c.root == JstOrder.order_id)
            .order_by(JstOrder.order_id).limit(limit))).all()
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


async def list_quote_refs(session, batches, owners):
    """Load visible accepted quotes or verified submissions, even before snapshot sync."""
    from sqlalchemy import String, cast
    from app.core.audit import AuditLog

    groups = defaultdict(list)
    for root, batch in batches:
        groups[root].append(batch)
    if owners is not None and groups:
        visible = {b.id for _, b in batches}
        for root, batch in (await session.execute(grouped_outbound(list(groups)))).all():
            if batch.id not in visible:
                groups.pop(root, None)
    if not groups:
        return {}
    ids = set(groups) | {b.o_id for group in groups.values() for b in group}
    links = {oid: (vid, customer) for oid, vid, customer in (await session.execute(
        select(JstOrder.order_id, JstOrder.quote_version_id, JstOrder.quote_customer_id)
        .where(JstOrder.order_id.in_(ids), JstOrder.quote_version_id.is_not(None))
    )).all()}
    refs = defaultdict(set)
    for root, group in groups.items():
        customers = {b.customer_id for b in group}
        for oid in {root, *(b.o_id for b in group)}:
            if oid in links:
                vid, customer = links[oid]
                if customer and customers == {customer}:
                    refs[root].add((vid, customer, None))
    receipt_id = cast(AuditLog.after_data["order_id"].as_string(), String)
    receipts = select(receipt_id, AuditLog.business_id, AuditLog.after_data["version_id"].as_string()).where(
        AuditLog.business_type == "quote", AuditLog.action == "jst_order_submission_verified",
        AuditLog.business_id.is_not(None), receipt_id.in_([str(root) for root in groups]))
    for oid, qid, vid in (await session.execute(receipts)).all():
        if str(vid).isdecimal() and 0 < int(vid) < 2**63:
            refs[int(oid)].add((int(vid), None, qid))
    if not refs:
        return {}
    stmt = (select(QuoteVersion.id, QuoteVersion.version_no, Quote.id, Quote.quote_no, Quote.customer_id,
                   QuoteVersion.accepted_at)
            .join(Quote, Quote.id == QuoteVersion.quote_id).join(Customer, Customer.id == Quote.customer_id)
            .where(QuoteVersion.id.in_({v for values in refs.values() for v, _, _ in values}),
                   _linked_version(), QuoteVersion.currency == "CNY",
                   Quote.deleted_at.is_(None), Customer.deleted_at.is_(None)))
    if owners is not None:
        stmt = stmt.where(Quote.owner_id.in_(owners))
    versions = {v: (n, q, no, c, accepted) for v, n, q, no, c, accepted in (await session.execute(stmt)).all()}
    verified = await _verified_submissions(session, {
        quote_id: vid for vid, (_, quote_id, _, _, accepted) in versions.items() if accepted is None
    })
    result = {}
    for root, values in refs.items():
        found = {}
        for vid, customer, qid in values:
            if vid in versions:
                n, q, no, c, accepted = versions[vid]
                if accepted is None and (qid != q or verified.get(q) != (vid, str(root), c)
                                         or any(b.customer_id not in (None, c) for b in groups[root])):
                    continue
                if (qid == q if qid is not None else customer == c):
                    found[vid] = dict(quote_id=q, quote_no=no, version_id=vid, version_no=n)
        result[str(root)] = [found[v] for v in sorted(found)]
    return result
