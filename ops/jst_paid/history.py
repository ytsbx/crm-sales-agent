"""On-demand CRM recovery of verified supply costs and freight reports.

Use --start YYYY-MM-DD --through YYYY-MM-DD for a read-only inventory.
Only the bounded crm-jst-history service may use --apply. A restart rechecks
CRM evidence, not a private list of orders or a copy of the ERP data.
"""
import argparse
import asyncio
from collections import Counter, deque
from datetime import date, datetime, time as midnight, timedelta
from pathlib import Path
import re
import subprocess
import sys
import time


def bounds(start, through, today):
    if not date(2026, 10, 1) <= start <= through < today:
        raise ValueError("请选择2026年10月1日至昨日的建单日期")
    return datetime.combine(start, midnight.min), datetime.combine(through + timedelta(days=1), midnight.min)


def groups(rows):
    pending = deque()
    for row in sorted(rows, key=lambda r: (r[2], r[0]), reverse=True):
        if not pending or len(pending[-1]) >= 300 or (pending[-1][0][2] - row[2]).days >= 28:
            pending.append([])
        pending[-1].append(row)
    return pending


def available(now):
    # Reserve the statement window and leave room for scheduled readers.
    return now.hour != 2 and now.minute not in (0, 26, 27, 28, 29, 30, 44, 45, 46, 47, 48, 56, 57, 58, 59)


async def inventory(factory, start, end):
    from sqlalchemy import String, cast, select
    from app.modules.order.jst_order_store import JstOrder
    from app.modules.order.jst_order_read import service_kind
    from app.modules.shipment.model import JstShipment as S
    from app.modules.shipment.service import _board_filters, _board_date_filters, daily_fee_ids
    from app.modules.shipment.outbound_cost import closed_day
    async with factory() as s:
        sales = select(S).where(*_board_filters(None), *_board_date_filters(start, end),
                                S.status == "Confirmed", S.order_type.contains("供销Plus"))
        ids = list(await s.scalars(sales.with_only_columns(S.id)))
        result = set()
        for pos in range(0, len(ids), 800):
            rows = list(await s.scalars(sales.where(S.id.in_(ids[pos:pos+800]))))
            excluded = await daily_fee_ids(s, rows)
            result.update(r.io_id for r in rows if r.id not in excluded and closed_day(r))
        count = len(result)
        parents = sales.with_only_columns(cast(S.o_id, String))
        related = await s.execute(select(S, JstOrder.payload).join(JstOrder, JstOrder.order_id == S.o_id)
            .where(S.status == "Confirmed", S.order_type.contains("供销Plus"),
                   JstOrder.q_service_parent_id.in_(parents)))
        result.update(b.io_id for b, p in related if closed_day(b) and p.get("service_case_id")
                      and service_kind(p.get("order_type"))
                      and p.get("status") not in ("Cancelled", "Merged", "Delete", "SentCancelled"))
        print(f"已过夜销售出库 {count}，关联补换货 {len(result)-count}", flush=True)
        return sorted(result)


async def freight_gaps(factory, ids):
    from sqlalchemy import select, func
    from sqlalchemy.orm import undefer
    from app.modules.order.freight_evidence import lookup
    from app.modules.shipment.model import JstShipment as S
    from app.modules.shipment.outbound_cost import closed_day
    from app.core.timebase import to_business
    todo, stats = [], Counter()
    for pos in range(0, len(ids), 800):
        async with factory() as s:
            ships = list(await s.scalars(select(S).options(undefer(S.q_l_id)).where(
                S.status == "Confirmed", S.io_id.in_(ids[pos:pos+800]))))
            reports = await lookup(s, ships)
            shared = set(await s.scalars(select(S.q_l_id).where(
                S.status == "Confirmed", S.q_l_id.in_([b.q_l_id for b in ships])
            ).group_by(S.q_l_id).having(func.count() > 1)))
            for b in ships:
                if not closed_day(b) or not b.o_id or not re.fullmatch('[A-Za-z0-9_-]{2,100}', b.q_l_id or ''):
                    stats['无有效单号或未过夜'] += 1
                elif b.q_l_id in shared:
                    stats['共用运单'] += 1
                elif b.io_id in reports:
                    stats['有预估' if reports[b.io_id].get('estimated') is not None else '报表无预估'] += 1
                elif str((b.raw or {}).get('currency') or '').upper() not in ('', 'CNY', 'RMB', '人民币'):
                    raise ValueError("非人民币出库单")
                else:
                    todo.append((b.io_id, b.q_l_id, to_business(b.io_date).date()))
    stats['未取报表'] = len(todo)
    return todo, dict(stats)


