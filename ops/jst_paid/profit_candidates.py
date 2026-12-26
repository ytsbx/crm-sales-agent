"""按北京时间实际发货日选择只读对账候选。只查本地库，不触发聚水潭接口或浏览器。"""
import argparse
import asyncio
from datetime import date
import json

import profit_compare as pc


CHANNELS = ('供销', '线下', '定制')


async def candidates(session, start, end, channel, *, after=0, limit=25, missing_originals=False):
    """按内部单号升序返回缺有效凭证的主单。下页沿用区间、渠道并传入 nextAfter。"""
    if channel not in CHANNELS or start > end or end == date.max:
        raise ValueError('渠道或日期区间无效')
    if type(after) is not int or after < 0 or type(limit) is not int or not 1 <= limit <= 25:
        raise ValueError('游标须为非负整数，每页限 1 至 25 单')

    if missing_originals and channel != '供销':
        raise ValueError('缺原单取证仅限供销')
    channels, ambiguous = await pc.expected_orders(session, start, end)
    ids = sorted(int(k) for k, v in channels.items()
                 if v == channel and k not in ambiguous and int(k) > after)
    selected = []
    for offset in range(0, len(ids), 500):
        batch = ids[offset:offset + 500]
        if missing_originals:
            from profit_missing import eligible_shipments
            from app.modules.order.jst_paid import exported_supply_totals
            ships, _ = await eligible_shipments(session, batch)
            totals = await exported_supply_totals(session, set(ships))
            wanted = {k for k, (_, due) in totals.items() if k in ships and due is not None
                      and ships[k].pay_amount in (None, due)}
        else:
            scoped = await pc.scope(session, batch, skipped={})
            targets = {k: item for k, item in scoped.items() if item[1] == channel}
            saved, _, _ = await pc.reports(session, targets, None)
            wanted = set(map(int, targets.keys() - saved.keys()))
        for scanned, oid in enumerate(batch, start=offset + 1):
            if oid in wanted:
                selected.append(oid)
                if len(selected) == limit:
                    return dict(ids=selected, nextAfter=oid if scanned < len(ids) else None, scanned=scanned)
    return dict(ids=selected, nextAfter=None, scanned=len(ids))


async def main(args):
    from app.main import app  # 注册 ORM 模型
    from app.core.database import SessionLocal
    from sqlalchemy import text
    async with SessionLocal() as session:
        await session.execute(text('SET TRANSACTION READ ONLY'))
        result = await candidates(session, **vars(args))
        print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('start', type=date.fromisoformat)
    parser.add_argument('end', type=date.fromisoformat)
    parser.add_argument('channel', choices=CHANNELS)
    parser.add_argument('--after', type=int, default=0, help='上页返回的 nextAfter，未提供时从头开始')
    parser.add_argument('--limit', type=int, default=25)
    parser.add_argument('--missing-originals', action='store_true', help='仅筛供销缺原单且有独立应付实付凭证的取证候选')
    args = parser.parse_args()
    from run import load_crm_environment
    load_crm_environment()
    asyncio.run(main(args))
