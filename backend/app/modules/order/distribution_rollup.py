"""Distribution aggregates for all-scope readers. Never persist a user's filtered view."""
import json
from sqlalchemy import text


async def refresh_batch(session, limit=5000):
    from .jst_order_store import read_orders
    if not await session.scalar(text("SELECT pg_try_advisory_xact_lock(121218002)")):
        return 0
    events = (await session.execute(text(
        "SELECT id,oid FROM drp_recalc ORDER BY id LIMIT :n"), {"n": limit})).all()
    if not events:
        return 0
    roots = {e.oid for e in events}
    # A later parent, reused payment or waybill can invalidate a previously counted split.
    siblings = await session.scalars(text("""
        WITH changed AS (
            SELECT q_source_group AS grp, q_split_receipt AS receipt
            FROM jst_orders WHERE order_id=ANY(CAST(:ids AS bigint[]))
        ), tracks AS (
            SELECT q_l_id FROM jst_shipments
            WHERE o_id=ANY(CAST(:ids AS bigint[])) AND q_l_id NOT IN ('', '-', '0')
        )
        SELECT order_id FROM jst_orders
        WHERE q_is_split='true' AND (
            q_source_group IN (SELECT grp FROM changed WHERE grp IS NOT NULL)
            OR q_split_receipt IN (SELECT receipt FROM changed WHERE receipt IS NOT NULL)
            OR payload->>'split_tracking' IN (SELECT q_l_id FROM tracks))
    """), {"ids": list(roots)})
    roots.update(siblings)
    # A freight bill may belong to a split or to a replacement shipment.
    for _ in range(2):
        extra = await session.execute(text("""
            SELECT q_original_order_id, q_service_parent_id FROM jst_orders
            WHERE order_id=ANY(CAST(:ids AS bigint[]))"""), {"ids": list(roots)})
        related = {int(v) for row in extra for v in row if v and str(v).isascii()
                   and str(v).isdigit() and int(v) < 2**63}
        if related <= roots:
            break
        roots.update(related)
    result = await read_orders(session, None, None, 1, None, owner_ids=None, sort="newest",
                               include_cancelled=False, shipped_only=True, distribution=True,
                               page_size=len(roots), refresh_roots=list(roots))
    records = [dict(root=int(o["id"]), day=o["date"], code=g["code"] or "", label=o["source_name"], **o)
               for g in result["items"] for o in g["orders"]]
    params = {"roots": list(roots), "records": json.dumps(records)}
    # The diff, history, affected days and queue acknowledgement commit together.
    changed = (await session.execute(text("""
        WITH replacement AS (
            SELECT * FROM jsonb_populate_recordset(NULL::drp_fact, CAST(:records AS jsonb))
        ), previous AS (
            SELECT * FROM drp_fact WHERE root=ANY(CAST(:roots AS bigint[]))
        )
        SELECT coalesce(p.root,n.root),p.day,n.day
        FROM previous p FULL JOIN replacement n USING(root)
        WHERE to_jsonb(p) IS DISTINCT FROM to_jsonb(n)
    """), params)).all()
    if changed:
        days = list({d for _, old, new in changed for d in (old, new) if d})
        params["roots"] = [r[0] for r in changed]
        # Serialize in PostgreSQL to keep decimal precision in correction history.
        await session.execute(text("""
            WITH replacement AS (
                SELECT * FROM jsonb_populate_recordset(NULL::drp_fact, CAST(:records AS jsonb))
            )
            INSERT INTO drp_history(root,previous,replacement)
            SELECT p.root,to_jsonb(p),to_jsonb(n) FROM drp_fact p LEFT JOIN replacement n USING(root)
            WHERE p.root=ANY(CAST(:roots AS bigint[]))
        """), params)
        await session.execute(text("DELETE FROM drp_fact WHERE root=ANY(CAST(:roots AS bigint[]))"),
                              {"roots": params["roots"]})
        await session.execute(text("""
            INSERT INTO drp_fact SELECT * FROM jsonb_populate_recordset(NULL::drp_fact, CAST(:records AS jsonb))
            WHERE root=ANY(CAST(:roots AS bigint[]))
        """), params)
        await rebuild_days(session, days)
    await session.execute(text("DELETE FROM drp_recalc WHERE id=ANY(CAST(:ids AS bigint[]))"),
                          {"ids": [e.id for e in events]})
    return len(events)


async def rebuild_days(session, days):
    await session.execute(text("DELETE FROM drp_daily WHERE day=ANY(CAST(:days AS date[]))"), {"days": days})
    await session.execute(text("""
        INSERT INTO drp_daily(day,code,label,last_root,latest_at,orders,net,refund,gross)
        SELECT day,code,(array_agg(label ORDER BY first_at DESC,root DESC))[1],
            (array_agg(root ORDER BY first_at DESC,root DESC))[1],max(first_at),count(*),
            CASE WHEN count(net)=count(*) THEN sum(net) END,sum(refund),
            CASE WHEN count(gross)=count(*) THEN sum(gross) END
        FROM drp_fact WHERE day=ANY(CAST(:days AS date[])) GROUP BY day,code
    """), {"days": days})


async def refresh():
    from app.core.database import SessionLocal
    for _ in range(20):
        async with SessionLocal() as session, session.begin():
            await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
            if not await refresh_batch(session):
                break
    from .distribution_alerts import review_distribution
    async with SessionLocal() as session, session.begin():
        if await session.scalar(text("SELECT pg_try_advisory_xact_lock(121218002)")):
            await review_distribution(session)


