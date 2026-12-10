"""聚水潭分销商名字单向采集，写入 jst_drp_partners。

分销商名字本来按订单 drp_from 带出；淘宝/拼多多的奇门分销单在订单接口查不到，
用分销商列表（jushuitan.distributor.query）兜底。这里只存名字，不建客户档案。
"""

import asyncio
import json
import os
from datetime import datetime
from pathlib import Path

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.core.config import settings
from app.core.database import SessionLocal, engine
from app.modules.shipment.model import JstDrpPartner


async def read_page(params):
    helper = Path(__file__).resolve().parents[1] / "app/modules/order/jst_drp_read.py"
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
        raise ValueError("聚水潭分销商页读取失败，未导入本批")
    return json.loads(stdout)


def _text(value):
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _dt(value):
    if not value:
        return None
    text = str(value).strip()
    for fmt in ("%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


async def collect():
    rows = []
    for page in range(1, settings.jst_shipment_max_pages + 1):
        result = await read_page({"page_index": page, "page_size": 100})
        rows.extend(result["items"])
        if not result["has_next"]:
            return rows
    raise ValueError("分销商分页超出上限")


async def main():
    rows = await collect()
    parsed = []
    for row in rows:
        drp = _text(row.get("drp_co_id"))
        if not drp:
            continue
        parsed.append({
            "drp_co_id": drp,
            "name": _text(row.get("name")),
            "salesman": _text(row.get("salesman")),
            "status": _text(row.get("status")),
            "modified": _dt(row.get("modified")),
        })
    async with SessionLocal.begin() as session:
        insert = sqlite_insert if session.get_bind().dialect.name == "sqlite" else pg_insert
        changed = 0
        for offset in range(0, len(parsed), 500):
            stmt = insert(JstDrpPartner).values(parsed[offset:offset + 500])
            result = await session.execute(stmt.on_conflict_do_update(
                index_elements=[JstDrpPartner.drp_co_id],
                set_={
                    "name": stmt.excluded.name,
                    "salesman": stmt.excluded.salesman,
                    "status": stmt.excluded.status,
                    "modified": stmt.excluded.modified,
                },
            ))
            changed += result.rowcount
    print(json.dumps({"total": len(parsed), "changed": changed}, ensure_ascii=False))
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
