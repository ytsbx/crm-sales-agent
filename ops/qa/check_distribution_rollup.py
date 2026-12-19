"""Run with PYTHONPATH=backend and a migrated, empty isolated_roll PostgreSQL database."""
import asyncio
from datetime import date
from decimal import Decimal
from time import monotonic

from sqlalchemy import text
from app.core.database import SessionLocal, engine
from app.modules.order.distribution_rollup import refresh_batch, rebuild_days
from app.modules.order.jst_order_store import read_orders


async def check(n):
    if engine.url.database != "isolated_roll" or not engine.url.query.get("host", "").startswith("/tmp/crmroll."):
        raise RuntimeError("Only a disposable local PostgreSQL socket is allowed")
    async with SessionLocal() as s:
        async def sql(stmt):
            return await s.execute(text(stmt))

        async def fetch(**opts):
            return await read_orders(s, opts.pop("start", None), opts.pop("end", None), opts.pop("page", 1),
                opts.pop("keyword", None), owner_ids=opts.pop("owners", None), sort="newest",
                shipped_only=True, distribution=True, include_cancelled=False, **opts)

        async def drain():
            while await refresh_batch(s):
                pass

        assert (await sql("SELECT count(*) FROM jst_shipments")).scalar() == 0
        await sql(f"""INSERT INTO jst_orders(order_id,ordered_at,synced_at,payload)
            SELECT i,now(),now(),json_build_object('amount','100','channel','供销分销',
                'distributor_id',i%100+1,'distributor_name','测试'||(i%100+1))
            FROM generate_series(1,{n}) i""")
        await sql(f"""INSERT INTO jst_shipments(io_id,o_id,shop_id,status,amount_status,attribution_status,
            collected_count,created_at,updated_at,order_type,io_date,raw)
            SELECT i,i,'1','Confirmed','verified','auto',1,now(),now(),'供销Plus',
            '2026-12-08 02:00:00+00'::timestamptz + (i%7)*interval '1 hour',json_build_object('created','2026-12-08 10:00:00','l_id',i,
            'items',json_build_array(json_build_object('qty',2,'cost_price',20)))
            FROM generate_series(1,{n}) i""")
        before = await fetch(summary_only=True)
        second = await fetch(summary_only=True, page=2)
        detail = await fetch(detail_code="2", page_size=1, page=2)
        start = monotonic()
        await drain()
        print("initial build", round(monotonic()-start,3), flush=True)
        start = monotonic()
        full = await fetch(summary_only=True)
        print("summary", n, round(monotonic()-start,4), flush=True)
        assert before == full and full["count"] == n, (before["items"][:1],full["items"][:1])
        assert second == await fetch(summary_only=True, page=2)
        assert detail == await fetch(detail_code="2", page_size=1, page=2)
        assert not any('orders' in g for g in full["items"])
        assert (await fetch(summary_only=True,owners=[]))["count"] == 0
        assert (await fetch(summary_only=True, start=date(2027,1,1),end=date(2027,1,31)))["count"] == 0
        assert (await fetch(detail_code="2",page_size=1))["items"][0]["gross"] is None
        await sql("UPDATE jst_orders SET synced_at=now() WHERE order_id=1")
        assert (await sql("SELECT count(*) FROM drp_recalc")).scalar() == 0
        await sql("""INSERT INTO jst_freight_bills(io_id,o_id,shipped_on,tracking,shop_id,checked_at,amount)
                     VALUES(1,1,'2026-12-08','1','1','2027-01-03',6.50)""")
        await drain()
        await sql("""INSERT INTO external_records(system_type,shop_id,object_type,dedupe_key,raw_digest,
            first_seen_at,last_seen_at,collected_count,order_key,payload)
            VALUES('jushuitan','*','order_after_sale','abc','abc',now(),now(),1,'1',
            json_build_object('type','仅退款','case_id','abc','status','Confirmed','refund_amount','8'))""")
        await drain()
        record = (await sql("SELECT day,net,refund,gross FROM drp_fact WHERE root=1")).one()
        assert record == (date(2026,12,8),92,8,Decimal('45.50')),record
        await sql("UPDATE jst_freight_bills SET amount=amount WHERE io_id=1")
        await drain()
        assert (await sql("SELECT count(*) FROM drp_history WHERE root=1")).scalar() == 2
        await sql("UPDATE jst_shipments SET status='Cancelled' WHERE io_id=1")
        await drain()
        assert (await fetch(summary_only=True))["count"] == n-1
        await sql("UPDATE jst_shipments SET order_type='补发订单,供销Plus' WHERE io_id=2")
        await sql("UPDATE jst_shipments SET order_type='换货订单,供销Plus' WHERE io_id=3")
        await sql("UPDATE jst_orders SET payload=(payload::jsonb - 'amount')::json WHERE order_id=4")
        live = await fetch(summary_only=True, page_size=100)
        await drain()
        cached = await fetch(summary_only=True, page_size=100)
        assert live == cached
        groups = {g["code"]: g for g in cached["items"]}
        assert groups["3"]["service_count"] == groups["4"]["service_count"] == 1
        assert groups["5"]["net_missing"] == 1
        assert any(o["service_only"] for o in (await fetch(detail_code="3"))["items"])
        await s.rollback()
        if n >= 1000:
            # Isolate read performance from source ingestion and the initial backfill.
            assert (await sql("SELECT count(*) FROM drp_fact")).scalar() == 0
            await sql("""INSERT INTO drp_fact(root,first_at,day,code,label,batches,net,refund,cost,freight,gross)
                SELECT i, t, (t AT TIME ZONE 'Asia/Shanghai')::date, (i%200)::text, '模拟'||(i%200),
                       1,100,0,60,5,35
                FROM (SELECT i,timestamptz '2021-01-01 00:00:00+08' + i*interval '3 minutes' t
                      FROM generate_series(1,1000000) i) inputs""")
            await rebuild_days(s, list((await sql("SELECT DISTINCT day FROM drp_fact")).scalars()))
            start = monotonic()
            million = await fetch(summary_only=True)
            middle = monotonic()
            detail = await fetch(detail_code='1', page=100, page_size=10)
            print("1M ready, summary/detail", round(middle-start,4),round(monotonic()-middle,4))
            assert million['count'] == 1000000 and million['total'] == 200
            assert all(g['count']==5000 and Decimal(g['gross'])==175000 for g in million['items'])
            assert detail['total']==5000 and len(detail['items'])==10
            await s.rollback()
        print("PASS")


if __name__ == "__main__":
    import sys
    asyncio.run(check(int(sys.argv[1]) if len(sys.argv)>1 else 120))
