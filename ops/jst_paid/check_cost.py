"""定时核对已确认出库商品成本。"""
import asyncio
import json
from pathlib import Path
import subprocess

OWNER = "crm-jst-browser"


def read_costs(keys):
    if Path("/var/lib/crm-jst-browser/profile/SingletonLock").is_symlink():
        raise RuntimeError("聚水潭浏览器使用中")
    run = subprocess.run([
        "/usr/sbin/runuser", "-u", OWNER, "--", "env", "HOME=/var/lib/crm-jst-browser",
        "/usr/bin/node", str(Path(__file__).with_name("outbound_cost.cjs")), *map(str, keys)
    ], timeout=210, capture_output=True, text=True, check=True)
    return json.loads(run.stdout)


async def refresh_costs(factory, lower, end, wait_capacity, *, reader=None, web=None):
    from sqlalchemy import select
    from app.core.timebase import business_day_start
    from app.modules.shipment.model import JstShipment
    from app.modules.shipment.service import _read_page_default
    from app.modules.shipment.outbound_cost import needs_cost, reconcile_costs, verified_web_costs

    cursor = 0
    while True:
        async with factory() as session:
            page = (await session.execute(select(JstShipment.io_id, JstShipment.raw).where(
                JstShipment.io_date >= business_day_start(lower.year, lower.month, lower.day),
                JstShipment.io_date < business_day_start(end.year, end.month, end.day),
                JstShipment.status == "Confirmed", JstShipment.o_id.is_not(None),
                JstShipment.io_id > cursor).order_by(JstShipment.io_id).limit(50))).all()
        if not page:
            break
        cursor = page[-1][0]
        ids = [key for key, raw in page if needs_cost(raw or {})]
        if not ids:
            continue
        wait_capacity()
        response = await (reader or _read_page_default)(dict(io_ids=ids, page_index=1))
        rows = response["records"]
        if (response.get("page") != 1 or response.get("has_next") is not False
                or sorted(int(r["io_id"]) for r in rows) != ids):
            raise ValueError("出库成本补查返回范围不完整")
        async with factory.begin() as session:
            expected = await reconcile_costs(session, rows)
        if expected:
            wait_capacity(browser=True)
            data = await asyncio.to_thread(web or read_costs, sorted(expected))
            costs = verified_web_costs(data, {k: v[2] for k, v in expected.items()})
            verified = {k: (*expected[k], cost) for k, cost in costs.items()}
            async with factory.begin() as session:
                await reconcile_costs(session, rows, verified=verified)
            print(f"网页商品成本核验 {len(costs)} 笔", flush=True)
