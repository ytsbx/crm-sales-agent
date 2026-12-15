"""Local JST paid-order export using the authorized ERP browser session."""
import argparse
import asyncio
from datetime import date, timedelta
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from zipfile import BadZipFile

from sqlalchemy import select

from app.core.database import SessionLocal, engine
from app.core.timebase import business_day_start, today_business
from app.modules.order.jst_paid import read_export
from app.modules.shipment.model import JstShipment
from scripts.jst_paid_preflight import browser_candidates


def bsk(*parts):
    result = subprocess.run(("bsk", *parts), text=True, capture_output=True, timeout=45,
                            env={**os.environ, "BSK_AUTO_START": "0"})
    if result.returncode:
        raise RuntimeError(f"BrowserSkill {parts[0]} failed: {result.stderr.splitlines()[0][:180]}")
    return result.stdout


def get_view(session):
    # 切换页签时浏览器可能尚未生成新观察，只重读页面，不重放导出。
    for attempt in range(6):
        try:
            state = json.loads(bsk("cooperate", "sync", "--session", session))
        except RuntimeError as error:
            if "still finishing" not in str(error) or attempt == 5:
                raise
        else:
            if state.get("observation"):
                return state["context_id"], state["observation"]["text"]
        time.sleep(0.5)
    raise RuntimeError("浏览器未返回可核对的页面")


def wait_view(session, check, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        context, page = get_view(session)
        result = check(page)
        if result:
            return context, result
        time.sleep(0.4)
    raise RuntimeError("聚水潭当前页面未出现预期控件，请检查登录和导出模板")


def refs(page, pattern):
    return re.findall(r"(?m)^\s*(@e\d+) " + pattern, page)


def input_action(session, context, command, ref, *args):
    return bsk(command, ref, "--session", session, "--context", context, *args)


def navigate_orders(session):
    bsk("navigate", "https://www.erp321.com/epaas", "--session", session)
    context, page = wait_view(session, lambda page: page if refs(page, r'link ".*订单"') else None)
    if "订购到期或即将到期店铺/异常提醒" in page:
        context, close = wait_view(session, lambda p: refs(p, r'button "Close"'))
        try:
            input_action(session, context, "click", close[0])
        except RuntimeError as error:
            if "not currently actionable" not in str(error):
                raise
            context, close = wait_view(session, lambda p: refs(p, r'button "Close"'))
            input_action(session, context, "click", close[0])
    context, menu = wait_view(session, lambda p: refs(p, r'link ".*订单"'))
    input_action(session, context, "hover", menu[0])
    context, submenu = wait_view(session, lambda p: refs(p, r'button "订单" \[ctx:'))
    input_action(session, context, "click", submenu[0])
    time.sleep(1.5)


def result_count(page):
    match = re.search(r'总共 \d+ 页 (\d+) 条记录|每页记录数 共 (\d+)条 \d+/\d+页', page)
    return int(match[1] or match[2]) if match else None


def run_export(session, order_ids, downloads, inbox, dry_run):
    context, page = get_view(session)
    tabs = refs(page, r'tab "订单" \[unselected\]')
    if tabs:
        input_action(session, context, "click", tabs[0])
        wait_view(session, lambda p: refs(p, r'tab "订单" \[selected\]'))
    context, field = wait_view(session, lambda p: refs(p, r'textbox "内部订单号"'))
    value = ",".join(map(str, sorted(order_ids)))
    try:
        input_action(session, context, "fill", field[0], "--value", value)
    except RuntimeError as error:
        if "context no longer belongs" not in str(error):
            raise
        context, field = wait_view(session, lambda p: refs(p, r'textbox "内部订单号"'))
        input_action(session, context, "fill", field[0], "--value", value)
    bsk("press", "Enter", "--ref", field[0], "--session", session, "--context", context)

    def verify_scope(page):
        count = result_count(page)
        # Edge 只展示前 200 个字符。最终按完整 Excel 单号集合校验。
        filter_matches = any(
            line.rstrip().endswith((f'="{value}"', f'="{value[:200]}"'))
            for line in page.splitlines() if 'textbox "内部订单号"' in line
        )
        if count != len(order_ids) or not filter_matches:
            return None
        found = {int(n) for n in re.findall(r'(?m)^\s*StaticText "(\d{7,})"\s*$', page)}
        visible_matches = found & order_ids
        return (count, visible_matches) if visible_matches else None

    _, (matched_count, _) = wait_view(session, verify_scope)
    print(f"筛出 {matched_count}/{len(order_ids)} 单", flush=True)
    context, launch = wait_view(session, lambda p: refs(p, r'button "导出订单"(?: \[ctx: .*\])?\s*$'))
    input_action(session, context, "click", launch[-1])

    def expected_export(page):
        buttons = refs(page, r'button "导出所有符合条件的订单"\s*$')
        return buttons if result_count(page) == matched_count else None

    context, trigger = wait_view(session, expected_export)
    input_action(session, context, "click", trigger[0])
    context, confirm = wait_view(session, lambda p: (
        refs(p, r'button "确认"') if "正在操作导出订单" in p else None
    ))
    previous = {p.name for p in downloads.glob("订单_*.xlsx")}
    input_action(session, context, "click", confirm[0])

    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        for path in downloads.glob("订单_*.xlsx"):
            if path.name in previous:
                continue
            try:
                values = read_export(path)
            except (BadZipFile, ValueError, OSError):
                continue
            if set(values) != order_ids:
                continue
            print("已验文件", path.name, f"{len(values)} 单，已付合计 {sum(values.values()):.2f}", flush=True)
            if dry_run:
                return
            # Publish an already-validated complete file to the import directory.
            with tempfile.NamedTemporaryFile(dir=inbox, prefix=".jst-paid-", delete=False) as pending:
                staging = Path(pending.name)
                try:
                    with path.open("rb") as source:
                        shutil.copyfileobj(source, pending)
                    pending.flush()
                    os.utime(staging, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns))
                    os.replace(staging, inbox / path.name)
                finally:
                    staging.unlink(missing_ok=True)
            return
        time.sleep(0.5)
    raise RuntimeError("没有找到单号和已付金额均已核对的导出文件")


