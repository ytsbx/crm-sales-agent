"""Export unpriced confirmed supply orders and import their paid amounts."""
import argparse
import json
import asyncio
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from collections import deque
from datetime import date, timedelta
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

    def __init__(self, folder):
        import fcntl
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        if folder.is_symlink() or folder.stat().st_uid != os.geteuid() or folder.stat().st_mode & 0o077:
            raise RuntimeError("供销续查目录必须由任务账号独占")
        self.path = folder / "missing.json"
        self.lock = None
        try:
            self.lock = (folder / "writer.lock").open("a")
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.data = {"confirmed": [], "pending": []}
            if self.path.exists():
                data = json.loads(self.path.read_text())
                if (not isinstance(data, dict) or data.keys() != self.data.keys()
                        or any(not isinstance(ids, list) or any(type(k) is not int or not 0 < k < 2**63
                               for k in ids) for ids in data.values())):
                    raise ValueError("供销续查清单格式异常")
                self.data = data
        except Exception:
            self.close()
            raise

    def close(self):
        if self.lock:
            self.lock.close()

    def save(self, kind, ids):
        self.data[kind] = list(dict.fromkeys(ids))
        tmp = self.path.with_suffix(".tmp")
        try:
            with tmp.open("w") as out:
                os.fchmod(out.fileno(), 0o600)
                json.dump(self.data, out)
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp, self.path)
        finally:
            tmp.unlink(missing_ok=True)

    def schedule(self, kind, ids):
        # Give new orders first access, reserving slots for older misses in every batch.
        wanted = set(ids)
        old = [k for k in self.data[kind] if k in wanted]
        new = sorted(wanted.difference(old), reverse=True)
        keys = []
        for i in range(0, max(len(new), len(old)), 50):
            keys.extend(new[i:i+50])
            keys.extend(old[i:i+50])
        self.save(kind, keys)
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


class BatchScopeError(RuntimeError):
    pass


def export_batch(batch):
    # Capture the path only; website logs can include business data.
    result = subprocess.run(
        ["/usr/sbin/runuser", "-u", OWNER, "--", "env", "HOME=/var/lib/crm-jst-browser",
         "/usr/bin/node", str(EXPORTER), *map(str, batch)],
        text=True, capture_output=True, timeout=300,
    )
    if result.returncode:
        message = result.stderr
        if "短信验证" in message or "登录已失效" in message:
            raise LoginRequired("聚水潭要求重新登录或短信验证，本次已停止")
        if any(reason in message for reason in ("内部订单号筛选值不一致", "未找到：指定订单的结果数",
                                                "未找到：对应的可见内部订单号")):
            raise BatchScopeError("聚水潭筛选范围未通过校验")
        if "冷却" in message:
            raise RuntimeError("聚水潭导出冷却中，本次已停止")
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


def wait_capacity(*, browser=False):
    # Stay inside the service time limit. Never bypass resource or cgroup checks.
    for attempt in range(9):
        try:
            check_capacity(browser=browser)
            return
        except RuntimeError as exc:
            if attempt == 8 or not any(word in str(exc) for word in ("负载", "可用内存", "交换空间")):
                raise
            time.sleep(15)


async def verify_adjusted_sales(factory):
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


