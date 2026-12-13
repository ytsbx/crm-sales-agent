"""补取聚水潭出库单创建时间。默认仅生成计划；--apply 才更新目标库。

只补 raw.created，不修改出库日期、状态、金额、归属或表结构。
运行前显式加载目标环境变量；生产执行须另行获得发布/数据回填授权。
"""
import argparse
import asyncio
import json
from pathlib import Path

from sqlalchemy import select

from app.core.database import SessionLocal
from app.modules.shipment.model import JstShipment
from app.modules.shipment.service import (
    BOARD_VOID_STATUSES, FORMAT, LOCAL, _digest, _dt, _read_page_default,
)


async def build_plan(records, reader):
    missing = [r for r in records if not _dt((r["raw"] or {}).get("created"))]
    plan, unresolved = [], []
    for offset in range(0, len(missing), 50):
        batch = missing[offset:offset + 50]
        response = await reader({"page_index": 1, "io_ids": [r["io_id"] for r in batch]})
        if response.get("page") != 1 or response.get("has_next") is not False:
            raise ValueError("按出库单号补取的分页不完整，停止回填")
        source = {}
        for value in response.get("records", []):
            key = int(value["io_id"])
            if key in source:
                raise ValueError("补取接口返回重复出库单号")
            source[key] = value
        for record in batch:
            created = _dt(source.get(record["io_id"], {}).get("created"))
            if created is None:
                unresolved.append({"io_id": record["io_id"], "status": record["status"]})
                continue
            plan.append({"id": record["id"], "io_id": record["io_id"],
                         "expected_digest": _digest(record["raw"] or {}),
                         "created": created.astimezone(LOCAL).strftime(FORMAT)})
    return plan, unresolved


async def apply_plan(session, plan):
    # Caller commits the entire plan once. A changed row aborts the transaction.
    for value in plan:
        row = (await session.execute(select(JstShipment).where(
            JstShipment.id == value["id"], JstShipment.io_id == value["io_id"],
        ).with_for_update())).scalar_one()
        if _digest(row.raw or {}) != value["expected_digest"]:
            raise ValueError("回填期间出库单已变化，请重新生成计划")
        row.raw = {**(row.raw or {}), "created": value["created"]}
        row.raw_digest = _digest(row.raw)
    await session.flush()


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    async with SessionLocal() as session:
        rows = (await session.execute(select(JstShipment))).scalars().all()
        records = [{"id": r.id, "io_id": r.io_id, "raw": r.raw, "status": r.status} for r in rows]
        await session.rollback()
    plan, unresolved = await build_plan(records, _read_page_default)
    summary = {"total": len(records), "planned": len(plan), "unresolved": unresolved,
               "applied": False}
    args.output.write_text(json.dumps({**summary, "plan": plan}, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.apply:
        if any(r["status"] not in BOARD_VOID_STATUSES for r in unresolved):
            raise ValueError("仍有有效出库单无法取得真实建单时间，拒绝部分回填")
        async with SessionLocal.begin() as session:
            await apply_plan(session, plan)
        summary["applied"] = True
        args.output.write_text(json.dumps({**summary, "plan": plan}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
