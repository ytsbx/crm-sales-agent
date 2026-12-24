"""定时核对已确认出库商品成本。"""
import asyncio
from collections import Counter, deque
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


class ScopeMismatch(RuntimeError):
    """Only a confirmed filter mismatch may be retried with fewer IDs."""


async def scoped_batches(keys, fetch, wait_capacity, deadline, *, fallback=None):
    if not keys:
        return
    def out_of_time():
        # Once export leaves ordinary orders unresolved, reserve one browser
        # slot for the existing formula check before subdividing further.
        budget = 420 if fallback else 210
        return deadline is not None and time.monotonic() + budget >= deadline

    pending = deque([sorted(keys)])
    # Limit subdivision even if a changed ERP page rejects every filter.
    for _ in range(15):
        if not pending:
            return
        if out_of_time():
            break
        wait_capacity(browser=True)
        if out_of_time():
            break
        batch = pending.popleft()
        try:
            values = await asyncio.to_thread(fetch, batch)
        except ScopeMismatch:
            if len(batch) == 1:
                print("聚水潭单号单独查询仍未匹配，保留续查", flush=True)
                yield batch, None
            else:
                mid = len(batch) // 2
                pending.extend((batch[:mid], batch[mid:]))
            continue
        yield batch, values
    if pending:
        print(f"本轮未完成筛选 {sum(map(len, pending))} 笔，保留续查", flush=True)


def read_costs(keys):
    if PROFILE_LOCK.is_symlink():
        raise RuntimeError("聚水潭浏览器使用中")
    run = subprocess.run([
        "/usr/sbin/runuser", "-u", OWNER, "--", "env", "HOME=/var/lib/crm-jst-browser",
        "/usr/bin/node", str(Path(__file__).with_name("outbound_cost.cjs")), *map(str, keys)
    ], timeout=210, capture_output=True, text=True, check=False)
    if run.returncode == 42:
        raise ScopeMismatch("网页单号范围不一致")
    run.check_returncode()
    return json.loads(run.stdout)


def recovery_window(column):
    from app.core.timebase import business_day_start, today_business
    # Bound historical gaps without shutting off new shipments after December.
    end = today_business()
    return (column >= business_day_start(2026, 11)) & (column < business_day_start(end.year, end.month, end.day))


async def missing_costs(factory, ids):
    """Revalidate by outbound ID before spending an API or browser request."""
    from sqlalchemy import select
    from app.modules.shipment.model import JstShipment as S
    from app.modules.shipment.outbound_cost import fee_codes, needs_cost, web_totals, free_missing_parts, quality_parts_only, number

    missing = set()
    for pos in range(0, len(ids), 500):
        async with factory() as session:
            ships = list(await session.scalars(select(S).where(
                S.io_id.in_(ids[pos:pos+500]), S.status == "Confirmed",
                recovery_window(S.io_date), S.o_id.is_not(None))))
            verified = await web_totals(session, ships)
            free = await free_missing_parts(session, ships)
            codes = await fee_codes(session)
            from app.modules.analytics.profit_source import verified_supply_sales
            candidates = [r for r in ships if needs_cost(r.raw or {}, codes)
                           and verified.get(r.id) is None and r.id not in free
                           and not (quality_parts_only(r.raw)
                                    and all(number(i.get("cost_price")) == 0 for i in r.raw["items"]))]
            reports = await verified_supply_sales(session, candidates)
            missing.update(r.io_id for r in candidates if r.id not in reports)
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
    save_checkpoint(path, sorted(keys))


