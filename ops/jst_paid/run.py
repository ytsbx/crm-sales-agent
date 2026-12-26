"""Export unpriced confirmed supply orders and import their paid amounts."""
import argparse
from contextlib import contextmanager
import json
import asyncio
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from collections import deque
from datetime import UTC, date, datetime, timedelta
from resource_guard import check_capacity

APP = Path("/opt/crm-sales-agent/app/backend").resolve()
EXPORTER = Path("/opt/crm-jst-browser-login/export.cjs")
PRIVATE_EXPORTS = Path("/var/lib/crm-jst-browser/exports").resolve()
OWNER = "crm-jst-browser"
BATCH_SIZE = 50
FALLBACK_BATCH_SIZE = 20


RETRY_DIR = Path("/var/lib/crm-jst-paid-retry")


class RetryQueue:
    """Only the scheduled writer owns this checkpoint. Never store payment data."""

    def __init__(self, folder, today=None, *, wait_seconds=0):
        self.today = today
        self.attempts = {}
        import fcntl
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        if folder.is_symlink() or folder.stat().st_uid != os.geteuid() or folder.stat().st_mode & 0o077:
            raise RuntimeError("供销续查目录必须由任务账号独占")
        self.path = folder / "missing.json"
        self.lock = None
        try:
            self.lock = (folder / "writer.lock").open("a")
            deadline = time.monotonic() + wait_seconds
            while True:
                try:
                    fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(1)
            self.data = {"confirmed": [], "pending": []}
            if self.path.exists():
                data = json.loads(self.path.read_text())
                if isinstance(data, dict):
                    self.attempts = data.pop("_retry", {})
                if (not isinstance(data, dict) or not (self.data.keys() <= data.keys() <= self.data.keys() | {"cost", "offline", "exceptions", "pending_retry", "split"})
                        or any(not isinstance(ids, list) or any(type(k) is not int or not 0 < k < 2**63
                               for k in ids) for ids in data.values())):
                    raise ValueError("供销续查清单格式异常")
                if not isinstance(self.attempts, dict):
                    raise ValueError("续查日期格式异常")
                for kind, records in self.attempts.items():
                    if kind not in data or not isinstance(records, dict):
                        raise ValueError("续查类型异常")
                    allowed = set(map(str, data[kind]))
                    for key, record in records.items():
                        if (key not in allowed or not isinstance(record, list) or len(record) != 2
                                or type(record[0]) is not int or not 1 <= record[0] <= 3
                                or type(record[1]) is not int or not 1 <= record[1] <= date.max.toordinal()):
                            raise ValueError("续查次数或日期异常")
                self.data = data
        except Exception:
            self.close()
            raise

    def close(self):
        if self.lock:
            self.lock.close()

    def due(self, kind):
        if self.today is None:
            return self.data[kind]
        records = self.attempts.get(kind, {})
        ready = []
        for key in self.data[kind]:
            count, last = records.get(str(key), (0, 0))
            if not count or self.today.toordinal() - last >= (7 if count == 3 else 1):
                ready.append(key)
        return ready

    def checked(self, kind, ids):
        # Count completed lookups on distinct business days, never queued or timed-out work.
        if self.today is None or not ids:
            return
        records = self.attempts.setdefault(kind, {})
        day = self.today.toordinal()
        for key in ids:
            count, last = records.get(str(key), (0, 0))
            if day > last:
                records[str(key)] = [min(3, count + 1), day]
        self.save(kind, self.data[kind])

    def save(self, kind, ids):
        self.data[kind] = list(dict.fromkeys(ids))
        if kind in self.attempts:
            records = self.attempts.pop(kind)
            kept = {str(k): records[str(k)] for k in self.data[kind] if str(k) in records}
            if kept:
                self.attempts[kind] = kept
        tmp = self.path.with_suffix(".tmp")
        try:
            with tmp.open("w") as out:
                os.fchmod(out.fileno(), 0o600)
                json.dump({**self.data, "_retry": self.attempts} if self.attempts else self.data, out)
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp, self.path)
        finally:
            tmp.unlink(missing_ok=True)

    def schedule(self, kind, ids):
        # Give new orders first access, reserving slots for older misses in every batch.
        wanted = set(ids)
        old = [k for k in self.data.get(kind, []) if k in wanted]
        new = sorted(wanted.difference(old), reverse=True)
        keys = []
        width = 25 if kind == "cost" else 50
        for i in range(0, max(len(new), len(old)), width):
            keys.extend(new[i:i+width])
            keys.extend(old[i:i+width])
        self.save(kind, keys)
        return self.due(kind)

    def pending_retry(self, limit, *, mark=True):
        # One extra pass on the first day only, behind never-checked orders.
        if not self.today or limit <= 0:
            return []
        records = self.attempts.get("pending", {})
        first = [k for k in self.data["pending"]
                 if records.get(str(k)) == [1, self.today.toordinal()]]
        if not first and "pending_retry" not in self.data:
            return []
        keys = self.schedule("pending_retry", first)[:limit]
        if mark:
            self.checked("pending_retry", keys)
        return keys

    def rotate(self, kind, batch):
        # A timeout must not make the same first group block every following day.
        attempted = set(batch)
        self.save(kind, [k for k in self.data[kind] if k not in attempted] + list(batch))

    def keep(self, kind, missing):
        self.save(kind, [k for k in self.data[kind] if k in missing])


async def gaps(ids, unresolved):
    missing = set()
    ordered = sorted(ids)
    for pos in range(0, len(ordered), 1000):
        missing.update(await unresolved(set(ordered[pos:pos+1000])))
    return missing


def load_crm_environment():
    pid = subprocess.check_output(
        ["systemctl", "show", "--value", "-p", "MainPID", "crm-sales.service"], text=True,
    ).strip()
    if not pid.isdecimal() or pid == "0":
        raise RuntimeError("CRM 服务未运行")
    for item in Path(f"/proc/{pid}/environ").read_bytes().split(b"\0"):
        key, marker, value = item.partition(b"=")
        if marker and (key.startswith((b"JST_", b"DB_")) or key == b"DATABASE_URL"):
            os.environ[os.fsdecode(key)] = os.fsdecode(value)
    os.chdir(APP)
    sys.path.insert(0, str(APP))


class LoginRequired(RuntimeError):
    pass


class ExportCooldown(RuntimeError):
    pass


class BatchScopeError(RuntimeError):
    pass


@contextmanager
def cost_download(batch):
    from check_cost import ScopeMismatch
    try:
        path = export_batch(batch, cost=True)
    except BatchScopeError as exc:
        raise ScopeMismatch("成本导出筛选范围不一致") from exc
    try:
        yield path
    finally:
        path.unlink(missing_ok=True)


