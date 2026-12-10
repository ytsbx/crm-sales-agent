"""聚水潭订单单向导入。先拉完分页，再一次提交。"""

import argparse
import asyncio
from datetime import UTC, date, datetime, time, timedelta
import json
import os
from pathlib import Path

from app.core.config import settings
from app.core.database import SessionLocal, engine
from app.modules.order.jst_order_store import import_orders


async def read_page(params):
    helper = Path(__file__).resolve().parents[1] / "app/modules/order/jst_order_read.py"
    process = await asyncio.create_subprocess_exec(
        settings.jst_product_reader_python, str(helper), settings.jst_product_bridge_root,
        json.dumps(params), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        env={k: v for k, v in os.environ.items() if k in ("PATH", "LANG", "LC_ALL", "TZ")},
    )
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=30)
    except BaseException:
        if process.returncode is None:
            process.kill()
        await process.wait()
        raise
    if process.returncode or len(stdout) > 2_000_000:
        raise ValueError("聚水潭订单页读取失败，未导入本批")
    return json.loads(stdout)


async def collect(start, end, *, modified, reader=read_page):
    rows = []
    for offset in range((end - start).days + 1):
        day = start + timedelta(days=offset)
        for page in range(1, settings.jst_shipment_max_pages + 1):
            result = await reader({
                "date_type": 0 if modified else 2,
                "modified_begin": datetime.combine(day, time.min).isoformat(sep=" "),
                "modified_end": datetime.combine(day, time(23, 59, 59)).isoformat(sep=" "),
                "page_index": page, "page_size": 100,
            })
            rows.extend(result["items"])
            if not result["has_next"]:
                break
        else:
            raise ValueError("聚水潭分页超出上限，未导入本批")
    return rows


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--snapshot", type=Path)
    source.add_argument("--from-date", type=date.fromisoformat)
    parser.add_argument("--to-date", type=date.fromisoformat)
    parser.add_argument("--modified", action="store_true", help="按修改日窗口抓取补录、取消等变化")
    args = parser.parse_args()
    if args.snapshot:
        if args.to_date or args.modified:
            parser.error("--snapshot 不需要日期参数")
        data = json.loads(args.snapshot.read_text(encoding="utf-8"))
        captured = datetime.fromisoformat(data["captured_at"])
        rows = data["orders"]
    else:
        if args.to_date is None or not 0 <= (args.to_date - args.from_date).days < 7:
            parser.error("请输入连续 7 天以内的日期区间")
        captured = datetime.now(UTC)
        rows = await collect(args.from_date, args.to_date, modified=args.modified)
    shops = {item.strip() for item in settings.jst_order_offline_shop_ids.split(",") if item.strip()}
    try:
        async with SessionLocal.begin() as session:
            result = await import_orders(session, rows, captured_at=captured, offline_shop_ids=shops)
        print(json.dumps(result, ensure_ascii=False))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
