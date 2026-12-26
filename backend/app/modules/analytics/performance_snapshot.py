"""Rolling sales facts with a durable checkpoint. Never store users' permissions or rendered responses."""
import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import select, text

from app.core.timebase import now_business
from app.modules.shipment.model import JstShipment

log = logging.getLogger("crm.scheduler")


@dataclass(frozen=True)
class Snapshot:
    start: datetime
    end: datetime
    captured: datetime
    # shipment id -> (order id, creation time, currency)
    identity: dict
    net: dict[int, Decimal]
    first: dict[int, int]
    refunds: dict[int, Decimal]
    sales_only: set[int] = field(default_factory=set)


_current: Snapshot | None = None
_worker: asyncio.Task | None = None
_ready: asyncio.Event | None = None
_recent_ready: asyncio.Event | None = None
_PAGE_SIZE = 12000


def identity(row):
    raw = row.raw or {}
    return row.o_id, raw.get("created"), raw.get("currency")


async def build(session, now, *, on_recent=None):
    month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = (month + timedelta(days=32)).replace(day=1)
    start = month
    for _ in range(5):
        start = (start - timedelta(days=1)).replace(day=1)
    # Include yesterday even on the first of the month. Both ranges use the
    # same repeatable-read transaction and global first-shipment anchors.
    recent_start = min(month, now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1))
    recent = await _range_snapshot(session, recent_start, end, now)
    if on_recent:
        on_recent(recent)
    older = await _range_snapshot(session, start, recent_start, now)
    return Snapshot(start, end, now, older.identity | recent.identity, older.net | recent.net,
                    older.first | recent.first, older.refunds | recent.refunds,
                    older.sales_only | recent.sales_only)


async def _range_snapshot(session, start, end, now):
    from app.modules.shipment.service import _board_filters, _board_date_filters
    data = Snapshot(start, end, now, {}, {}, {}, {})
    query = select(JstShipment).where(*_board_filters(None), *_board_date_filters(start, end))
    cursor = 0
    while True:
        rows = (await session.scalars(query.where(JstShipment.id > cursor)
                                     .order_by(JstShipment.id).limit(_PAGE_SIZE))).all()
        if not rows:
            return data
        net, first, refunds = await sales_amounts(session, rows, data.sales_only)
        data.identity.update((r.id, identity(r)) for r in rows)
        data.net.update(net)
        data.first.update(first)
        data.refunds.update(refunds)
        if len(rows) < _PAGE_SIZE:
            return data
        cursor = rows[-1].id
        del rows
        await asyncio.sleep(0)


def _publish_recent(data):
    global _current
    # Boot only. During a scheduled refresh keep the previous complete result
    # visible until the next complete result is ready.
    if _current is None and _recent_ready is not None:
        _current = data
        _recent_ready.set()
        log.info("近期业绩已就绪，共 %d 张出库单", len(data.identity))


async def refresh() -> bool:
    global _current
    from app.core.database import SessionLocal
    from .performance_store import sync
    async with SessionLocal() as session, session.begin():
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        # One serial reader keeps this refresh out of PostgreSQL parallel shared memory.
        await session.execute(text("SET LOCAL max_parallel_workers_per_gather = 0"))
        result = await sync(session, now_business(), on_recent=_publish_recent)
    if result is None:
        return False
    _current = result
    log.info("业绩统计已更新，共 %d 张出库单", len(result.identity))
    return True


async def retry_missing(session, data, ids):
    """Reprice only missing first shipments from local evidence, never call ERP here."""
    from app.modules.shipment.service import _board_filters
    rows = (await session.scalars(select(JstShipment).where(
        JstShipment.id.in_(ids), *_board_filters(None)))).all()
    rows = [r for r in rows if data.identity.get(r.id) == identity(r) and r.id not in data.net]
    if not rows:
        return
    extra = set()
    net, first, refunds = await sales_amounts(session, rows, extra)
    # Publish together without yielding. A changed split belongs to a full rebuild.
    for r in rows:
        if (r.id in net and first.get(r.o_id, r.id) == r.id
                and data.first.get(r.o_id, r.id) == r.id):
            data.net[r.id] = net[r.id]
            if r.id in extra:
                data.sales_only.add(r.id)
            if r.id in refunds:
                data.refunds[r.id] = refunds[r.id]


def reconciliation_window(now):
    """Previous and next full reconciliation, in business time."""
    cutoff = now.replace(hour=1, minute=19, second=0, microsecond=0)
    cutoff -= timedelta(days=(now.weekday() + 1) % 7)  # Sunday
    period = timedelta(weeks=1)
    if cutoff > now:
        cutoff -= period
    return cutoff, cutoff + period