def export_batch(batch, *, cost=False):
    # Capture the path only; website logs can include business data.
    result = subprocess.run(
        ["/usr/sbin/runuser", "-u", OWNER, "--", "env", "HOME=/var/lib/crm-jst-browser",
         "/usr/bin/node", str(EXPORTER), *(["--cost"] if cost else []), *map(str, batch)],
        text=True, capture_output=True, timeout=210 if cost else 300,
    )
    if result.returncode:
        message = result.stderr
        if "短信验证" in message or "登录已失效" in message:
            raise LoginRequired("聚水潭要求重新登录或短信验证，本次已停止")
        if any(reason in message for reason in ("内部订单号筛选值不一致", "未找到：指定订单的结果数",
                                                "未找到：对应的可见内部订单号")):
            raise BatchScopeError("聚水潭筛选范围未通过校验")
        if "冷却" in message:
            raise ExportCooldown("聚水潭导出冷却中，保留队列等下轮重试")
        for reason in ("内部订单号筛选值不一致", "未找到：指定订单的结果数",
                       "未找到：对应的可见内部订单号", "未找到：订单菜单",
                       "未找到：订单表", "未找到：导出已筛订单", "未找到：导出确认说明",
                       "服务器未按时收到文件", "导出文件名异常"):
            if reason in message:
                raise RuntimeError(f"聚水潭导出失败：{reason}")
        raise RuntimeError("聚水潭网页导出失败，本次已停止")
    raw = Path(result.stdout.strip()).resolve(strict=True)
    if raw.parent != PRIVATE_EXPORTS or raw.suffix != ".xlsx" or not raw.is_file():
        raise RuntimeError("浏览器返回了非预期文件")
    return raw


def supply_window(today, days, through=None):
    """Historical runs use the same bounded window, never a partial business day."""
    if through is not None and through >= today:
        raise ValueError("供销补查截止日必须早于今天")
    end = through + timedelta(days=1) if through else today
    return end - timedelta(days=days), end


def check_probe_time(hour):
    if not 2 <= hour < 5:
        raise RuntimeError("供销只读核验仅限凌晨 2 至 5 点")


async def pause_for_login(folder, factory):
    from app.modules.notification.service import notify_roles
    marker = folder / "login-required"
    if marker.exists():
        return
    async with factory.begin() as session:
        await notify_roles(session, role_codes=["admin"], type_="system_alert",
                           title="聚水潭网页补查已暂停",
                           content="请管理员重新登录聚水潭并恢复补查。缺失金额会保留，接口同步仍会继续。")
    marker.touch(mode=0o600)


def wait_capacity(*, browser=False):
    if browser and (RETRY_DIR / "login-required").exists():
        raise RuntimeError("等待管理员恢复聚水潭网页登录")
    # Stay inside the service time limit. Never bypass resource or cgroup checks.
    for attempt in range(9):
        try:
            check_capacity(browser=browser)
            return
        except RuntimeError as exc:
            if attempt == 8 or not any(word in str(exc) for word in ("负载", "可用内存", "交换空间")):
                raise
            time.sleep(15)


async def verify_adjusted_sales(factory, *, deadline=None):
    """Order API sync has already identified adjustments. Only review those missing proof."""
    from sqlalchemy import select
    from app.modules.order.jst_order_store import JstOrder
    from app.modules.order.jst_sales_review import save_report, pending_refs
    async with factory() as session:
        rows = (await session.execute(select(JstOrder.order_id, JstOrder.payload).where(
            JstOrder.payload["sales_review"]["ref"].as_string().is_not(None)))).all()
    versions = {oid: data["sales_review"]["version"] for oid, data in rows}
    refs = pending_refs(rows)
    for start in range(0, len(refs), 15):
        if deadline and time.monotonic() + 240 >= deadline:
            raise RuntimeError("调账核实剩余时间不足，待下轮继续")
        wait_capacity(browser=True)
        batch = refs[start:start+15]
        result = subprocess.run([
            "/usr/sbin/runuser", "-u", OWNER, "--", "env", "HOME=/var/lib/crm-jst-browser",
            "/usr/bin/node", str(Path(__file__).with_name("sales_report.cjs")), *batch,
        ], capture_output=True, text=True, timeout=120)
        if result.returncode:
            raise RuntimeError("聚胜算核实失败，调账单保留待核")
        report = json.loads(result.stdout)
        async with factory.begin() as session:
            count = await save_report(session, batch, report, versions)
        print(f"聚胜算查询 {len(batch)} 个原单，已核实 {count} 笔业绩", flush=True)


async def missing_offline(factory, ids):
    """Only carry offline orders already eligible for the daily evidence lookup."""
    from sqlalchemy import select
    from app.modules.order.jst_order_read import service_order_filter
    from app.modules.order.jst_order_store import JstOrder
    from app.modules.shipment.model import JstShipment as S

    missing = set()
    async with factory() as session:
        for pos in range(0, len(ids), 1000):
            missing.update((await session.scalars(select(S.o_id).outerjoin(
                JstOrder, JstOrder.order_id == S.o_id).where(
                S.o_id.in_(ids[pos:pos+1000]), S.status == "Confirmed", S.io_date.is_not(None),
                S.shop_name.startswith("线下批发"), ~S.order_type.contains("供销"),
                ~service_order_filter(S.order_type),
                JstOrder.order_id.is_(None)))).all())
        if missing:
            from app.modules.payment.jst_exceptions import verified, FREE
            from app.modules.order.jst_paid import exported_supply_totals
            proofs = await verified(session, missing, {}, await exported_supply_totals(session, missing))
            missing.difference_update(k for k, proof in proofs.items() if proof["status"] == FREE)
    return missing


async def check_recent_offline(factory, queue, since):
    from sqlalchemy import select
    from app.modules.shipment.model import JstShipment as S
    from jst_paid_preflight import refresh_receivable_evidence

    async with factory() as session:
        ids = set((await session.scalars(select(S.o_id).where(
            S.updated_at >= since, S.shop_name.startswith("线下批发"),
            S.o_id.is_not(None), S.status == "Confirmed").distinct())).all())
    ids.update(queue.data.get("offline", []))
    if not ids:
        return
    missing = await missing_offline(factory, sorted(ids))
    ready = queue.schedule("offline", missing)[:100]
    if ready:
        queue.rotate("offline", ready)
        await refresh_receivable_evidence(ready, check=wait_capacity)
        left = await missing_offline(factory, ready)
        queue.checked("offline", left)
        queue.keep("offline", (missing - set(ready)) | left)


def sales_window(now):
    # Beijing time. Leave 02:00 free for the monthly freight statement.
    if now.hour not in (0, 1, 3, 4, 5):
        return None
    return now.date() - timedelta(days=3), now.date()