def save_checkpoint(path, value):
    out = tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False)
    try:
        with out:
            json.dump(value, out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(out.name, path)
    finally:
        Path(out.name).unlink(missing_ok=True)


async def schedule_costs(factory, lower, end, queue, *, changed_since=None):
    from sqlalchemy import select
    from app.core.timebase import business_day_start
    from app.modules.shipment.model import JstShipment as S

    # Keep the overlap of the last successful scan. A skipped tick, a locked
    # browser or a long outage must not leave a gap between two time windows.
    checkpoint = None
    since = changed_since
    if queue and changed_since is not None:
        from datetime import datetime
        checkpoint = queue.path.with_name("cost-scan-since.json")
        if checkpoint.exists():
            previous = datetime.fromisoformat(json.loads(checkpoint.read_text()))
            since = min(previous, changed_since)

    async with factory() as session:
        scope = select(S.io_id).where(S.status == "Confirmed", S.o_id.is_not(None),
                                      recovery_window(S.io_date))
        if changed_since is None:
            scope = scope.where(S.io_date >= business_day_start(lower.year, lower.month, lower.day),
                                S.io_date < business_day_start(end.year, end.month, end.day))
        else:
            scope = scope.where(S.updated_at >= since)
        ids = set((await session.scalars(scope)).all())
        if queue and changed_since is None:
            # A changed snapshot can drop the proof even years after shipment.
            # Include existing proofs too: a split or corrected due can invalidate one.
            current = set(await session.scalars(select(S.io_id).where(
                S.status == "Confirmed", S.io_date.is_not(None), S.o_id.is_not(None),
                S.raw["_web_cost"].as_string().is_not(None))))
            ids.update(current)
            ids.update(watched(queue))
    paused = set()
    if queue:
        existing = queue.data.get("cost", [])
        async with factory() as session:
            for pos in range(0, len(existing), 500):
                paused.update(await session.scalars(select(S.io_id).where(
                    S.io_id.in_(existing[pos:pos+500]), ~recovery_window(S.io_date))))
        ids.update(existing)
    missing = await missing_costs(factory, sorted(ids - paused))
    if not queue:
        return sorted(missing)
    due = [k for k in queue.schedule("cost", missing | paused) if k not in paused]
    # schedule() has durably queued all missing IDs. Later API/browser failures
    # retry from that queue, without advancing past an incomplete local scan.
    if checkpoint is not None:
        save_checkpoint(checkpoint, changed_since.isoformat())
    # Persist retries before forgetting lost proofs, even on process interruption.
    if changed_since is None:
        watch(queue, current)
    return due


def pricing_cost(row, proof, due):
    """Only reuse an exact one-SKU sale. The formula is a total, not a unit cost."""
    from app.modules.shipment.outbound_cost import number, verified_web_costs
    if (not proof or not due or '供销Plus' not in (row.get('order_type') or '')
            or proof.get('shop_id') != str(row.get('shop_id'))
            or number(proof.get('amount')) != due
            or len(row.get('items') or []) != 1 or len(proof.get('items') or []) != 1):
        return None
    line, sale = row['items'][0], proof['items'][0]
    qty, unit = number(line.get('qty')), number(sale.get('price'))
    if (not line.get('sku_id') or line.get('combine_sku_id') or sale.get('gift') is not False
            or line['sku_id'] != sale.get('sku') or not qty or qty != number(sale.get('quantity'))
            or not unit or line.get('sale_amount') is not None):
        return None
    fee = number(proof.get('freight'))
    formula = proof.get('estimate_source')
    if fee is None or qty * unit + fee != due or not isinstance(formula, str):
        return None
    oid = int(row['o_id'])
    cost = verified_web_costs([[str(oid), formula]], {oid: due}).get(oid)
    if not cost or number(formula.rsplit('-', 1)[-1].rstrip(')')) != number(proof.get('estimated_freight')):
        return None
    return cost


async def pricing_proofs(session, rows, expected, export_only):
    from app.modules.order.distribution_evidence import lookup
    from cost_export import eligible_cny_orders
    candidates = {int(r['o_id']):r for r in rows if r.get('o_id') and
                  int(r['o_id']) in expected and int(r['o_id']) not in export_only
                  and '供销Plus' in (r.get('order_type') or '')
                  and expected[int(r['o_id'])][0] == int(r['io_id'])}
    if not candidates:
        return {}
    proofs = await lookup(session, candidates)
    if not proofs:
        return {}
    cny = await eligible_cny_orders(session, {k:expected[k] for k in proofs})
    return {k:cost for k in cny if (cost := pricing_cost(candidates[k], proofs[k], expected[k][2]))}


async def refresh_costs(factory, lower, end, wait_capacity, *, reader=None, web=None,
                        queue=None, deadline=None, api_only=False, export_reader=None, only_ids=None, retry_selected=False):
    from app.modules.shipment.service import _read_page_default
    from app.modules.shipment.outbound_cost import reconcile_costs, verified_web_costs

    if queue is None:
        keys = await schedule_costs(factory, lower, end, None)
    else:
        from sqlalchemy import select
        from app.modules.shipment.model import JstShipment as S
        # Only a bounded history replay may retry selected IDs during cooldown.
        source = queue.data["cost"] if retry_selected and only_ids else queue.due("cost")
        due = [io for io in source if only_ids is None or io in only_ids]
        allowed = set()
        async with factory() as session:
            for pos in range(0, len(due), 500):
                allowed.update(await session.scalars(select(S.io_id).where(
                    S.io_id.in_(due[pos:pos+500]), recovery_window(S.io_date))))
        keys = [k for k in due if k in allowed]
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
        # Only completed attempts consume the existing retry cooldown.
        checked = set(ids) - {v[0] for v in expected.values()}
        async def store_proofs(costs, *, sku_checked=False):
            if not costs:
                return set()
            from sqlalchemy import select
            from app.modules.shipment.model import JstShipment
            from app.modules.shipment.outbound_cost import web_totals
            proofs = {k: (*expected[k], cost) for k, cost in costs.items()}
            async with factory.begin() as session:
                await reconcile_costs(session, rows, verified=proofs, sku_checked=sku_checked)
            # Re-read after commit. Formula validation alone cannot prove adoption.
            async with factory() as session:
                ships = (await session.scalars(select(JstShipment).where(
                    JstShipment.io_id.in_([p[0] for p in proofs.values()])))).all()
                totals = await web_totals(session, ships)
                saved = {s.io_id for s in ships if s.o_id in proofs
                         and s.io_id == proofs[s.o_id][0] and s.id in totals
                         and totals[s.id] == proofs[s.o_id][3]}
            if queue and saved:
                watch(queue, watched(queue) | saved)
            return saved

        if expected and not api_only:
            async with factory() as session:
                cached = await pricing_proofs(session, rows, expected, export_only)
            if cached:
                adopted = await store_proofs(cached)
                print(f"核价公式复用 {len(cached)} 笔，入库复核通过 {len(adopted)} 笔", flush=True)
                expected = {k:v for k,v in expected.items() if v[0] not in adopted}
        if expected and not api_only and not await browser_available(deadline):
            print("浏览器仍在使用，保留待查单号，本轮继续核对接口成本", flush=True)
            api_only = True
        if expected and not api_only and (deadline is None or time.monotonic() + 210 < deadline):
            async def check_formulas(unresolved):
                if not unresolved:
                    return
                async for batch, data in scoped_batches(unresolved, web or read_costs, wait_capacity, deadline):
                    if data is not None:
                        costs = verified_web_costs(data, {k: unresolved[k] for k in batch})
                        saved = len(await store_proofs(costs))
                        print(f"网页核对 {len(batch)} 笔，入库复核通过 {saved} 笔，"
                              f"返回零成本 {sum(v == 0 for v in costs.values())} 笔", flush=True)
                    checked.update(expected[k][0] for k in batch)

            unresolved = {}
            if export_reader is not None:
                from cost_export import eligible_cny_orders, export_totals
                async with factory() as session:
                    cny_orders = await eligible_cny_orders(session, expected)

                # A missing outbound line amount makes the detail export impossible
                # to reconcile. Use a separate exact-order lookup only for orders
                # with independent CNY evidence and a single, non-split shipment.
                incomplete = {int(r["io_id"]) for r in rows
                              if any(i.get("sale_amount") is None for i in r.get("items") or [])}
                direct = {k: v[2] for k, v in expected.items()
                          if k in cny_orders and k not in export_only and v[0] in incomplete}
                await check_formulas(direct)
                export_keys = expected.keys() - direct.keys()
                reasons = {}

                def read_batch(batch):
                    subset = {k: expected[k] for k in batch}
                    with export_reader(batch) as path:
                        return export_totals(path, subset, rows, cny_orders=cny_orders, reasons=reasons)

                async for batch, costs in scoped_batches(
                        export_keys, read_batch, wait_capacity, deadline, fallback=unresolved):
                    if costs is None:
                        for k in batch:
                            if k in cny_orders and k not in export_only:
                                unresolved[k] = expected[k][2]
                            else:
                                checked.add(expected[k][0])
                        continue
                    saved = len(await store_proofs(costs, sku_checked=True))
                    summary = Counter(reasons[k] for k in batch if k in reasons)
                    if saved < len(costs):
                        summary["入库未通过"] = len(costs) - saved
                    detail = "".join(f"，{reason} {n} 笔" for reason, n in summary.items())
                    print(f"导出核对 {len(batch)} 笔，入库复核通过 {saved} 笔{detail}", flush=True)
                    for k in batch:
                        if k in costs or k in export_only:
                            checked.add(expected[k][0])
                        else:
                            unresolved[k] = expected[k][2]
            else:
                unresolved = {k: v[2] for k, v in expected.items() if k not in export_only}

            await check_formulas(unresolved)
        remaining.difference_update(set(ids) - await missing_costs(factory, ids))
        if queue:
            queue.keep("cost", remaining)
            if not api_only:
                queue.checked("cost", remaining.intersection(checked))
    print(f"商品成本待查 {initial} 张，本轮移出队列 {initial-len(remaining)} 张，剩余 {len(remaining)} 张", flush=True)
    return remaining
