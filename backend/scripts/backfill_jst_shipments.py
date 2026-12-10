"""按出库日期回补聚水潭出库单（date_type=2），默认 3 天一段。

用途：把「每日同步」开启之前、以及历史漏拉的日子补回来。
口径与每日同步完全一致：in_scope 过滤 → upsert_shipment 落账（作废单同步为 Delete/Cancelled）。

跑法（worktree backend 目录下，显式指定目标库）：
    DATABASE_URL=postgresql+asyncpg://crm:***@127.0.0.1:5432/库名 \
    PYTHONPATH=. .venv/bin/python scripts/backfill_jst_shipments.py \
        --date-from 2026-09-03 --date-to 2026-12-02

    # 只统计不落库
    同上，追加 --dry-run

安全：只读写 CRM 本地库，不写聚水潭；每页独立提交，中断可重跑（io_id 幂等）。
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import date, datetime, timedelta

from app.core.database import SessionLocal
from app.modules.shipment.service import _read_page_default, in_scope, upsert_shipment


def parse_day(value: str) -> date:
    return datetime.strptime(value, "%Y-%m-%d").date()


def build_windows(date_from: date, date_to: date, chunk_days: int) -> list[tuple[date, date]]:
    """把 [date_from, date_to] 切成不超过 chunk_days 天的闭区间段。"""
    if chunk_days < 1:
        raise ValueError("chunk-days 必须 ≥ 1")
    windows: list[tuple[date, date]] = []
    cursor = date_from
    while cursor <= date_to:
        end = min(cursor + timedelta(days=chunk_days - 1), date_to)
        windows.append((cursor, end))
        cursor = end + timedelta(days=1)
    return windows


async def backfill_one_window(
    session,
    start: date,
    end: date,
    *,
    dry_run: bool,
    max_pages: int,
    label: str,
) -> dict:
    """拉一个日期段：逐页读、只统计或落账。"""
    stats = {"fetched": 0, "in_scope": 0, "inserted": 0, "updated": 0,
             "duplicate": 0, "out_of_scope": 0, "pages": 0, "error": None}
    page = 1
    while page <= max_pages:
        params = {
            "page_index": page,
            "modified_begin": f"{start} 00:00:00",
            "modified_end": f"{end} 23:59:59",
            "date_type": 2,
        }
        try:
            data = await _read_page_default(params)
        except Exception as error:  # noqa: BLE001 —— 单段失败不拖垮整轮回补
            stats["error"] = f"{type(error).__name__}: {error}"
            break

        records = data.get("records") or []
        stats["fetched"] += len(records)
        stats["pages"] += 1
        now = datetime.now().astimezone()
        for row in records:
            if not in_scope(row):
                stats["out_of_scope"] += 1
                continue
            stats["in_scope"] += 1
            if dry_run:
                continue
            _, outcome = await upsert_shipment(session, row, now=now)
            stats[{"inserted": "inserted", "updated": "updated",
                   "duplicate": "duplicate"}[outcome]] += 1
        if not dry_run:
            await session.commit()
        if not data.get("has_next"):
            break
        page += 1
    print(
        f"[{label}] {start}~{end} 页 {stats['pages']} 拉取 {stats['fetched']} "
        f"范围内 {stats['in_scope']} 新增 {stats['inserted']} 更新 {stats['updated']} "
        f"重复 {stats['duplicate']} 范围外 {stats['out_of_scope']}"
        + (f" 错误 {stats['error']}" if stats["error"] else ""),
        flush=True,
    )
    return stats


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date-from", required=True, type=parse_day)
    parser.add_argument("--date-to", required=True, type=parse_day)
    parser.add_argument("--chunk-days", type=int, default=3)
    parser.add_argument("--max-pages", type=int, default=2000)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if args.date_from > args.date_to:
        raise SystemExit("date-from 不能晚于 date-to")

    windows = build_windows(args.date_from, args.date_to, args.chunk_days)
    print(f"共 {len(windows)} 段，每段 ≤{args.chunk_days} 天"
          f"{'（仅统计，不落库）' if args.dry_run else ''}", flush=True)

    total = {"fetched": 0, "in_scope": 0, "inserted": 0, "updated": 0,
             "duplicate": 0, "out_of_scope": 0, "pages": 0}
    errors: list[str] = []
    async with SessionLocal() as session:
        for index, (start, end) in enumerate(windows, start=1):
            stats = await backfill_one_window(
                session, start, end,
                dry_run=args.dry_run, max_pages=args.max_pages,
                label=f"{index}/{len(windows)}",
            )
            for key in total:
                total[key] += stats[key]
            if stats["error"]:
                errors.append(f"{start}~{end} {stats['error']}")

    print("-" * 60)
    print(
        f"合计：{total['pages']} 页，拉取 {total['fetched']}，范围内 {total['in_scope']}，"
        f"新增 {total['inserted']}，更新 {total['updated']}，重复 {total['duplicate']}，"
        f"范围外 {total['out_of_scope']}"
    )
    if errors:
        print(f"失败 {len(errors)} 段：")
        for item in errors:
            print("  -", item)
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
