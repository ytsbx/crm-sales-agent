"""定时核对已确认出库商品成本。"""
import asyncio
import json
import os
import tempfile
import time
from pathlib import Path
import subprocess

OWNER = "crm-jst-browser"
PROFILE_LOCK = Path("/var/lib/crm-jst-browser/profile/SingletonLock")


async def browser_available(deadline):
    """Wait for another reader without touching its profile or consuming the next batch."""
    if not PROFILE_LOCK.is_symlink():
        return True
    stop = time.monotonic() + 90
    if deadline is not None:
        stop = min(stop, deadline - 210)
    while PROFILE_LOCK.is_symlink():
        remaining = stop - time.monotonic()
        if remaining <= 0:
            return False
        await asyncio.sleep(min(3, remaining))
    return True


def read_costs(keys):
    if PROFILE_LOCK.is_symlink():
        raise RuntimeError("聚水潭浏览器使用中")
    run = subprocess.run([
        "/usr/sbin/runuser", "-u", OWNER, "--", "env", "HOME=/var/lib/crm-jst-browser",
        "/usr/bin/node", str(Path(__file__).with_name("outbound_cost.cjs")), *map(str, keys)
    ], timeout=210, capture_output=True, text=True, check=True)
    return json.loads(run.stdout)


async def missing_costs(factory, ids):
    """Revalidate by outbound ID before spending an API or browser request."""
    from sqlalchemy import select
    from app.modules.shipment.model import JstShipment as S
    from app.modules.shipment.outbound_cost import needs_cost, web_totals

    missing = set()
    for pos in range(0, len(ids), 500):
        async with factory() as session:
            ships = list(await session.scalars(select(S).where(
                S.io_id.in_(ids[pos:pos+500]), S.status == "Confirmed",
                S.io_date.is_not(None), S.o_id.is_not(None))))
            verified = await web_totals(session, ships)
            missing.update(r.io_id for r in ships if needs_cost(r.raw or {}) and verified.get(r.id) is None)
    return missing


def watched(queue):
    path = queue.path.with_name("verified-web-shipments.json")
    if not path.exists():
        return set()
    data = json.loads(path.read_text())
    if not isinstance(data, list) or any(type(k) is not int or not 0 < k < 2**63 for k in data):
        raise ValueError("商品成本凭证清单格式异常")
    return set(data)


def watch(queue, keys):
    # The RetryQueue writer lock covers this companion file. Never cache amounts.
    path = queue.path.with_name("verified-web-shipments.json")
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as out:
        try:
            json.dump(sorted(keys), out)
            out.flush()
            os.fsync(out.fileno())
            os.replace(out.name, path)
        finally:
            Path(out.name).unlink(missing_ok=True)


async def schedule_costs(factory, lower, end, queue, *, changed_since=None):
    from sqlalchemy import select
    from app.core.timebase import business_day_start
    from app.modules.shipment.model import JstShipment as S

    async with factory() as session:
        scope = select(S.io_id).where(S.status == "Confirmed", S.o_id.is_not(None),
                                      S.io_date.is_not(None))
        if changed_since is None:
            scope = scope.where(S.io_date >= business_day_start(lower.year, lower.month, lower.day),
                                S.io_date < business_day_start(end.year, end.month, end.day))
        else:
            # Includes late imports regardless of the original shipment date.
            scope = scope.where(S.updated_at >= changed_since)
        ids = set((await session.scalars(scope)).all())
        if queue and changed_since is None:
            # A changed snapshot can drop the proof even years after shipment.
            # Include existing proofs too: a split or corrected due can invalidate one.
            current = set(await session.scalars(select(S.io_id).where(
                S.status == "Confirmed", S.io_date.is_not(None), S.o_id.is_not(None),
                S.raw["_web_cost"].as_string().is_not(None))))
            ids.update(current)
            ids.update(watched(queue))
    if queue:
        ids.update(queue.data.get("cost", []))
    missing = await missing_costs(factory, sorted(ids))
    if not queue:
        return sorted(missing)
    due = queue.schedule("cost", missing)
    # Persist retries before forgetting lost proofs, even on process interruption.
    if changed_since is None:
        watch(queue, current)
    return due