async def missing_orders(day):
    end = day + timedelta(days=1)
    async with SessionLocal() as session:
        ids = set((await session.execute(select(JstShipment.o_id).where(
                JstShipment.status == "Confirmed", JstShipment.order_type.contains("供销"),
                JstShipment.io_date >= business_day_start(day.year, day.month, day.day),
                JstShipment.io_date < business_day_start(end.year, end.month, end.day),
                JstShipment.o_id.is_not(None),
            ).distinct())).scalars())
        return ids


async def plan(args):
    try:
        ids = set(args.orders) if args.orders else await missing_orders(
            args.date or today_business() - timedelta(days=1))
        return await browser_candidates(ids, persist=not (args.list_only or args.dry_run))
    finally:
        await engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser")
    parser.add_argument("--download-dir", type=Path, default=Path.home() / "Downloads")
    parser.add_argument("--inbox", type=Path)
    parser.add_argument("--date", type=date.fromisoformat, help="按出库日期查待补订单，默认昨天")
    parser.add_argument("--list-only", action="store_true", help="只查待补单数，不打开聚水潭")
    parser.add_argument("--dry-run", action="store_true", help="生成并核对 Excel，跳过进入 CRM 待导入目录")
    parser.add_argument("orders", nargs="*", type=int)
    args = parser.parse_args()
    if args.orders and args.date:
        parser.error("订单号和出库日期请任选一种")
    if not args.list_only and (not args.browser or not args.inbox or not args.inbox.is_dir()
                               or not args.download_dir.is_dir()):
        parser.error("导出需提供已连接的浏览器和现有的本地目录")
    if any(not 0 < oid < 2**63 for oid in args.orders):
        parser.error("内部订单号必须是正整数")
    orders = asyncio.run(plan(args))
    print(f"本次待核对 {len(orders)} 单", flush=True)
    if args.list_only:
        return
    if not orders:
        return
    session = json.loads(bsk("session", "start", "--browser", args.browser, "--json"))["session_id"]
    try:
        navigate_orders(session)
        for offset in range(0, len(orders), 100):
            run_export(session, set(orders[offset:offset + 100]), args.download_dir, args.inbox, args.dry_run)
    finally:
        bsk("session", "stop", session)


if __name__ == "__main__":
    main()
