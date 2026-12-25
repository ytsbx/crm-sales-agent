"""按现有缺快照补查路径批量回放历史订单。

日常同步每 5 分钟只补一批（供销Plus 最多 300 张、普通缺快照网页兜底最多 50 张、其他补查 20 张），适合日常小缺口；
历史积压上万张时需要连续跑多批。本脚本不拉「修改时间」窗口，只循环调用现有补查函数：
供销Plus 先按线上单号走正式订单接口，再用内部编号，最后才用已登录网页兜底；其他订单
先走「真正缺快照」的正式接口优先 + 已登录订单页兜底，再沿用原有的线上单号/内部编号补查。
每批独立提交，中断可重跑，已补快照会自动跳过（幂等）。

跑法（worktree backend 目录下，显式指定目标库）：
    DATABASE_URL=postgresql+asyncpg://crm:***@127.0.0.1:5432/库名 \
    PYTHONPATH=. .venv/bin/python scripts/backfill_jst_missing_orders.py --max-batches 200

    # 如要每次批量之间稍作停顿，避免挤占接口额度：
    同上，追加 --pause-ms 500
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from collections.abc import Awaitable, Callable

from sqlalchemy import exists, func, select

from app.core.config import settings
from app.core.database import SessionLocal, engine
from app.modules.order import jst_order_sync as sync
from app.modules.order.jst_order_store import JstOrder, confirmed_outbound_filters
from app.modules.shipment.model import JstShipment

logger = logging.getLogger(__name__)


async def missing_counts() -> dict[str, int]:
    """统计当前已确认出库、但没有订单快照的单数。"""
    base = (
        *confirmed_outbound_filters(),
        ~exists(select(JstOrder.order_id).where(JstOrder.order_id == JstShipment.o_id)),
    )
    async with SessionLocal() as session:
        total = await session.scalar(
            select(func.count(func.distinct(JstShipment.o_id))).where(*base)
        )
        supply = await session.scalar(
            select(func.count(func.distinct(JstShipment.o_id))).where(
                *base, JstShipment.order_type.contains("供销Plus")
            )
        )
    total = int(total or 0)
    supply = int(supply or 0)
    return {"total": total, "supply": supply, "other": total - supply}


async def replay_missing(
    *,
    max_batches: int = 200,
    pause_seconds: float = 0,
    supply_fetcher: Callable[[set[str]], Awaitable[int]] | None = None,
    orders_fetcher: Callable[[set[str]], Awaitable[int]] | None = None,
    counter: Callable[[], Awaitable[dict[str, int]]] | None = None,
    on_batch: Callable[[dict], None] | None = None,
) -> dict:
    """连续调用缺快照补查直到无进展或达到批次数上限。"""
    if max_batches < 1:
        raise ValueError("max-batches 必须 ≥ 1")
    if pause_seconds < 0:
        raise ValueError("pause-seconds 不能为负数")
    supply_fetcher = supply_fetcher or sync._fetch_missing_supply
    if orders_fetcher is None:
        async def default_orders_fetcher(shops: set[str]) -> int:
            # 真正缺快照的非供销Plus订单先走网页兜底，失败不挡原有补查。
            try:
                changed = int(await sync._fetch_missing_web_orders(shops) or 0)
            except Exception:
                logger.exception("网页订单兜底失败")
                changed = 0
            return changed + int(await sync._fetch_missing_orders(shops) or 0)

        orders_fetcher = default_orders_fetcher
    counter = counter or missing_counts
    shops = {item.strip() for item in settings.jst_order_offline_shop_ids.split(",") if item.strip()}

    supply_total = orders_total = batches = 0
    remaining = await counter()
    previous_total = remaining["total"]
    stopped = "max_batches"
    for index in range(1, max_batches + 1):
        batches = index
        supply_changed = int(await supply_fetcher(shops) or 0)
        orders_changed = int(await orders_fetcher(shops) or 0)
        supply_total += supply_changed
        orders_total += orders_changed
        remaining = await counter()
        item = {
            "batch": index,
            "supply_changed": supply_changed,
            "orders_changed": orders_changed,
            **remaining,
        }
        if on_batch:
            on_batch(item)
        # `_fetch_missing_orders` 会刷新已有快照的 synced_at，changed 不代表新增了快照；
        # 只有缺快照总数下降才算有进展，否则会在不完整老快照上空转。
        if remaining["total"] >= previous_total:
            stopped = "no_progress"
            break
        previous_total = remaining["total"]
        if pause_seconds:
            await asyncio.sleep(pause_seconds)
    return {
        "batches": batches,
        "supply_changed": supply_total,
        "orders_changed": orders_total,
        "remaining": remaining,
        "stopped": stopped,
    }


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-batches", type=int, default=200)
    parser.add_argument("--pause-ms", type=int, default=0)
    args = parser.parse_args()
    if args.max_batches < 1:
        raise SystemExit("max-batches 必须 ≥ 1")
    if args.pause_ms < 0:
        raise SystemExit("pause-ms 不能为负数")

    before = await missing_counts()
    print(
        f"开始回放缺快照：总数 {before['total']}，供销Plus {before['supply']}，"
        f"其他 {before['other']}，最多 {args.max_batches} 批",
        flush=True,
    )

    def print_batch(item: dict) -> None:
        print(
            f"[{item['batch']}] 供销 +{item['supply_changed']} 其他 +{item['orders_changed']} "
            f"剩余 {item['total']}（供销 {item['supply']} / 其他 {item['other']}）",
            flush=True,
        )

    try:
        result = await replay_missing(
            max_batches=args.max_batches,
            pause_seconds=args.pause_ms / 1000,
            on_batch=print_batch,
        )
        print("-" * 60)
        print(json.dumps(result, ensure_ascii=False), flush=True)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())