async def report_refresh(session, started, failures):
    """Notify once per outage. A prior failure remains visible across restarts."""
    from app.modules.notification.service import TECH_ACCOUNT, Notification, notify_roles
    from .model import SalesPerformanceSnapshot

    previous = await session.scalar(select(Notification.title).where(
        Notification.user_id == TECH_ACCOUNT[0], Notification.type == "system_alert",
        Notification.business_type == "performance_sync").order_by(Notification.id.desc()).limit(1))
    if failures:
        full = not await session.scalar(select(SalesPerformanceSnapshot.id).where(
            SalesPerformanceSnapshot.id == 1,
            SalesPerformanceSnapshot.verified_at >= reconciliation_window(started)[0]))
        if not full and failures < 3:
            return
        title = "业绩全量核对失败" if full else "业绩增量更新连续失败"
        if previous == title:
            return
        content = "最新业绩可能有延迟，系统将在一分钟内重试。请检查后台业绩统计日志。"
    else:
        if not previous or not previous.endswith("失败"):
            return
        title = "业绩统计已恢复"
        content = "本轮业绩统计已成功完成。"
    await notify_roles(session, role_codes=["admin"], type_="system_alert", title=title,
                       content=content, business_type="performance_sync")


async def run():
    from app.core.database import SessionLocal
    failures = 0
    check_recovery = True
    while True:
        started = now_business()
        try:
            completed = await refresh()
        except Exception:
            completed = False
            failures += 1
            check_recovery = True
            log.exception("业绩统计刷新失败，保留上次结果，一分钟内重试")
        _ready.set()
        _recent_ready.set()
        if completed:
            failures = 0
        if failures or (completed and check_recovery):
            try:
                async with SessionLocal.begin() as session:
                    await report_refresh(session, started, failures)
                check_recovery = bool(failures)
            except Exception:
                log.exception("业绩通知写入失败")
        now = now_business()
        _, cutoff = reconciliation_window(started)
        await asyncio.sleep(max(1, (min(cutoff, started + timedelta(minutes=1)) - now).total_seconds()))


def start():
    global _worker, _ready, _recent_ready
    from app.core.config import settings
    if settings.scheduler_enabled and settings.jst_shipment_sync_enabled and _worker is None:
        _ready = asyncio.Event()
        _recent_ready = asyncio.Event()
        _worker = asyncio.create_task(run())


async def stop():
    global _worker, _current, _ready, _recent_ready
    if _worker:
        _worker.cancel()
        await asyncio.gather(_worker, return_exceptions=True)
    if _ready:
        _ready.set()
    if _recent_ready:
        _recent_ready.set()
    _recent_ready = _ready = _worker = _current = None


async def wait_for_first_build(start=None, end=None):
    if _current is None and _recent_ready is not None:
        await _recent_ready.wait()
    # A range aggregation must never project a partial month set as a full trend.
    if start is not None and current(start, end) is None and _ready is not None:
        await _ready.wait()


def latest_snapshot():
    """Nonblocking access for readers able to price their own missing orders."""
    return _current


def current(start, end):
    data = _current
    if data and data.start <= start and end <= data.end:
        return data
    return None


async def entries(session, data, start, end, owner_ids):
    # Recheck ownership on every request, including transfers since refresh.
    from app.modules.shipment.service import _board_time
    lo, hi = _board_time(start), _board_time(end)
    stmt = select(JstShipment.id, JstShipment.sales_owner_id, JstShipment.o_id)
    if owner_ids is not None:
        stmt = stmt.where(JstShipment.sales_owner_id.in_(owner_ids))
    for sid, owner, oid in await session.execute(stmt):
        key = data.identity.get(sid)
        if key and key[0] == oid and lo <= key[1] < hi:
            if sid in data.net or data.first.get(oid, sid) == sid:
                yield owner, data.net.get(sid), key[1][:7]


async def sales_amounts(session, rows, sales_only=None):
    from app.modules.shipment.service import _board_amounts
    from .split_sales import verified_sales
    net, first, refunds = await _board_amounts(session, rows)
    extra = await verified_sales(session, rows, net, first, refunds)
    net.update(extra)
    if sales_only is not None:
        sales_only.update(extra)
    return net, first, refunds


async def amounts(session, rows):
    await wait_for_first_build()
    data = _current
    if data is None or any(data.identity.get(r.id) != identity(r) for r in rows):
        return await sales_amounts(session, rows)
    return project_amounts(data, rows)


def project_amounts(data, rows):
    return ({r.id: data.net[r.id] for r in rows if r.id in data.net},
            {r.o_id: data.first[r.o_id] for r in rows if r.o_id in data.first},
            {r.id: data.refunds[r.id] for r in rows if r.id in data.refunds})


async def grouped_amounts(session, groups):
    """Keep all batches of a split order together when falling back to live pricing."""
    from app.modules.shipment.service import _board_amounts

    await wait_for_first_build()
    data = _current
    cached, live = [], []
    for rows in groups:
        hit = data is not None and all(data.identity.get(r.id) == identity(r) for r in rows)
        (cached if hit else live).extend(rows)
    if not cached:
        return await _board_amounts(session, live)
    result = project_amounts(data, cached)
    # Distribution profit must see only the original accounting inputs.
    for sid in data.sales_only.intersection(result[0]):
        del result[0][sid]
        result[2].pop(sid, None)
    if live:
        for target, source in zip(result, await _board_amounts(session, live)):
            target.update(source)
    return result