async def service_roots(session, where, args):
    """Classify only unpriced roots. Require every confirmed batch to be a service."""
    from .distribution import service_type
    from .jst_order_store import grouped_outbound, shipment_order_key
    from app.modules.shipment.model import JstShipment

    missing = dict((await session.execute(text(
        f"SELECT root,batches FROM drp_fact {where} AND net IS NULL"), args)).all())
    if not missing:
        return []
    counts = {}
    for pos in range(0, len(missing), 2000):
        stmt = grouped_outbound(list(missing)[pos:pos+2000], include_cancelled=False)
        stmt = stmt.with_only_columns(shipment_order_key(), JstShipment.order_type).order_by(None)
        for root, kind in await session.execute(stmt):
            if service_type(kind):
                counts[root] = counts.get(root, 0) + 1
    return [root for root, count in counts.items() if count == missing[root]]


async def contains_daily_fees(session, start, end):
    """Fall back to live grouping when old cached sales include fee-only roots."""
    from sqlalchemy import column, func, select, table
    from .jst_order_store import daily_fee_flag, grouped_outbound, shipment_order_key
    fact = table("drp_fact", column("root"), column("day"))
    roots = select(fact.c.root)
    if start:
        roots = roots.where(fact.c.day.between(start, end))
    key = shipment_order_key()
    stale = (grouped_outbound(roots, include_cancelled=False)
             .with_only_columns(key).order_by(None).group_by(key)
             .having(func.min(daily_fee_flag()) == 1).limit(1))
    return await session.scalar(stale) is not None


async def cached_page(session, start, end, page, size, detail_code):
    if session.get_bind().dialect.name != 'postgresql':
        return None
    if not await session.scalar(text("SELECT to_regclass('drp_recalc') IS NOT NULL")):
        return None
    if await session.scalar(text("SELECT EXISTS (SELECT 1 FROM drp_recalc)")):
        return None
    if await contains_daily_fees(session, start, end):
        return None
    dates = "WHERE day BETWEEN :lo AND :hi" if start else ""
    args = {"lo": start, "hi": end, "size": size, "offset": (page-1)*size}
    facts = """SELECT root,code,day,first_at,batches,net,refund,
        CASE WHEN net>0 AND cost=0 THEN NULL ELSE net-cost END AS product_gross,
        CASE WHEN net>0 AND cost=0 THEN NULL ELSE gross END AS gross FROM drp_fact"""
    if detail_code is not None:
        args["code"] = detail_code
        where = "WHERE code=:code" + (" AND day BETWEEN :lo AND :hi" if start else "")
        result = await session.execute(text(f"""
            {facts} {where}
            ORDER BY first_at DESC,root DESC LIMIT :size OFFSET :offset
        """), args)
        items = [dict(id=str(r.root), date=r.day.isoformat(), batches=r.batches,
                      product_gross=None if r.product_gross is None else str(r.product_gross), **money(r)) for r in result]
        services = set(await service_roots(session, "WHERE root=ANY(CAST(:ids AS bigint[]))",
                                            {"ids": [int(item["id"]) for item in items]})) if items else set()
        for item in items:
            item["service_only"] = int(item["id"]) in services
        count = await session.scalar(text(f"SELECT count(*) FROM drp_fact {where}"), args)
        return dict(items=items, total=count)
    result = await session.execute(text(f"""
        SELECT code,coalesce(nullif(max(p.name),''),(array_agg(label ORDER BY day DESC))[1]) AS label,
          max(day) AS latest,sum(orders) AS quantity,
          CASE WHEN count(net)=count(*) THEN sum(net) END AS net,sum(refund) AS refund,
          CASE WHEN count(gross)=count(*) THEN sum(gross) END AS gross
        FROM drp_daily LEFT JOIN jst_drp_partners p ON p.drp_co_id=code {dates} GROUP BY code
        ORDER BY max(latest_at) DESC,(array_agg(last_root ORDER BY day DESC))[1] DESC
        LIMIT :size OFFSET :offset
    """), args)
    items = [dict(code=r.code or None, name=r.label, latest=r.latest.isoformat(),
                  count=int(r.quantity), **money(r)) for r in result]
    if items:
        # One aggregate for visible distributors only, never load individual orders into Python.
        fields = ("net", "product_gross", "gross")
        columns = ", ".join(f"sum({f}) AS {f}, count(*) FILTER (WHERE {f} IS NULL AND NOT service_only) AS {f}_missing" for f in fields)
        visible = {item["code"] or "": item for item in items}
        period = " AND day BETWEEN :lo AND :hi" if start else ""
        scope = f"WHERE code=ANY(CAST(:codes AS text[])) {period}"
        params = {**args, "codes": list(visible)}
        params["services"] = await service_roots(session, scope, params)
        rows = await session.execute(text(f"""
            SELECT code, count(*) FILTER (WHERE service_only) AS service_count, {columns}
            FROM (SELECT scoped.*, root=ANY(CAST(:services AS bigint[])) AS service_only
                  FROM ({facts} {scope}) scoped) classified GROUP BY code
        """), params)
        for row in rows.mappings():
            item = visible[row["code"]]
            item["service_count"] = row["service_count"]
            for field in fields:
                missing = row[field + "_missing"]
                value = None if row[field] is None else str(row[field])
                item[field] = None if missing else value
                if missing:
                    item[field + "_missing"] = missing
                    item[field + "_known"] = value
    total, count = (await session.execute(text(
        f"SELECT count(DISTINCT code),coalesce(sum(orders),0) FROM drp_daily {dates}"), args)).one()
    return dict(items=items, total=total, count=int(count))


def money(row):
    return {key: str(value) if value is not None else None
            for key, value in (("net", row.net), ("refund", row.refund), ("gross", row.gross))}
