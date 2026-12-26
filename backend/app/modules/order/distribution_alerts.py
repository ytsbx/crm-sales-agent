"""每日汇总后按报价汇集低价，不按每张分销出库单发送。"""
from collections import defaultdict
from types import SimpleNamespace

from sqlalchemy import select

from app.core.data_scope import scoped_owner_ids
from app.modules.analytics.customer_orders import order_prices
from app.modules.analytics.distribution_prices import applicable_price, customer_prices
from app.modules.customer.model import Customer
from app.modules.customer.visibility import customer_scope_clause_from
from app.modules.notification.model import Notification
from app.modules.notification.service import channel_settings, notify
from app.modules.quote.model import Quote, QuoteVersion
from app.modules.shipment.model import JstShipment
from app.modules.shipment.service import _board_filters
from app.modules.user.model import Role, User, user_roles
from app.modules.user.service import get_user_roles_and_permissions, resolve_data_scope
from .jst_order_store import (JstOrder, confirmed_outbound_filters, daily_fee_flag,
                              shipment_order_key, supply_flag)


async def _owner_scope(session, uid, cid):
    user = await session.get(User, uid)
    if not user or user.status != 'active':
        return []
    roles, perms = await get_user_roles_and_permissions(session, uid)
    if not {'customer:view', 'order:view', 'quote:view'} <= perms:
        return []
    owners = await scoped_owner_ids(session, SimpleNamespace(
        id=uid, department_id=user.department_id, data_scope=resolve_data_scope(roles)))
    clause = customer_scope_clause_from(owners)
    if clause is not None and not await session.scalar(select(Customer.id).where(Customer.id == cid, clause)):
        return []
    return owners


async def _low_prices(session, cid, index, owners):
    stmt = (select(shipment_order_key(), JstShipment.id, JstShipment.raw, JstShipment.io_id).select_from(JstShipment)
            .outerjoin(JstOrder, JstOrder.order_id == JstShipment.o_id)
            .where(*confirmed_outbound_filters(), *_board_filters(owners),
                   JstShipment.customer_id == cid, supply_flag() == 1,
                   JstOrder.quote_version_id.is_(None), daily_fee_flag() == 0))
    codes = defaultdict(set)
    # Preserve physical SKUs for ordinary lines, and include a verified kit code once.
    from app.modules.shipment.model import JstShipmentItem
    batches = {}
    shipments = defaultdict(list)
    for root, sid, raw, io in await session.execute(stmt):
        if not root:
            continue
        batches[sid] = root
        shipments[root].append((io, raw))
        for item in (raw or {}).get('items') or []:
            kit = item.get('combine_sku_id')
            if kit and kit in index:
                codes[root].add(kit)
    from .distribution_evidence import lookup, matches_kit, CHECK
    roots = list(shipments)
    for offset in range(0, len(roots), 500):
        chunk = roots[offset:offset+500]
        proofs = await lookup(session, chunk, kind=CHECK)
        proofs.update(await lookup(session, chunk))
        for oid, proof in proofs.items():
            kit = proof.get('catalog_kit')
            if (kit and kit['sku'] in index and len(shipments[oid]) == 1
                    and matches_kit(kit, *shipments[oid][0])):
                codes[oid].add(kit['sku'])
    ids = list(batches)
    for offset in range(0, len(ids), 1000):
        for sid, sku in await session.execute(select(JstShipmentItem.shipment_id, JstShipmentItem.sku_id)
                .where(JstShipmentItem.shipment_id.in_(ids[offset:offset+1000]))):
            code = (sku or '').strip()
            if code in index:
                codes[batches[sid]].add(code)
    *_, times, rates = await order_prices(session, list(codes), cid, owners, True)
    found = defaultdict(list)
    for oid, by_code in rates.items():
        if oid not in times:
            continue
        for code in codes[int(oid)]:
            ref = applicable_price(index, code, times[oid])
            if not ref or ref[1] is None:
                continue
            for actual in by_code.get(code, ()):
                if actual < ref[1]:
                    found[ref[0]].append((int(oid), code, ref[1], actual))
    return found


async def review_distribution(session):
    quotes = (await session.execute(select(Quote.customer_id, Quote.quote_no, Quote.id, Quote.owner_id)
        .join(QuoteVersion, QuoteVersion.id == Quote.current_version_id)
        .join(Customer, Customer.id == Quote.customer_id)
        .where(Customer.deleted_at.is_(None), Quote.deleted_at.is_(None), Quote.archived.is_not(True),
               Quote.status == 'accepted', QuoteVersion.currency == 'CNY',
               QuoteVersion.accepted_at.is_not(None), QuoteVersion.distribution_pricing.is_(True)))).all()
    if not quotes:
        return
    admins = set(await session.scalars(select(User.id).join(user_roles, user_roles.c.user_id == User.id)
        .join(Role, Role.id == user_roles.c.role_id)
        .where(Role.code == 'admin', Role.status == 'active', User.status == 'active')))
    settings = await channel_settings(session)
    by_customer = defaultdict(dict)
    for cid, number, qid, owner in quotes:
        by_customer[cid][number] = qid, owner
    for cid, refs in by_customer.items():
        index = await customer_prices(session, cid, None)
        alerts = await _low_prices(session, cid, index, None)
        restricted = {}
        for number, hits in alerts.items():
            qid, owner = refs[number]
            recipients = dict.fromkeys(admins, hits)
            if owner and owner not in admins:
                scope = await _owner_scope(session, owner, cid)
                if scope is None:
                    recipients[owner] = hits
                elif scope:
                    if owner not in restricted:
                        restricted[owner] = await _low_prices(session, cid, index, scope)
                    recipients[owner] = restricted[owner].get(number, [])
            for uid, rows in recipients.items():
                if not rows:
                    continue
                body = f'{number} 共 {len(rows)} 处低价，详见客户档案。'
                for oid, sku, expected, actual in sorted(rows, reverse=True)[:5]:
                    body += f'\n订单 {oid} · {sku} 报价 ¥{expected:.2f}，聚水潭 ¥{actual:.2f}，每件低 ¥{expected-actual:.2f}'
                previous = await session.scalar(select(Notification.content).where(
                    Notification.type == 'distribution_low_price', Notification.business_id == qid,
                    Notification.user_id == uid).order_by(Notification.id.desc()).limit(1))
                if previous != body:
                    await notify(session, user_id=uid, type_='distribution_low_price', business_type='quote',
                                 business_id=qid, title='分销成交单价低于报价', content=body,
                                 level_override='urgent', channel_settings_override={
                                     'inapp_enabled': settings.get('inapp_enabled', True)})
    await session.flush()