async def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("--hourly", action="store_true")
    cli.add_argument("--plan", action="store_true")
    cli.add_argument("--verify", type=int)
    cli.add_argument("--defer-first", action="store_true")
    cli.add_argument("--through", type=date.fromisoformat, help="历史补查截止日（含），默认昨天，沿用日常回扫天数")
    cli.add_argument("--verify-window", action="store_true")
    args = cli.parse_args()
    if args.hourly and (args.verify_window or args.through or args.plan or args.verify is not None or args.defer_first):
        cli.error("半小时任务不可与其他模式混用")
    started = time.monotonic()
    budget = 6 * 60 if args.hourly else 30 * 60
    cost_deadline = started + (15 if args.hourly else 40) * 60
    if args.verify_window and (args.through or args.verify is not None or args.plan):
        cli.error("只读核验只能使用日常窗口")
    readonly = args.verify_window or args.verify is not None
    if not args.verify_window and Path("/proc/self/cgroup").read_text().strip().endswith("/crm-jst-paid-probe.service"):
        cli.error("核验服务必须只读")
    wait_capacity()
    load_crm_environment()
    from sqlalchemy import select, event
    from openpyxl import Workbook
    from app.core.config import settings
    from app.core.database import SessionLocal, engine
    from app.core.timebase import business_day_start, today_business, now_business
    from app.modules.order.jst_paid import ingest_export, read_export
    from app.modules.shipment.model import JstShipment
    from jst_paid_preflight import browser_candidates, unresolved
    from jst_paid_preflight import RelayConnectTimeout

    if args.verify_window:
        check_probe_time(now_business().hour)
        @event.listens_for(engine.sync_engine, "begin")
        def read_only(connection):
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
    checked = missing_due = 0
    pending_failed = False
    queue = None
    costs_ready = False
    try:
        now = now_business()
        today = now.date() if args.hourly else today_business()
        window = sales_window(now) if args.hourly else None
        check_sales = not args.hourly or window is not None
        lower, end = ((today, today + timedelta(days=1)) if args.hourly else
                      supply_window(today, settings.jst_shipment_lookback_days, args.through))
        if args.hourly:
            since = datetime.now(UTC) - timedelta(hours=2)
            if window:
                from app.modules.shipment.service import _board_created_column
                start, stop = window
                created = _board_created_column()
                scope = (JstShipment.updated_at >= business_day_start(start.year, start.month, start.day),
                         JstShipment.io_date.is_not(None), created < stop.isoformat())
                print(f"夜间核对 {start} 以来变动的昨日及以前建单和续查队列")
            else:
                print("跳过供销业绩与成本补查，保留回款和明细任务")
        else:
            scope = (JstShipment.io_date >= business_day_start(lower.year, lower.month, lower.day),
                     JstShipment.io_date < business_day_start(end.year, end.month, end.day))
            print(f"出库日期 {lower} 至 {end - timedelta(days=1)}")
        ids = set()
        if check_sales:
            async with SessionLocal() as session:
                ids = set((await session.scalars(select(JstShipment.o_id).where(
                    *scope,
                    JstShipment.status == "Confirmed", JstShipment.order_type.contains("供销"),
                    JstShipment.o_id.is_not(None),
                ).distinct())).all())
        if args.verify:
            ids &= {args.verify}
        if not (readonly or args.plan or args.through):
            try:
                queue = RetryQueue(RETRY_DIR, today=today, wait_seconds=0 if args.hourly else 300)
            except BlockingIOError:
                if not args.hourly:
                    raise
                print("日常核对正在运行，本轮跳过，下轮继续", flush=True)
                return
            if args.hourly and (RETRY_DIR / "login-required").exists():
                raise RuntimeError("等待管理员恢复聚水潭网页登录")
            # Revalidate prior IDs locally, including pending orders since confirmed.
            missing, keys = set(), []
            if check_sales:
                ids.update(queue.data["confirmed"])
                ids.update(queue.data["pending"])
                missing = await gaps(ids, unresolved)
                keys = queue.schedule("confirmed", missing)
            from check_cost import schedule_costs, refresh_costs
            if args.hourly:
                if window:
                    lower, end = window
                    # Overlap three business days, including changes since a missed run.
                    changed = business_day_start(lower.year, lower.month, lower.day)
                    await schedule_costs(SessionLocal, lower, end, queue, changed_since=changed)
                    costs_ready = True
                try:
                    await check_recent_offline(SessionLocal, queue, since)
                except RelayConnectTimeout:
                    print("线下原单连接超时，保留队列，继续核对供销", flush=True)
                    pending_failed = True
            else:
                await schedule_costs(SessionLocal, lower, end, queue)
                costs_ready = True
                from jst_paid_preflight import refresh_receivable_evidence, refresh_split_tracking
                from app.modules.order.jst_order_read import service_order_filter
                # Keep the evidence query inside the same window as the daily export.
                async with SessionLocal() as session:
                    history = set((await session.scalars(select(JstShipment.o_id).where(
                        JstShipment.io_date >= business_day_start(lower.year, lower.month, lower.day),
                        JstShipment.io_date < business_day_start(end.year, end.month, end.day),
                        JstShipment.status == "Confirmed", JstShipment.o_id.is_not(None),
                        (~service_order_filter(JstShipment.order_type) | JstShipment.order_type.contains('补发订单')),
                        (JstShipment.order_type.contains("供销") | JstShipment.shop_name.startswith("线下批发")),
                    ).distinct())).all())
                offline = await missing_offline(SessionLocal, sorted(history | set(queue.data.get("offline", []))))
                if offline or "offline" in queue.data:
                    ready = queue.schedule("offline", offline)
                    history = (history - offline) | set(ready)
                history = sorted(history)
                try:
                    stats = await pending_sales(SessionLocal, lower, end, deadline=started + 180,
                                                queue=queue, confirmed=missing)
                    pending_failed = bool(stats["deferred"])
                    print("待出库业绩", stats, flush=True)
                except (LoginRequired, subprocess.TimeoutExpired, subprocess.CalledProcessError):
                    raise
                except Exception as exc:
                    pending_failed = True
                    print("待出库业绩核对中止", type(exc).__name__, flush=True)
                for offset in range(0, len(history), 1000):
                    try:
                        changed = await refresh_receivable_evidence(history[offset:offset+1000], check=wait_capacity)
                        changed += await refresh_split_tracking(history[offset:offset+1000], check=wait_capacity)
                    except RelayConnectTimeout:
                        pending_failed = True
                        print("线下凭证连接超时，保留队列，继续核对供销", flush=True)
                        break
                    queue.checked("offline", offline.intersection(history[offset:offset+1000]))
                    if changed:
                        print(f"核实线下订单或拆单凭证 {changed} 笔", flush=True)
                if queue.data.get("offline"):
                    queue.keep("offline", await missing_offline(SessionLocal, queue.data["offline"]))
                    print(f"线下原单待续查 {len(queue.data['offline'])} 笔", flush=True)
                if ids and time.monotonic() + 105 < started + budget:
                    from app.modules.order.jst_order_store import read_page as read_split_page
                    from split_recovery import daily as recover_splits, web_hints, collect_payments, web_parent_ids
                    try:
                        await recover_splits(SessionLocal, scope, queue, reader=read_split_page,
                                             browser=lambda ids: web_hints(ids, EXPORTER, OWNER),
                                             payments=lambda keys, hints: collect_payments(
                                                 keys, hints, EXPORTER, OWNER, wait_capacity, started + budget),
                                             parent_search=lambda refs: web_parent_ids(
                                                 refs, EXPORTER, OWNER, wait_capacity, started + budget,
                                                 login_error=LoginRequired),
                                             check=wait_capacity)
                    except (ValueError, TimeoutError, subprocess.TimeoutExpired) as exc:
                        pending_failed = True
                        print("拆单关系暂未核实，已保留续查队列", type(exc).__name__, flush=True)
        else:
            missing = await gaps(ids, unresolved)
            keys = sorted(missing, reverse=True)
        print(f"范围 {len(ids)} 笔，缺应付或实付 {len(missing)} 笔", flush=True)
        # browser_candidates rechecks each batch locally before any external request.
        groups = deque(keys[i:i+100] for i in range(0, len(keys), 100))
        if args.defer_first:
            groups.rotate(-1)
        batches = deque()
        deferred = 0
        completed_for_budget = False
        processed = set()
        offline_web = set()
        traced_splits = set()
        while groups or batches:
            # Leave time for the final export and the sales/cost checks.
            if not (readonly or args.plan) and time.monotonic() - started >= budget:
                completed_for_budget = True
                print("补查达到时间预算，已提交批次保留，剩余按缺额续查", flush=True)
                break
            if not batches:
                if args.verify_window:
                    check_probe_time(now_business().hour)
                group = groups.popleft()
                if queue:
                    queue.rotate("confirmed", group)
                try:
                    pending = await browser_candidates(set(group), persist=not (args.plan or readonly),
                                                       check=wait_capacity, reuse_client=True,
                                                       offline_web=offline_web if queue else None)
                except (TimeoutError, ValueError) as exc:
                    if not args.hourly or not queue:
                        raise
                    print("已出库接口未通过", len(group), type(exc).__name__, flush=True)
                    if len(group) > FALLBACK_BATCH_SIZE:
                        groups.extend(group[i:i+FALLBACK_BATCH_SIZE] for i in range(0,len(group),FALLBACK_BATCH_SIZE))
                    else:
                        deferred += len(group)
                    continue
                print(f"接口核实后待网页补查 {len(pending)} 笔", flush=True)
                if queue:
                    queue.checked("confirmed", set(group) - set(pending))
                if args.plan or not pending:
                    continue
                size = BATCH_SIZE
                if offline_web.intersection(pending):
                    # Positive split matches must never enter the ordinary amount
                    # import. Check them before paying the cost of a full export.
                    split_ids, linked = await trace_missing_splits(
                        SessionLocal, queue, offline_web.intersection(pending), started + budget)
                    traced_splits.update(linked)
                    deferred += len(split_ids - linked)
                    pending = [oid for oid in pending if oid not in split_ids]
                    if not pending:
                        continue
                    print("接口未提供完整原单，改用网页导出和拆合单核验", flush=True)
                    size = FALLBACK_BATCH_SIZE
                batches.extend(pending[i:i+size] for i in range(0, len(pending), size))
            batch = sorted(await unresolved(set(batches.popleft())))
            if not batch:
                continue
            if args.verify_window:
                check_probe_time(now_business().hour)
            wait_capacity(browser=True)
            if queue and time.monotonic() - started >= budget:
                completed_for_budget = True
                break
            processed.update(batch)
            print(f"开始网页核对 {len(batch)} 笔", flush=True)
            try:
                raw = await asyncio.to_thread(export_batch, batch)
            except ExportCooldown as exc:
                if not queue:
                    raise
                print(str(exc), flush=True)
                if pending_failed or deferred:
                    raise RuntimeError("另有待核验任务未完成")
                return
            except BatchScopeError:
                if len(batch) <= FALLBACK_BATCH_SIZE:
                    deferred += len(batch)
                    print(f"网页返回范围不符，保留 {len(batch)} 笔待核", flush=True)
                    continue
                batches.extendleft(reversed([batch[i:i+FALLBACK_BATCH_SIZE]
                                             for i in range(0, len(batch), FALLBACK_BATCH_SIZE)]))
                continue
            # Never retry an ambiguous export. systemd terminates the browser tree on failure.
            try:
                dues = {}
                amounts = read_export(raw, dues=dues)
                if set(amounts) != set(batch):
                    raise RuntimeError("聚水潭导出文件订单号或金额不完整")
                if readonly:
                    checked += len(batch)
                    missing_due += len(set(batch) - dues.keys())
                    print(f"只读核验 {len(batch)} 笔，导出含应付 {len(dues)} 笔", flush=True)
                    continue
                from jst_paid_preflight import validate_web_scope
                from app.modules.order.jst_paid import exported_supply_totals, paid_value
                async with SessionLocal() as session:
                    replacements = set(await session.scalars(select(JstShipment.o_id).where(
                        JstShipment.o_id.in_(batch), JstShipment.order_type.contains("补发订单"))))
                validate_web_scope(raw, set(batch), replacements)
                if any(dues.get(k) != amounts[k] for k in replacements):
                    raise ValueError("补发金额不一致，不自动计入待收")
                eligible = set(batch)
                if offline_web.intersection(batch):
                    # Require independent web evidence even if the workbook lacks status columns.
                    wait_capacity(browser=True)
                    checked_web = await asyncio.to_thread(pending_web_scope, eligible)
                    eligible = verified_scope(eligible, checked_web, dues, amounts, replacements)
                    deferred += len(batch) - len(eligible)
                    print(f"网页确认非拆合供销 {len(eligible)} 笔，其余保留待查", flush=True)
                cached = {}
                remaining = await unresolved(eligible, cached=cached)
                if not remaining:
                    continue
                with tempfile.TemporaryDirectory(prefix='crm-verified-paid-') as folder:
                    output = Path(folder) / ("auto_" + raw.name)
                    workbook = Workbook(write_only=True)
                    sheet = workbook.create_sheet()
                    sheet.append(("内部订单号", "已付金额", "币种", "应付金额"))
                    for oid in sorted(remaining):
                        sheet.append((str(oid), str(amounts[oid]), "CNY", str(dues[oid]) if oid in dues else None))
                    workbook.save(output)
                    async with SessionLocal.begin() as session:
                        known = await exported_supply_totals(session, set(remaining))
                        for oid in remaining:
                            snapshot, _ = cached[oid]
                            previous_paid, previous_due = known.get(oid, (None, None))
                            for old, new in ((previous_paid, amounts[oid]), (previous_due, dues.get(oid)),
                                             (paid_value(snapshot.get("paid_amount")), amounts[oid]),
                                             (paid_value(snapshot.get("amount")), dues.get(oid))):
                                if old is not None and new is not None and old != new:
                                    raise ValueError("网页与已核金额冲突，未写入")
                        count = await ingest_export(session, output)
                    if queue:
                        queue.checked("confirmed", remaining)
                    print(f"核对 {len(batch)} 笔，写入 {count} 笔", flush=True)
            finally:
                raw.unlink(missing_ok=True)
        if queue:
            remaining = await gaps(keys, unresolved)
            if check_sales:
                queue.keep("confirmed", (missing - set(keys)) | remaining)
            print(f"供销金额待续查 {len(queue.data['confirmed'])} 笔", flush=True)
            if not args.hourly:
                if (os.path.isfile("/opt/crm-jst-local/enabled")
                        and os.path.samefile(EXPORTER.with_name("refund_scope.cjs"), "/opt/crm-jst-local/proxy.cjs")
                        and time.monotonic() + 120 < started + budget):
                    try:
                        await review_cases(SessionLocal, started + budget)
                    except (ValueError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                        pending_failed = True
                        print("供销售后网页核查未完成", type(exc).__name__, flush=True)
                # A 45-minute service budget includes login, resource waits and final cleanup.
                await verify_adjusted_sales(SessionLocal, deadline=started + 42 * 60)
            if args.hourly and time.monotonic() + 260 < cost_deadline:
                from receivable_check import refresh
                await refresh(SessionLocal, wait_capacity, queue=queue)
            if args.hourly and time.monotonic() + 360 < cost_deadline:
                try:
                    recent = today - timedelta(days=2)
                    try:
                        await check_pending_lines(SessionLocal, recent)
                    except (TimeoutError, ValueError) as exc:
                        print("线下待出库明细未完成", type(exc).__name__, flush=True)
                        pending_failed = True
                    if window:
                        stats = await pending_sales(SessionLocal, *window, deadline=min(
                            time.monotonic() + 360, cost_deadline - 300),
                            queue=queue, confirmed=missing, adaptive=True)
                        pending_failed |= bool(stats.get("failed"))
                        print("待出库业绩", stats, flush=True)
                except (LoginRequired, subprocess.TimeoutExpired, subprocess.CalledProcessError):
                    raise
                except Exception as exc:
                    pending_failed = True
                    print("待出库核验未完成", type(exc).__name__, flush=True)
            if costs_ready:
                costs_ready = False
                try:
                    await refresh_costs(SessionLocal, lower, end, wait_capacity, queue=queue,
                                        deadline=cost_deadline, export_reader=cost_download)
                except ExportCooldown as exc:
                    print("成本补查", str(exc), flush=True)
        if deferred:
            raise RuntimeError(f"有 {deferred} 笔网页范围未核实，未写入")
        if args.plan:
            return
        if readonly:
            print(f"只读核验完成 {checked} 笔，导出缺应付 {missing_due} 笔，未入库")
            if missing_due:
                raise RuntimeError("导出应付不完整")
            return
        if not queue:
            remaining = await gaps(keys, unresolved)
        # The gap is still queued. A saved reference completes only this pass.
        outstanding = remaining - traced_splits
        if outstanding and not (args.hourly and queue and completed_for_budget and not outstanding.intersection(processed)):
            raise RuntimeError("仍有待补金额，请查看任务日志")
        if pending_failed:
            raise RuntimeError("待出库业绩补查未完成，请查看任务日志")
    except Exception as failure:
        stderr = str(getattr(failure, "stderr", ""))
        if queue and (isinstance(failure, LoginRequired) or "登录已失效" in stderr or "短信验证" in stderr):
            await pause_for_login(RETRY_DIR, SessionLocal)
        # Never start another browser after a failed export. The outbound API is independent.
        if costs_ready and queue.data.get("cost"):
            try:
                await refresh_costs(SessionLocal, lower, end, wait_capacity, queue=queue,
                                    deadline=cost_deadline, api_only=True)
            except Exception as exc:
                print("出库成本接口补查中止，已保留续查队列", type(exc).__name__, flush=True)
        raise
    finally:
        if queue:
            queue.close()
        await engine.dispose()


def verified_scope(batch, checked_web, dues, amounts, replacements):
    """补发也需通过供销网页非拆合核验，且实付和应付均明确、相等。"""
    return {oid for oid in batch if oid in checked_web and dues.get(oid) is not None
            and amounts.get(oid) is not None
            and (oid not in replacements or amounts[oid] == dues[oid])}


def case_rows(rows, expected):
    """Positive observations only. Never infer a refund from a return or a missing row."""
    import re
    result, cases = {}, set()
    if not isinstance(rows, list) or not rows:
        raise ValueError("售后页未返回记录")
    for row in rows:
        if not isinstance(row, list) or len(row) != 6 or not all(isinstance(v, str) for v in row):
            raise ValueError("售后记录格式异常")
        case, oid, kind, status, qty, amount = row
        if (not re.fullmatch(r"[1-9][0-9]{0,18}", case) or case in cases
                or oid not in expected or not re.fullmatch(r"[一-龥]{1,16}", kind)
                or not re.fullmatch(r"[一-龥]{1,16}", status)
                or not all(re.fullmatch(r"[0-9]{1,15}(?:[.][0-9]{1,10})?", v) for v in (qty, amount))):
            raise ValueError("售后单号、归属或金额异常")
        cases.add(case)
        result.setdefault(oid, []).append(dict(case=case, kind=kind, status=status, qty=qty, amount=amount))
    return result


def fetch_cases(ids):
    result = subprocess.run(
        ["/usr/sbin/runuser", "-u", OWNER, "--", "env", "HOME=/var/lib/crm-jst-browser",
         "/usr/bin/node", str(EXPORTER.with_name("refund_scope.cjs")), "--supply-cases", *ids],
        text=True, capture_output=True, timeout=115, check=True)
    return case_rows(json.loads(result.stdout), set(ids))


def partner_candidate(ship, order, name):
    import re
    from app.modules.order.pending_sales import eligible
    from app.modules.order.jst_paid import paid_value
    d = order.payload
    partner = ship.drp_co_id_from
    old = str(d.get("distributor_id"))
    if (not eligible(ship, reuse=True) or ship.status != "Confirmed" or not ship.raw_digest
            or ship.order_type != "普通订单,供销Plus" or d.get("order_type") != ship.order_type
            or ship.o_id != order.order_id or str(d.get("shop_id")) != ship.shop_id
            or not re.fullmatch(r"[1-9]\d{0,15}", partner or "") or old == partner
            or not re.fullmatch(r"[1-9]\d{0,15}", old)
            or not re.fullmatch(r"[一-龥A-Za-z0-9（）()·-]{2,80}", name or "")
            or name != d.get("distributor_name") or not order.online_order_no
            or d.get("is_split") is not True or d.get("status") != "Sent"
            or d.get("channel") != "供销分销" or "售后" in (ship.labels or "")
            or "特殊单" in (ship.labels or "") or any(d.get(k) for k in (
                "is_merge","merged_split","original_order_id","service_parent_id","service_case_id",
                "unsupported_currency","payment_conflict","invalid_payment_fields","sales_review"))
            or not paid_value(d.get("amount")) or paid_value(d["amount"]) != paid_value(d.get("paid_amount"))):
        return None
    return dict(partner=partner, previous=old, name=name, shop=ship.shop_id, digest=ship.raw_digest,
                online=order.online_order_no, due=str(d["amount"]), source="供销已发货")


def fetch_partners(expected):
    from app.modules.order.jst_paid import paid_value
    (partner, name), = {(v["partner"], v["name"]) for v in expected.values()}
    result = subprocess.run(
        ["/usr/sbin/runuser", "-u", OWNER, "--", "env", "HOME=/var/lib/crm-jst-browser",
         "/usr/bin/node", str(EXPORTER.with_name("refund_scope.cjs")), "--sent-partner",
         partner, name, *expected], text=True, capture_output=True, timeout=115, check=True)
    rows = json.loads(result.stdout)
    verified = {}
    if not isinstance(rows, list) or len(rows) != len(expected):
        raise ValueError("供销网页未返回完整订单")
    for oid, channel, company, amount, numbers in rows:
        if (oid not in expected or oid in verified or channel != partner or company != name
                or not isinstance(numbers, list) or numbers.count(expected[oid]["online"]) != 1
                or paid_value(amount) != paid_value(expected[oid]["due"])):
            raise ValueError("供销网页与出库或金额不一致")
        verified[oid] = expected[oid]
    return verified


async def review_partners(factory, pending, deadline):
    from sqlalchemy import select
    from app.modules.shipment.model import JstShipment as S, JstDrpPartner as D
    from app.modules.order.jst_order_store import JstOrder as O
    from app.modules.analytics.split_review import save_reviews
    from app.core.timebase import today_business
    groups = {}
    async with factory() as db:
        for offset in range(0, len(pending), 500):
            stmt = (select(S, O, D.name).join(O, O.order_id==S.o_id)
                    .join(D, D.drp_co_id==S.drp_co_id_from)
                    .where(S.id.in_(pending[offset:offset+500]), D.status=="生效", O.q_is_split.in_(("true","1"))))
            for ship, order, name in await db.execute(stmt):
                proof = partner_candidate(ship, order, name)
                if proof:
                    groups.setdefault(proof["partner"], {})[str(ship.o_id)] = proof
    for group in groups.values():
        ids = sorted(group)
        for start in range(0,len(ids),10):
            if time.monotonic()+120 >= deadline:
                return
            wait_capacity(browser=True)
            batch = {key:group[key] for key in ids[start:start+10]}
            verified = await asyncio.to_thread(fetch_partners, batch)
            async with factory() as db:
                await save_reviews(db, {k:dict(v, day=today_business().isoformat()) for k,v in verified.items()})
                await db.commit()
            print(f"供销分销商网页核对通过 {len(verified)} 笔", flush=True)


async def review_cases(factory, deadline, *, folder=RETRY_DIR):
    from app.modules.analytics.performance_store import Store, unpack
    from app.modules.shipment.model import JstShipment as S
    from app.modules.integration.model import ExternalRecord as E
    from app.modules.order.pending_sales import eligible
    from app.core.timebase import today_business
    from sqlalchemy import select
    today = today_business().isoformat()
    async with factory() as db:
        row = await db.get(Store, 1)
        if not row:
            return
        snap, _ = await asyncio.to_thread(unpack, row.payload)
        from app.modules.analytics.split_review import KIND, save_reviews
        # Already counted originals still need to see a later return or refund.
        tracked = set(await db.scalars(select(E.external_id).where(E.system_type=="jushuitan",
                E.object_type==KIND, E.shop_id=="*")))
        pending = [key for key,(oid,created,_) in snap.identity.items()
                   if created and "2026-12-01" <= created[:10] < today and oid
                   and (key not in snap.net or str(oid) in tracked) and snap.first.get(oid, key) == key]
        candidates = {}
        for offset in range(0, len(pending), 500):
            for ship in await db.scalars(select(S).where(S.id.in_(pending[offset:offset+500]))):
                if (eligible(ship, reuse=True) and ship.status == "Confirmed"
                        and ship.order_type == "普通订单,供销Plus" and "售后" in (ship.labels or "")
                        and ship.raw_digest and snap.identity[ship.id][0] == ship.o_id):
                    candidates[str(ship.o_id)] = ship.raw_digest
        keys = list(candidates)
        for offset in range(0,len(keys),500):
            for oid in await db.scalars(select(E.order_key).where(E.system_type=="jushuitan",
                    E.object_type=="order_after_sale", E.order_key.in_(keys[offset:offset+500]))):
                candidates.pop(oid, None)
    path = folder / "supply-case-review.json"
    if path.is_symlink():
        raise ValueError("售后核查文件异常")
    previous = json.loads(path.read_text()) if path.exists() else {}
    current = {k:v for k,v in previous.items() if k in candidates and v.get("digest")==candidates[k]}
    ids = sorted((k for k in candidates if current.get(k,{}).get("day")!=today),
                 key=lambda k:(current.get(k,{}).get("attempt",""),k))
    def save():
        with tempfile.NamedTemporaryFile(mode="w", dir=folder, delete=False) as f:
            json.dump(current, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(f.name, path)
    if current != previous:
        save()
    for offset in range(0,len(ids),14):
        wait_capacity(browser=True)
        if time.monotonic()+120 >= deadline:
            break
        batch = ids[offset:offset+14]
        records = await asyncio.to_thread(fetch_cases,batch)
        for k in batch:
            current[k] = dict(digest=candidates[k], attempt=today, day=today if k in records else None,
                              cases=records.get(k,[]))
        save()
        print(f"供销售后网页核查 {len(batch)} 笔，有记录 {len(records)} 笔，未改金额",flush=True)
    async with factory() as db:
        await save_reviews(db, {k:v for k,v in current.items() if v.get("attempt")==today})
        await db.commit()
    remaining = sum(current.get(k,{}).get("day")!=today for k in candidates)
    print(f"供销售后 {len(candidates)} 笔，待续查 {remaining} 笔",flush=True)
    await review_partners(factory, pending, deadline)
    return remaining


def pending_web_scope(expected, *, split=False):
    result = subprocess.run(
        ["/usr/sbin/runuser", "-u", OWNER, "--", "env", "HOME=/var/lib/crm-jst-browser",
         "/usr/bin/node", str(EXPORTER.with_name("pending_scope.cjs")),
         *(["--sent-split"] if split else []), *map(str, sorted(expected))],
        text=True, capture_output=True, timeout=120, check=True,
    )
    ids = json.loads(result.stdout)
    if (not isinstance(ids, list) or any(type(k) is not str or k not in set(map(str, expected)) for k in ids)
            or len(ids) != len(set(ids))):
        raise ValueError("网页供销核验范围异常")
    return set(map(int, ids))


async def split_anchors(factory, ids):
    """No ERP order / no aftersale. Never turn this lookup into a payment."""
    from sqlalchemy import select
    from app.modules.integration.model import ExternalRecord as E
    from app.modules.order.jst_order_store import JstOrder as O
    from app.modules.order.jst_paid import EXPORT_KIND, SYSTEM
    from app.modules.order.pending_sales import eligible
    from app.modules.shipment.model import JstShipment as S

    async with factory() as db:
        rows = (await db.scalars(select(S).where(S.o_id.in_(ids), S.status == "Confirmed"))).all()
        exclude = set(await db.scalars(select(O.order_id).where(O.order_id.in_(ids))))
        keys = list(map(str, ids))
        for kind, field in (("order_after_sale", E.order_key), (EXPORT_KIND, E.external_id)):
            exclude.update(int(k) for k in await db.scalars(select(field).where(
                E.system_type == SYSTEM, E.object_type == kind, field.in_(keys))))
        anchors = {}
        for row in rows:
            if row.o_id in anchors:
                exclude.add(row.o_id)
            if (not eligible(row, reuse=True) or row.order_type != "普通订单,供销Plus"
                    or not row.raw_digest or not row.io_id or not row.io_date):
                exclude.add(row.o_id)
            anchors[row.o_id] = dict(io_id=str(row.io_id), digest=row.raw_digest, shop=str(row.shop_id))
        return {k:v for k,v in anchors.items() if k not in exclude}


def record_split_ref(folder, oid, anchor, reference):
    """Only a lookup hint for follow-up. Never a verified parent or amount."""
    from split_recovery import REFERENCE
    if not isinstance(reference, str) or not REFERENCE.fullmatch(reference):
        return False
    directory = folder / "split-references"
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink() or directory.stat().st_uid != os.geteuid() or directory.stat().st_mode & 0o077:
        raise RuntimeError("拆单查询目录不安全")
    path = directory / f"{oid}.json"
    value = dict(oid=oid, **anchor, original=reference)
    if path.is_symlink():
        raise ValueError("拆单查询文件异常")
    if path.exists():
        # Never silently replace conflicting evidence.
        return json.loads(path.read_text()) == value
    with tempfile.NamedTemporaryFile(dir=directory, mode="w", delete=False) as out:
        tmp = Path(out.name)
        try:
            json.dump(value, out)
            out.flush()
            os.fsync(out.fileno())
            os.link(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    return True


async def trace_missing_splits(factory, queue, ids, deadline):
    """Batch the positive split check separately. Ordinary misses are not proof."""
    from split_recovery import web_hints, BATCH_SIZE as ref_limit
    confirmed, linked = set(), set()
    ordered = sorted(ids)
    for start in range(0, len(ordered), FALLBACK_BATCH_SIZE):
        anchors = await split_anchors(factory, ordered[start:start+FALLBACK_BATCH_SIZE])
        if not anchors:
            continue
        wait_capacity(browser=True)
        if time.monotonic() + 120 >= deadline:
            break
        matches = sorted(await asyncio.to_thread(pending_web_scope, set(anchors), split=True))
        confirmed.update(matches)
        print(f"缺原单供销 {len(anchors)} 笔，已发货非合并拆单 {len(matches)} 笔", flush=True)
        for offset in range(0, len(matches), ref_limit):
            part = matches[offset:offset+ref_limit]
            wait_capacity(browser=True)
            if time.monotonic() + 180 >= deadline:
                return confirmed, linked
            hints = await asyncio.to_thread(web_hints, part, EXPORTER, OWNER)
            current = await split_anchors(factory, part)
            saved = {oid for oid in part if current.get(oid) == anchors[oid]
                     and record_split_ref(queue.path.parent, oid, anchors[oid], hints.get(oid))}
            # Retain the payment gap; only back off completed lookups.
            queue.checked("confirmed", saved)
            linked.update(saved)
            print(f"已发货拆单 {len(part)} 笔，核实原始单号 {len(saved)} 笔，付款另核", flush=True)
    return confirmed, linked


def pending_export(path, expected, *, verify_scope=None):
    """Every line of an order must independently rule out split/merge ambiguity."""
    from openpyxl import load_workbook
    from app.modules.order.jst_paid import read_export
    from jst_paid_preflight import validate_web_scope

    validate_web_scope(path, expected)
    dues = {}
    if set(read_export(path, dues=dues)) != expected:
        raise ValueError("网页订单范围不完整")
    required = ("内部订单号", "订单类型", "订单状态", "是否拆单", "是否合并", "应付金额", "已付金额")
    book = load_workbook(path, read_only=True, data_only=True)
    needs_scope = False
    try:
        for sheet in book.worksheets:
            values = sheet.values
            headers = list(next(values, ()))
            core = ("内部订单号", "应付金额", "已付金额")
            if any(headers.count(k) != 1 for k in core) or any(headers.count(k) > 1 for k in (*required, "币种", "状态")):
                return {}
            complete = all(key in headers for key in required)
            if not complete:
                if verify_scope is None:
                    return {}
                needs_scope = True
            for line in values:
                if not any(line):
                    continue
                data = dict(zip(headers, line))
                if (any(data.get(k) != "否" for k in ("是否拆单", "是否合并") if k in headers)
                        or ("订单类型" in headers and "供销" not in str(data.get("订单类型")))
                        or any(data.get(k) not in ("已发货", "待发货", "发货中")
                               for k in ("订单状态", "状态") if k in headers)
                        or str(data.get("币种") or "").strip().upper() not in ("", "CNY", "RMB", "人民币")
                        or data.get("应付金额") is None or data.get("已付金额") is None):
                    dues.pop(int(data["内部订单号"]), None)
    finally:
        book.close()
    if needs_scope and dues:
        checked = verify_scope(set(dues))
        return {k: v for k, v in dues.items() if k in checked}
    return dues


async def pending_lookup(group, todo, *, initial=None, bulk_only=False):
    """An API payment without an order total is still missing a sales amount."""
    from jst_paid_preflight import excluded, lookup, merge_amounts

    found = (await lookup({"o_ids": group}, set(group), wait_capacity)
             if initial is None else {k: dict(initial[k]) for k in group if k in initial})

    def missing():
        return {k for k in group if k not in found or (
            found[k].get("amount") is None and not excluded(found[k])
            and not found[k].get("sales_review") and not found[k].get("service_parent_id")
            and str(found[k].get("shop_id")) == str(todo[k].shop_id)
            and found[k].get("status") in ("Sent", "Delivering")
            and found[k].get("is_split") is False
            and "供销" in (found[k].get("order_type") or "")
        )}

    if bulk_only:
        return found, sorted(missing())
    online = sorted({todo[k].so_id for k in missing() if todo[k].so_id})
    for i in range(0, len(online), 20):
        merge_amounts(found, await lookup({"so_ids": online[i:i+20]}, missing(), wait_capacity))
    left = sorted(missing())
    # A single reader has a 30-second timeout including the relay's rate limiter.
    for i in range(0, len(left), 5):
        part = left[i:i+5]
        merge_amounts(found, await lookup({"verify_o_ids": part}, set(part), wait_capacity))
    return found, sorted(missing())


async def process_pending(factory, todo, keys, deadline, queue):
    """First collect bulk evidence, then spend only the remaining window on individual checks."""
    from app.modules.order.pending_sales import verified, save, save_split

    # Share the window with confirmed orders and costs. Never launch parallel browsers.
    if time.monotonic() >= deadline:
        return dict(scope=len(todo), written=0, split=0, api_missing=0,
                    deferred=len(keys), failed=0, remaining=len(todo))
    cap = min(300, max(1, int((deadline - time.monotonic()) / 60)) * 100)
    keys = keys[:cap]
    second_pass = queue.pending_retry(40 - len(keys), mark=False) if len(keys) < 40 else []
    keys = keys + second_pass
    initial, completed, checked, failed = {}, set(), set(), set()
    waiting = []
    split = 0

    async def commit(dues, source):
        nonlocal written
        if not dues:
            return
        accepted = set()
        async with factory() as session:
            async with session.begin():
                for k, due in dues.items():
                    if todo[k].pay_amount is not None and todo[k].pay_amount != due:
                        failed.add(k)
                        continue
                    if await save(session, todo[k], due, source):
                        accepted.add(k)
        completed.update(accepted)
        written += len(accepted)

    async def persist_api(batch, found, left):
        nonlocal split, written
        dues = {}
        for k in set(batch) - set(left):
            data = found.get(k, {})
            due = verified(todo[k], data)
            if due is not None:
                dues[k] = due
            elif data.get("is_split"):
                split += 1
                async with factory() as session, session.begin():
                    if await save_split(session, todo[k], data):
                        completed.add(k)
                        written += 1
        await commit(dues, "api")
        checked.update(set(batch) - set(left))
        queue.checked("pending", set(batch) - set(left))

    written = 0
    bulk = deque(keys[i:i+100] for i in range(0,len(keys),100))
    while bulk and time.monotonic() + 5 < deadline:
        batch = bulk.popleft()
        try:
            found, left = await pending_lookup(batch, todo, bulk_only=True)
        except (TimeoutError, ValueError) as exc:
            print("待出库批量接口未通过", len(batch), type(exc).__name__, flush=True)
            queue.rotate("pending", batch)
            if len(batch) > 20:
                bulk.extend(batch[i:i+20] for i in range(0,len(batch),20))
            else:
                failed.update(batch)
            continue
        await persist_api(batch, found, left)
        initial.update(found)
        wanted = set(left)
        waiting.extend(k for k in batch if k in wanted)
    print("待出库批量接口", len(keys), "保存", written, "需逐单核验", len(waiting), flush=True)
    groups = deque(waiting[i:i+FALLBACK_BATCH_SIZE] for i in range(0,len(waiting),FALLBACK_BATCH_SIZE))
    # Give another group a turn, then isolate rejected scopes while time remains.
    retries = deque()
    fresh_since_error = False
    while (groups or retries) and time.monotonic() + 80 < deadline:
        retrying = bool(retries) and (not groups or fresh_since_error)
        batch = (retries if retrying else groups).popleft()
        fresh_since_error = not retrying
        queue.rotate("pending", batch)
        stage = "逐单接口"
        try:
            found, left = await pending_lookup(batch, todo, initial=initial)
            await persist_api(batch, found, left)
            if not left:
                continue
            batch = left
            if time.monotonic() + 60 >= deadline:
                break
            stage = "网页筛选"
            wait_capacity(browser=True)
            if time.monotonic() + 60 >= deadline:
                break
            raw = await asyncio.to_thread(export_batch, batch)
            try:
                stage = "导出文件"
                dues = await asyncio.to_thread(pending_export, raw, set(batch),
                                               verify_scope=pending_web_scope)
            finally:
                raw.unlink(missing_ok=True)
        except (TimeoutError, BatchScopeError, ValueError) as exc:
            print("待出库", stage, "未通过", len(batch), type(exc).__name__, flush=True)
            if not retrying and len(batch) > 1:
                mid = len(batch)//2
                retries.extend((batch[:mid],batch[mid:]))
                fresh_since_error = False
            else:
                failed.update(batch)
            continue
        await commit(dues, "web")
        checked.update(batch)
        queue.checked("pending", batch)
        print("待出库网页核验", len(batch), "凭证齐全", len(dues), flush=True)
    if second_pass:
        queue.checked("pending_retry", set(second_pass) & checked)
    queue.keep("pending", todo.keys() - completed)
    return dict(scope=len(todo), written=written, split=split, api_missing=len(waiting),
                deferred=len(set(keys)-checked), failed=len(failed), remaining=len(todo)-written)


async def check_pending_lines(factory, lower):
    from sqlalchemy import select
    from app.modules.shipment import service as svc
    from app.modules.order.jst_order_store import JstOrder
    from app.modules.order.pending_sales import save_lines
    from jst_paid_preflight import lookup

    S = svc.JstShipment
    async with factory() as session:
        rows = (await session.scalars(select(S).where(
            *svc._board_filters(None), S.status == "WaitConfirm", S.shop_name.startswith("线下批发"),
            ~S.order_type.contains("供销"), S.amount_status == svc.AMOUNT_ANOMALY,
            S.pay_amount.is_not(None), S.o_id.is_not(None), S.q_created >= lower.isoformat(),
            ~S.o_id.in_(select(JstOrder.order_id))).order_by(S.id.desc()))).all()
        done = await svc._board_reconciled(session, rows)
        todo = [r for r in rows if r.id not in done][:10]
        if not todo:
            return
        items = await svc.shipment_items_map(session, [r.id for r in todo])
    ids = sorted({r.o_id for r in todo})
    found = await lookup({"verify_o_ids": ids}, set(ids), wait_capacity)
    count = 0
    async with factory() as session:
        async with session.begin():
            for row in todo:
                if row.o_id in found and await save_lines(session, row, items.get(row.id), found[row.o_id]):
                    count += 1
    print(f"待出库无需发货项目核实 {count} 笔", flush=True)


async def pending_sales(factory, lower, end, *, expected=None, deadline=None, queue=None, confirmed=(), limit=None,
                        adaptive=False):
    from sqlalchemy import select, and_, or_
    from app.modules.shipment import service as svc
    from app.modules.shipment.model import JstShipment as S
    from app.modules.order.jst_order_store import JstOrder
    from app.modules.order.pending_sales import eligible, verified, save, save_split

    async with factory() as session:
        scope = and_(svc._board_created_column() >= lower.isoformat(), svc._board_created_column() < end.isoformat())
        if queue and queue.data["pending"]:
            scope = or_(scope, svc._board_ids(session, S.o_id, queue.data["pending"]))
        rows = (await session.scalars(select(S).where(
            *svc._board_filters(None), S.status == "WaitConfirm", S.order_type.contains("供销"),
            scope,
            ~S.o_id.in_(select(JstOrder.order_id))))).all()
        net, first, _ = await svc._board_amounts(session, rows)
        todo = {r.o_id: r for r in rows if eligible(r) and first.get(r.o_id) == r.id and r.id not in net}
    if expected is not None and len(todo) != expected:
        raise ValueError(f"出库范围已变化 {len(todo)}")
    for oid in confirmed:
        todo.pop(oid, None)
    keys = queue.schedule("pending", todo) if queue else sorted(todo, reverse=True)
    if adaptive:
        return await process_pending(factory, todo, keys, deadline, queue)
    keys = keys[:limit]
    if queue and limit and len(keys) < limit:
        keys += queue.pending_retry(limit - len(keys))
    completed = set()
    written = split = missing = reviewed = checked_web = 0
    for offset in range(0, len(keys), 100):
        if deadline and time.monotonic() >= deadline:
            break
        group = keys[offset:offset+100]
        if queue:
            queue.rotate("pending", group)
        found, left = await pending_lookup(group, todo)
        reviewed += len(group)
        async with factory() as session:
            async with session.begin():
                for k, data in found.items():
                    due = verified(todo[k], data)
                    if due is not None:
                        if await save(session, todo[k], due, "api"):
                            written += 1
                            completed.add(k)
                    elif data.get("is_split"):
                        split += 1
                        if await save_split(session, todo[k], data):
                            written += 1
                            completed.add(k)
        if queue:
            queue.checked("pending", set(group) - set(left))
        missing += len(left)
        if expected is not None:
            continue  # one-off reconciliation is API only
        for i in range(0, len(left), FALLBACK_BATCH_SIZE):
            if deadline and time.monotonic() >= deadline:
                break
            batch = left[i:i+FALLBACK_BATCH_SIZE]
            wait_capacity(browser=True)
            raw = await asyncio.to_thread(export_batch, batch)
            try:
                dues = await asyncio.to_thread(pending_export, raw, set(batch), verify_scope=pending_web_scope)
                checked_web += len(batch)
                print(f"待出库网页核验 {len(batch)} 笔，凭证齐全 {len(dues)} 笔", flush=True)
                async with factory() as session:
                    async with session.begin():
                        for k in dues:
                            if await save(session, todo[k], dues[k], "web"):
                                written += 1
                                completed.add(k)
                if queue:
                    queue.checked("pending", batch)
            finally:
                raw.unlink(missing_ok=True)
    if queue:
        queue.keep("pending", todo.keys() - completed)
    deferred = len(keys) - reviewed + (missing - checked_web if expected is None else 0)
    return dict(scope=len(todo), written=written, split=split, api_missing=missing,
                deferred=deferred, remaining=len(todo)-written)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (RuntimeError, ValueError, TimeoutError, subprocess.TimeoutExpired) as error:
        print(f"供销补查已停止：{type(error).__name__} " +
              (str(error) if isinstance(error, RuntimeError) else "请检查接口或浏览器状态"), file=sys.stderr)
        raise SystemExit(1)
