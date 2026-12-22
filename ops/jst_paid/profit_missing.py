"""缺原单供销取证。保留两个来源的独立事实，不补造原单，不归档、不计入可比毛利。"""
import argparse
import asyncio
from datetime import timedelta
import fcntl
import json
import re
import subprocess



async def find_originals(ships, reader):
    """先按内部单号批查，缺项按线上单号查，再逐单确认。任何不完整响应都不能转网页。"""
    from profit_compare import query_originals
    ids = list(ships)
    if not ids:
        return {}
    if len(ids) > 25:
        raise ValueError('单次最多核实 25 张原单')
    found = await query_originals(ids, reader)
    online = {oid: str(ship.so_id).strip() for oid, ship in ships.items()
              if str(oid) not in found and ship.so_id and re.fullmatch('[A-Za-z0-9_.-]{1,100}', str(ship.so_id).strip())}
    refs = sorted(set(online.values()))
    for offset in range(0, len(refs), 20):
        group = refs[offset:offset+20]
        seen = set()
        for index in range(1, 21):
            page = await reader(dict(so_ids=group, page_index=index, page_size=100))
            if (type(page.get('has_next')) is not bool or not isinstance(page.get('items'), list)
                    or (page['has_next'] and not page['items'])):
                raise ValueError('线上单号查询未完成')
            for row in page['items']:
                oid = int(row['order_id'])
                ref = str(row.get('online_order_no') or '')
                if ref not in group or oid in seen:
                    raise ValueError('线上单号超出范围或重复')
                seen.add(oid)
                # 同一线上单号可能对应兄弟单，不允许拿它替代目标单。
                if oid not in online:
                    continue
                if ref != online[oid] or str(oid) in found:
                    raise ValueError('线上单号与内部订单冲突')
                found[str(oid)] = row
            if not page['has_next']:
                break
        else:
            raise ValueError('线上单号查询超过分页上限')
    missing = [oid for oid in ids if str(oid) not in found]
    for offset in range(0, len(missing), 5):
        group = missing[offset:offset+5]
        page = await reader(dict(verify_o_ids=group))
        if (page.get('has_next') is not False or page.get('checked_ids') != group
                or not isinstance(page.get('items'), list)):
            raise ValueError('逐单接口未完成')
        for row in page['items']:
            key = str(row['order_id'])
            if not key.isdecimal() or int(key) not in group or key != str(int(key)) or key in found:
                raise ValueError('逐单接口单号异常')
            found[key] = row
    return found


async def eligible_shipments(session, ids):
    import profit_compare as pc
    from sqlalchemy import select
    from app.modules.order.jst_order_store import JstOrder as O, supply_flag, daily_fee_flag
    from app.modules.shipment.model import JstShipment as S
    from app.modules.shipment.outbound_cost import closed_day
    from app.modules.shipment.service import _board_filters

    stmt = (select(S).outerjoin(O, O.order_id == S.o_id)
            .where(S.o_id.in_(ids), O.order_id.is_(None), S.status == 'Confirmed',
                   S.order_type == '普通订单,供销Plus', supply_flag() == 1, daily_fee_flag() == 0,
                   ~pc.shared_parcel(S), *_board_filters(None)))
    ships = {}
    skipped = {str(k): '不属于缺原单的单批普通供销范围' for k in ids}
    for ship in await session.scalars(stmt):
        key = str(ship.o_id)
        raw = ship.raw or {}
        try:
            pc.check_currency({}, ship)
        except ValueError:
            skipped[key] = '仅支持人民币'
            continue
        if (not closed_day(ship) or not ship.shop_id or not ship.drp_co_id_from
                or not re.fullmatch('[A-Za-z0-9_-]{2,100}', str(raw.get('l_id') or ''))
                or not pc.shipment_signature(raw.get('items') or [])):
            skipped[key] = '缺完成出库、分销商、运单或商品明细'
            continue
        ships[ship.o_id] = ship
        del skipped[key]
    return ships, skipped


async def inspect(session, ids, reader, fetch):
    import profit_compare as pc
    from app.core.timebase import to_business
    from app.modules.order.jst_paid import exported_supply_totals
    from app.modules.shipment.outbound_cost import number
    if not 1 <= len(ids) <= 25 or len(set(ids)) != len(ids) or any(type(i) is not int or not 0 < i < 2**63 for i in ids):
        raise ValueError('指定 1 至 25 个不同内部单号')
    ships, skipped = await eligible_shipments(session, ids)
    originals = await find_originals(ships, reader)
    totals = await exported_supply_totals(session, set(ships) - set(map(int, originals)))
    evidence = []
    paused = False
    for oid, ship in ships.items():
        key = str(oid)
        if key in originals:
            try:
                pc.check_currency(originals[key], ship)
            except ValueError:
                skipped[key] = '仅支持人民币'
                continue
            skipped[key] = '原单接口已返回记录，转原单身份及售后关系核实'
            continue
        paid, due = totals.get(oid, (None, None))
        if number(paid) is None or number(due) is None:
            skipped[key] = '缺独立人民币付款或应付凭证'
            continue
        if ship.pay_amount is not None and number(ship.pay_amount) != due:
            skipped[key] = '出库与付款凭证应付冲突'
            continue
        if paused:
            skipped[key] = '网页核查暂停，待重查'
            continue
        # 出库日只限定搜索窗口。不能当成支付日，也不把应付或实付当作净销售额。
        day = to_business(ship.io_date).date()
        track = ship.raw['l_id']
        batch = dict(start=str(day - timedelta(days=30)), end=str(day),
                     orders=[dict(oid=key, tracking=track)])
        try:
            rows = fetch(batch)
        except (OSError, RuntimeError, subprocess.SubprocessError, json.JSONDecodeError):
            paused = True
            skipped[key] = '网页核查暂停，待重查'
            continue
        if not pc.complete_batch(rows, [key]):
            skipped[key] = '未匹配唯一聚胜算记录'
            continue
        try:
            report = pc.live_report(rows[0], (ship, '供销', track, day), False)
        except (TypeError, AttributeError, ValueError):
            skipped[key] = pc.report_issue(rows[0], '聚胜算金额、类型或数量未核实', key)
            continue
        evidence.append(dict(oid=key, outbound=str(ship.io_id), jstDue=str(due), jstPaid=str(paid),
                             profitReport={field:report[field] for field in pc.DIRECT_FIELDS},
                             status='仅作来源凭证，原单关系待核'))
    return dict(sourceOnly=evidence, unmatched=skipped, paused=paused)


async def main(ids):
    import profit_compare as pc
    from sqlalchemy import text
    from app.main import app
    from app.core.database import SessionLocal
    from app.modules.order.jst_order_store import read_page
    from run import RETRY_DIR
    from resource_guard import check_capacity

    async def reader(params):
        check_capacity()
        return await read_page(params)

    def fetch(batch):
        check_capacity(browser=True)
        if (RETRY_DIR/'login-required').exists():
            raise RuntimeError('等待登录')
        with open(RETRY_DIR/'writer.lock') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return pc.web(batch)

    async with SessionLocal() as session:
        await session.execute(text('SET TRANSACTION READ ONLY'))
        result = await inspect(session, ids, reader, fetch)
        print(json.dumps(result, ensure_ascii=False))
        if result['paused']:
            raise SystemExit(2)


if __name__ == '__main__':
    from run import load_crm_environment
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('ids', nargs='+', type=int)
    args = parser.parse_args()
    load_crm_environment()
    asyncio.run(main(args.ids))