async def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("--plan", action="store_true")
    cli.add_argument("--verify", type=int)
    cli.add_argument("--defer-first", action="store_true")
    cli.add_argument("--through", type=date.fromisoformat, help="历史补查截止日（含），默认昨天，沿用日常回扫天数")
    cli.add_argument("--verify-window", action="store_true")
    args = cli.parse_args()
    started = time.monotonic()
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

    if args.verify_window:
        check_probe_time(now_business().hour)
        @event.listens_for(engine.sync_engine, "begin")
        def read_only(connection):
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
    checked = missing_due = 0
    pending_failed = False
    queue = None
    try:
        lower, end = supply_window(today_business(), settings.jst_shipment_lookback_days, args.through)
        print(f"出库日期 {lower} 至 {end - timedelta(days=1)}")
        async with SessionLocal() as session:
            ids = set((await session.scalars(select(JstShipment.o_id).where(
                JstShipment.io_date >= business_day_start(lower.year, lower.month, lower.day),
                JstShipment.io_date < business_day_start(end.year, end.month, end.day),
                JstShipment.status == "Confirmed", JstShipment.order_type.contains("供销"),
                JstShipment.o_id.is_not(None),
            ).distinct())).all())
        if args.verify:
            ids &= {args.verify}
        if not (readonly or args.plan or args.through):
            queue = RetryQueue(RETRY_DIR)
            # Revalidate prior IDs locally, including pending orders since confirmed.
            ids.update(queue.data["confirmed"])
            ids.update(queue.data["pending"])
            missing = await gaps(ids, unresolved)
            keys = queue.schedule("confirmed", missing)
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
            try:
                stats = await pending_sales(SessionLocal, lower, end, deadline=started + 180,
                                            queue=queue, confirmed=missing)
                pending_failed = bool(stats["deferred"])
                print("待出库业绩", stats, flush=True)
            except (LoginRequired, subprocess.TimeoutExpired):
                raise
            except Exception as exc:
                pending_failed = True
                print("待出库业绩核对中止", type(exc).__name__, flush=True)
            history = sorted(history)
            for offset in range(0, len(history), 1000):
                changed = await refresh_receivable_evidence(history[offset:offset+1000], check=wait_capacity)
                changed += await refresh_split_tracking(history[offset:offset+1000], check=wait_capacity)
                if changed:
                    print(f"核实线下订单或拆单凭证 {changed} 笔", flush=True)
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
        while groups or batches:
            # Leave time for the final export and the sales/cost checks.
            if not (readonly or args.plan) and time.monotonic() - started >= 30 * 60:
                print("补查达到时间预算，已提交批次保留，剩余按缺额续查", flush=True)
                break
            if not batches:
                if args.verify_window:
                    check_probe_time(now_business().hour)
                group = groups.popleft()
                if queue:
                    queue.rotate("confirmed", group)
                pending = await browser_candidates(set(group), persist=not (args.plan or readonly),
                                                   check=wait_capacity, reuse_client=True)
                print(f"接口核实后待网页补查 {len(pending)} 笔", flush=True)
                if args.plan or not pending:
                    continue
                batches.extend(pending[i:i+BATCH_SIZE] for i in range(0, len(pending), BATCH_SIZE))
            batch = sorted(await unresolved(set(batches.popleft())))
            if not batch:
                continue
            if args.verify_window:
                check_probe_time(now_business().hour)
            wait_capacity(browser=True)
            print(f"开始网页核对 {len(batch)} 笔", flush=True)
            try:
                raw = await asyncio.to_thread(export_batch, batch)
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
                cached = {}
                remaining = await unresolved(set(batch), cached=cached)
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
                    print(f"核对 {len(batch)} 笔，写入 {count} 笔", flush=True)
            finally:
                raw.unlink(missing_ok=True)
        if queue:
            remaining = await gaps(keys, unresolved)
            queue.keep("confirmed", remaining)
            print(f"供销金额次日续查 {len(remaining)} 笔", flush=True)
            await verify_adjusted_sales(SessionLocal)
            from check_cost import refresh_costs
            await refresh_costs(SessionLocal, lower, end, wait_capacity)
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
        if remaining:
            raise RuntimeError("仍有待补金额，请查看任务日志")
        if pending_failed:
            raise RuntimeError("待出库业绩补查未完成，请查看任务日志")
    finally:
        if queue:
            queue.close()
        await engine.dispose()


def pending_export(path, expected):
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
    try:
        for sheet in book.worksheets:
            values = sheet.values
            headers = list(next(values, ()))
            if any(headers.count(key) != 1 for key in required) or headers.count("币种") > 1:
                return {}
            for line in values:
                if not any(line):
                    continue
                data = dict(zip(headers, line))
                if not (data["是否拆单"] == data["是否合并"] == "否"
                        and "供销" in str(data["订单类型"])
                        and data["订单状态"] in ("已发货", "待发货", "发货中")):
                    dues.pop(int(data["内部订单号"]), None)
    finally:
        book.close()
    return dues


async def pending_lookup(group, todo):
    """An API payment without an order total is still missing a sales amount."""
    from jst_paid_preflight import excluded, lookup, merge_amounts

    found = await lookup({"o_ids": group}, set(group), wait_capacity)

    def missing():
        return {k for k in group if k not in found or (
            found[k].get("amount") is None and not excluded(found[k])
            and not found[k].get("sales_review") and not found[k].get("service_parent_id")
            and str(found[k].get("shop_id")) == str(todo[k].shop_id)
            and found[k].get("status") in ("Sent", "Delivering")
            and found[k].get("is_split") is False
            and "供销" in (found[k].get("order_type") or "")
        )}

    online = sorted({todo[k].so_id for k in missing() if todo[k].so_id})
    for i in range(0, len(online), 20):
        merge_amounts(found, await lookup({"so_ids": online[i:i+20]}, missing(), wait_capacity))
    left = sorted(missing())
    for i in range(0, len(left), 10):
        part = left[i:i+10]
        merge_amounts(found, await lookup({"verify_o_ids": part}, set(part), wait_capacity))
    return found, sorted(missing())


async def pending_sales(factory, lower, end, *, expected=None, deadline=None, queue=None, confirmed=()):
    from sqlalchemy import select, and_, or_
    from app.modules.shipment import service as svc
    from app.modules.shipment.model import JstShipment as S
    from app.modules.order.jst_order_store import JstOrder
    from app.modules.order.pending_sales import eligible, verified, save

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
                dues = pending_export(raw, set(batch))
                checked_web += len(batch)
                async with factory() as session:
                    async with session.begin():
                        for k in dues:
                            if await save(session, todo[k], dues[k], "web"):
                                written += 1
                                completed.add(k)
            finally:
                raw.unlink(missing_ok=True)
    if queue:
        queue.keep("pending", todo.keys() - completed)
    deferred = len(todo) - reviewed + (missing - checked_web if expected is None else 0)
    return dict(scope=len(todo), written=written, split=split, api_missing=missing,
                deferred=deferred, remaining=len(todo)-written)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (RuntimeError, ValueError, TimeoutError, subprocess.TimeoutExpired) as error:
        print(f"供销补查已停止：{type(error).__name__} " +
              (str(error) if isinstance(error, RuntimeError) else "请检查接口或浏览器状态"), file=sys.stderr)
        raise SystemExit(1)