async def refresh_costs(factory, lower, end, wait_capacity, *, reader=None, web=None,
                        queue=None, deadline=None, api_only=False, export_reader=None):
    from app.modules.shipment.service import _read_page_default
    from app.modules.shipment.outbound_cost import reconcile_costs, verified_web_costs

    keys = (queue.due("cost") if queue is not None
            else await schedule_costs(factory, lower, end, None))
    remaining = set(queue.data["cost"] if queue else keys)
    initial = len(remaining)
    for pos in range(0, len(keys), 50):
        if deadline is not None and time.monotonic() >= deadline:
            break
        group = keys[pos:pos+50]
        # An amount update or cancellation may have changed eligibility since scheduling.
        ids = sorted(await missing_costs(factory, group))
        remaining.difference_update(set(group) - set(ids))
        if queue:
            queue.rotate("cost", group)
            queue.keep("cost", remaining)
        if not ids:
            continue
        wait_capacity()
        if deadline is not None and time.monotonic() >= deadline:
            break
        response = await (reader or _read_page_default)(dict(io_ids=ids, page_index=1))
        rows = response["records"]
        if (response.get("page") != 1 or response.get("has_next") is not False
                or sorted(int(r["io_id"]) for r in rows) != ids):
            raise ValueError("出库成本补查返回范围不完整")
        async with factory.begin() as session:
            export_only = set()
            expected = await reconcile_costs(session, rows, export_only=export_only)
        web_checked = False
        if expected and not api_only and not await browser_available(deadline):
            print("浏览器仍在使用，保留待查单号，本轮继续核对接口成本", flush=True)
            api_only = True
        if expected and not api_only and (deadline is None or time.monotonic() + 210 < deadline):
            wait_capacity(browser=True)
            if deadline is not None and time.monotonic() + 210 >= deadline:
                break
            # Only a separately verified cost template may be used. Never switch
            # the shared payments template or retry a failed browser login.
            async def store_proofs(costs, *, sku_checked=False):
                if not costs:
                    return
                proofs = {k: (*expected[k], cost) for k, cost in costs.items()}
                async with factory.begin() as session:
                    await reconcile_costs(session, rows, verified=proofs, sku_checked=sku_checked)
                if queue:
                    watch(queue, watched(queue) | {proof[0] for proof in proofs.values()})

            costs = {}
            if export_reader is not None:
                from cost_export import eligible_cny_orders, export_totals
                async with factory() as session:
                    cny_orders = await eligible_cny_orders(session, expected)

                def read_batch():
                    with export_reader(sorted(expected)) as path:
                        return export_totals(path, expected, rows, cny_orders=cny_orders)

                costs = await asyncio.to_thread(read_batch)
                await store_proofs(costs, sku_checked=True)
                print(f"导出成本核验 {len(costs)} 笔", flush=True)
            unresolved = {k: v[2] for k, v in expected.items() if k not in costs and k not in export_only}
            web_checked = not unresolved
            if unresolved and (deadline is None or time.monotonic() + 210 < deadline):
                data = await asyncio.to_thread(web or read_costs, sorted(unresolved))
                costs = verified_web_costs(data, unresolved)
                await store_proofs(costs)
                web_checked = True
                print(f"网页商品成本核验 {len(costs)} 笔", flush=True)
        remaining.difference_update(set(ids) - await missing_costs(factory, ids))
        if queue:
            queue.keep("cost", remaining)
            if not api_only and (not expected or web_checked):
                queue.checked("cost", remaining.intersection(ids))
    print(f"商品成本待查 {initial} 张，本轮解决 {initial-len(remaining)} 张，剩余 {len(remaining)} 张", flush=True)
    return remaining
