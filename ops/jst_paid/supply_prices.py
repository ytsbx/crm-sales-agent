"""Pre-order check. Only writes in-app notifications. Does not create orders or write quotes."""
import asyncio
from collections import defaultdict
import time
import fcntl
import json
from decimal import Decimal
from pathlib import Path
import re
import subprocess


async def targets(session):
    from sqlalchemy import select
    from app.core.timebase import now_business
    from app.modules.analytics.distribution_prices import customer_prices, applicable_price
    from app.modules.customer.model import Customer
    from app.modules.quote.model import Quote, QuoteVersion
    from app.modules.shipment.model import JstDrpPartner as Partner, JstDrpLink as Link

    stmt = (select(Link.drp_co_id, Partner.name, Link.customer_id)
            .join(Partner, Partner.drp_co_id == Link.drp_co_id)
            .join(Customer, Customer.id == Link.customer_id)
            .join(Quote, Quote.customer_id == Customer.id)
            .join(QuoteVersion, QuoteVersion.id == Quote.current_version_id)
            .where(Customer.deleted_at.is_(None), Customer.status == 'active',
                   Quote.deleted_at.is_(None), Quote.archived.is_not(True), Quote.status == 'accepted',
                   QuoteVersion.distribution_pricing.is_(True), QuoteVersion.currency == 'CNY',
                   QuoteVersion.accepted_at.is_not(None)).distinct())
    result = {}
    when = now_business()
    for key, name, cid in await session.execute(stmt):
        index = await customer_prices(session, cid, None)
        for code in index:
            ref = applicable_price(index, code, when)
            if ref and ref[1] is not None and ref[1] > 0:
                result.setdefault((key, name, cid), {})[code] = ref
    return result


def compare(batch, response, refs):
    if batch['id'] != response['id']:
        raise ValueError('分销商不匹配')
    remaining = set(batch['codes'])
    differences = []
    for item in response['items']:
        sku = item['sku']
        if sku not in remaining or type(item['available']) is not bool:
            raise ValueError('商品范围不匹配')
        remaining.remove(sku)
        if not item['available']:
            continue
        number, expected = refs[sku]
        if not re.fullmatch(r'[0-9]+(?:\.[0-9]+)?', item['price']):
            raise ValueError('分销价格式无法确认')
        actual = Decimal(item['price'])
        if actual < expected:
            differences.append((number, sku, expected, actual, expected - actual))
    if remaining:
        raise ValueError('分销价缺失')
    return differences


def query(batches):
    from resource_guard import check_capacity
    from run import OWNER, RETRY_DIR

    with (RETRY_DIR / 'writer.lock').open('a') as lock:
        for _ in range(24):
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(5)
        else:
            raise TimeoutError('其他聚水潭任务仍占用浏览器')
        if (RETRY_DIR / 'login-required').exists():
            raise RuntimeError('请恢复聚水潭登录')
        check_capacity(browser=True)
        completed = subprocess.run(['/usr/sbin/runuser','-u',OWNER,'--','env',
            'HOME=/var/lib/crm-jst-browser','/usr/bin/node',
            str(Path(__file__).with_suffix('.cjs'))], input=json.dumps(batches),
            capture_output=True, text=True, timeout=165, check=True)
        return json.loads(completed.stdout)


async def alert(session, key, differences):
    from sqlalchemy import select
    from app.modules.notification.model import Notification
    from app.modules.notification.service import channel_settings, notify
    from app.modules.order.distribution_alerts import _owner_scope
    from app.modules.quote.model import Quote
    from app.modules.user.model import Role, User, user_roles

    if not differences:
        return 0
    settings = await channel_settings(session)
    if not settings.get('inapp_enabled', True):
        return 0
    admins = set(await session.scalars(select(User.id).join(user_roles, user_roles.c.user_id == User.id)
        .join(Role, Role.id == user_roles.c.role_id)
        .where(Role.code == 'admin', Role.status == 'active', User.status == 'active')))
    partner, name, cid = key
    grouped = defaultdict(list)
    for number, sku, expected, actual, delta in sorted(differences):
        grouped[number].append(f'{sku}  报价 ¥{expected}，聚水潭 ¥{actual}，每件低 ¥{delta}')
    count = 0
    for number, lines in grouped.items():
        quote = await session.scalar(select(Quote).where(Quote.quote_no == number, Quote.customer_id == cid,
            Quote.status == 'accepted', Quote.deleted_at.is_(None), Quote.archived.is_not(True)))
        if not quote:
            continue
        recipients = admins.copy()
        if quote.owner_id and quote.owner_id not in admins:
            scope = await _owner_scope(session, quote.owner_id, cid)
            if scope is None or quote.owner_id in scope:
                recipients.add(quote.owner_id)
        title = f'分销供货价低于报价 · {partner}'
        body = '\n'.join([f'{name} · {number} · 下单前检查（未指定平台）', *lines])
        kind = 'distribution_supply_low'
        for uid in recipients:
            previous = await session.scalar(select(Notification.content).where(
                Notification.type == kind, Notification.title == title, Notification.business_id == quote.id,
                Notification.user_id == uid).order_by(Notification.id.desc()).limit(1))
            if previous == body:
                continue
            await notify(session, user_id=uid, type_=kind, business_type='quote', business_id=quote.id,
                         title=title, content=body, level_override='urgent',
                         channel_settings_override={'inapp_enabled': True})
            count += 1
    return count


async def check(factory, *, send=False):
    from sqlalchemy import text
    async with factory() as session:
        refs = await targets(session)
    print('待查分销商',len(refs),'待查商品',sum(map(len,refs.values())), flush=True)
    failures = checked = low = sent = 0
    for key, lines in sorted(refs.items()):
        partner, name, cid = key
        differences = []
        codes = sorted(lines)
        try:
            for start in range(0, len(codes), 8):
                batch = dict(id=partner, name=name, codes=codes[start:start+8])
                reply, = await asyncio.to_thread(query, [batch])
                differences.extend(compare(batch, reply, lines))
                checked += sum(r['available'] for r in reply['items'])
        except (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            failures += 1
            print('分销商查询未完成', partner, type(exc).__name__, flush=True)
            continue
        low += len(differences)
        if differences and send:
            async with factory.begin() as session:
                await session.execute(text('SELECT pg_advisory_xact_lock(121218003)'))
                # A quote or customer mapping may have changed during the web lookup.
                if (await targets(session)).get(key) != lines:
                    failures += 1
                    continue
                sent += await alert(session, key, differences)
    print('可售商品已查', checked, '低价', low, '新增站内提醒', sent, '未完成', failures, flush=True)
    if failures:
        raise RuntimeError('有分销商未通过供货价检查')
    return checked, low, sent


async def main():
    import sys
    from app.main import app  # register ORM models
    from app.core.database import SessionLocal, engine
    try:
        await check(SessionLocal, send=sys.argv[1:] == ['--notify'])
    finally:
        await engine.dispose()


if __name__ == '__main__':
    from run import load_crm_environment
    load_crm_environment()
    asyncio.run(main())