async def acquire():
    from app.core.timebase import now_business
    from run import RETRY_DIR, RetryQueue
    from resource_guard import check_capacity
    while True:
        if (RETRY_DIR/'login-required').exists():
            raise RuntimeError("聚水潭需要重新登录")
        if available(now_business()):
            try:
                check_capacity(browser=True)
                return RetryQueue(RETRY_DIR, today=now_business().date())
            except BlockingIOError:
                pass
            except RuntimeError as exc:
                if not any(word in str(exc) for word in ("负载", "可用内存", "交换空间")):
                    raise
        await asyncio.sleep(15)


async def recover(factory, start, end, apply, limit=None, *, retry_cost_ids=None):
    from check_cost import missing_costs, refresh_costs
    from run import cost_download, wait_capacity
    from pricing import fetch_freight
    ids = await inventory(factory, start, end)
    missing = await missing_costs(factory, ids)
    todo, stats = await freight_gaps(factory, ids)
    print("查询前", stats, "出库成本待查", len(missing), flush=True)
    if not apply:
        return
    if retry_cost_ids is not None:
        if not limit or len(retry_cost_ids) > min(500, limit):
            raise ValueError("指定成本补查须限制单量")
        missing = missing.intersection(retry_cost_ids)
        todo = []
    selected = sorted(missing) + [io for io, _, _ in todo if io not in missing]
    selected = set(selected[:limit])
    missing = sorted(missing & selected)
    todo = [row for row in todo if row[0] in selected]
    print("本轮最多处理", len(selected), "张出库单", flush=True)
    for offset in range(0, len(missing), 50):
        part = set(missing[offset:offset+50])
        q = await acquire()
        try:
            q.save("cost", q.data.get("cost", []) + sorted(part))
            await refresh_costs(factory, start.date(), end.date(), wait_capacity, queue=q,
                                deadline=time.monotonic()+235, export_reader=cost_download, only_ids=part,
                                retry_selected=retry_cost_ids is not None)
        finally:
            q.close()
        await asyncio.sleep(4)
    batches = groups(todo)
    errors = checked = 0
    retry = []
    retried = False
    while batches:
        batch = batches.popleft()
        q = await acquire()
        try:
            current, _ = await freight_gaps(factory, [b[0] for b in batch])
            if not current:
                continue
            expected = {track: io for io, track, _ in current}
            days = [r[2] for r in current]
            saved = await fetch_freight(factory, expected, min(days), max(days))
            remaining, seen = await freight_gaps(factory, list(expected.values()))
            verified = seen.get('有预估', 0) + seen.get('报表无预估', 0)
            checked += verified
            print("已保存", saved, "本批复核", seen, "累计复核", checked, "剩余批次", len(batches), flush=True)
            if not verified:
                raise RuntimeError("未匹配任何运单")
            retry.extend(remaining)
            errors = 0
        except (subprocess.SubprocessError, RuntimeError) as exc:
            errors += 1
            print("报表读取失败", type(exc).__name__, len(batch), flush=True)
            if errors >= 3:
                raise
            if len(batch) > 1:
                mid = len(batch)//2
                batches.extend([batch[:mid], batch[mid:]])
        finally:
            q.close()
        if not batches and retry and not retried:
            batches.extend(groups(retry))
            retried = True
        await asyncio.sleep(30 if errors else 4)
    _, stats = await freight_gaps(factory, sorted(selected))
    print("本轮回读", stats, "出库成本待查", len(await missing_costs(factory, sorted(selected))), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", required=True, type=date.fromisoformat)
    parser.add_argument("--through", required=True, type=date.fromisoformat)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--limit", type=int, help="本轮最多核对的不同出库单数，优先成本缺口")
    parser.add_argument("--retry-cost-id", type=int, action="append", help="仅重试指定的缺成本出库单，不补运费")
    args = parser.parse_args()
    if args.limit is not None and args.limit <= 0:
        parser.error("数量必须大于零")
    if args.apply and not Path('/proc/self/cgroup').read_text().strip().endswith('/crm-jst-history.service'):
        parser.error("仅允许受限的历史补查任务写入")
    from run import load_crm_environment
    sys.path.append(str(Path(__file__).resolve().parent/'pricing'))
    load_crm_environment()
    from app.main import app
    from app.core.database import SessionLocal, engine
    from app.core.timebase import today_business

    async def main():
        try:
            await recover(SessionLocal, *bounds(args.start, args.through, today_business()), args.apply, args.limit,
                          retry_cost_ids=args.retry_cost_id)
        finally:
            await engine.dispose()

    asyncio.run(main())
