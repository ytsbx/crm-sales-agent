"""Export unpriced confirmed supply orders and import their paid amounts."""
import argparse
import asyncio
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from collections import deque
from datetime import date, timedelta
from resource_guard import check_capacity

APP = Path("/opt/crm-sales-agent/app/backend").resolve()
EXPORTER = Path("/opt/crm-jst-browser-login/export.cjs")
PRIVATE_EXPORTS = Path("/var/lib/crm-jst-browser/exports").resolve()
OWNER = "crm-jst-browser"
BATCH_SIZE = 50
FALLBACK_BATCH_SIZE = 20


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
        ["runuser", "-u", OWNER, "--", "env", "HOME=/var/lib/crm-jst-browser",
         "/usr/bin/node", str(EXPORTER), *map(str, batch)],
        text=True, capture_output=True, timeout=150,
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


async def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("--plan", action="store_true")
    cli.add_argument("--verify", type=int)
    cli.add_argument("--defer-first", action="store_true")
    cli.add_argument("--through", type=date.fromisoformat, help="历史补查截止日（含），默认昨天，沿用日常回扫天数")
    args = cli.parse_args()
    check_capacity()
    load_crm_environment()
    from sqlalchemy import select
    from openpyxl import Workbook
    from app.core.config import settings
    from app.core.database import SessionLocal, engine
    from app.core.timebase import business_day_start, today_business
    from app.modules.order.jst_paid import ingest_export, read_export
    from app.modules.shipment.model import JstShipment
    from jst_paid_preflight import browser_candidates, unresolved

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
        missing = await unresolved(ids)
        print(f"范围 {len(ids)} 笔，缺应付或实付 {len(missing)} 笔", flush=True)
        pending = await browser_candidates(set(missing), persist=not (args.plan or args.verify),
                                           check=check_capacity)
        print(f"接口核实后待网页补查 {len(pending)} 笔", flush=True)
        if args.plan or not pending:
            return
        batches = deque(pending[i:i+BATCH_SIZE] for i in range(0, len(pending), BATCH_SIZE))
        if args.defer_first:
            batches.rotate(-1)
        while batches:
            batch = sorted(await unresolved(set(batches.popleft())))
            if not batch:
                continue
            check_capacity(browser=True)
            try:
                raw = await asyncio.to_thread(export_batch, batch)
            except BatchScopeError:
                if len(batch) <= FALLBACK_BATCH_SIZE:
                    raise
                batches.extendleft(reversed([batch[i:i+FALLBACK_BATCH_SIZE]
                                             for i in range(0, len(batch), FALLBACK_BATCH_SIZE)]))
                continue
            # Never retry an ambiguous export. systemd terminates the browser tree on failure.
            try:
                dues = {}
                amounts = read_export(raw, dues=dues)
                if set(amounts) != set(batch):
                    raise RuntimeError("聚水潭导出文件订单号或金额不完整")
                if args.verify:
                    print("网页核验成功，未入库")
                    return
                remaining = await unresolved(set(batch))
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
                        count = await ingest_export(session, output)
                    print(f"核对 {len(batch)} 笔，写入 {count} 笔", flush=True)
            finally:
                raw.unlink(missing_ok=True)
        if await unresolved(set(pending)):
            raise RuntimeError("仍有待补金额，请查看任务日志")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (RuntimeError, ValueError, TimeoutError, subprocess.TimeoutExpired) as error:
        print(f"供销补查已停止：{type(error).__name__} " +
              (str(error) if isinstance(error, RuntimeError) else "请检查接口或浏览器状态"), file=sys.stderr)
        raise SystemExit(1)
