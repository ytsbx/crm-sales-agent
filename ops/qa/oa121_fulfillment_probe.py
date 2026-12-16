"""Local CRM coverage counts only. No upstream calls, user data or financial writes."""
import asyncio
import json
from pathlib import Path
import runpy
import sys

import asyncpg
from dotenv import dotenv_values
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[2]
DB = 'crm_dev_recovery_oa_20261204'

SQL = """
with orders as (
 select order_id, payload::jsonb as p from public.jst_orders
), lines as (
 select order_id, x->>'oi_id' as oi, x->>'sku' as sku, x->>'unit' as unit
 from orders cross join lateral jsonb_array_elements(
 case when jsonb_typeof(p->'fulfillment_lines')='array' then p->'fulfillment_lines' else '[]' end) x
), shipments as (
 select o_id,io_id,raw::jsonb as r from public.jst_shipments where status='Confirmed'
), details as (
 select o_id,io_id,x->>'oi_id' as oi,x->>'ioi_id' as ioi,x->>'sku_id' as sku,x->>'unit' as unit
 from shipments cross join lateral jsonb_array_elements(
 case when jsonb_typeof(r->'items')='array' then r->'items' else '[]' end) x
), linked as (
 select id,status from public.sales_orders where jst_o_id in (select order_id::text from orders)
)
select
 (select count(*) from orders) as orders,
 (select count(*) from orders where jsonb_typeof(p->'items')='array' and p->'items' <> '[]'::jsonb) as orders_with_items,
 (select count(*) from lines) as original_lines,
 (select count(*) from lines where oi ~ '^[1-9][0-9]*$') as lines_with_oi,
 (select count(*) from shipments) as confirmed_batches,
 (select count(*) from shipments where o_id in (select order_id from orders)) as batches_with_order,
 (select count(*) from details) as raw_details,
 (select count(*) from details where oi ~ '^[1-9][0-9]*$') as details_with_oi,
 (select count(*) from details where ioi ~ '^[1-9][0-9]*$') as details_with_ioi,
 (select count(*) from details d where d.oi ~ '^[1-9][0-9]*$' and d.ioi ~ '^[1-9][0-9]*$'
 and (select count(*) from lines l where l.order_id=d.o_id and l.oi=d.oi)=1
 and exists(select 1 from lines l where l.order_id=d.o_id and l.oi=d.oi and l.sku=d.sku
 and nullif(coalesce(nullif(l.unit,''),d.unit),'') is not null
 and (nullif(l.unit,'') is null or nullif(d.unit,'') is null or l.unit=d.unit))) as candidate_details,
 (select count(*) from linked) as crm_orders_linked,
 (select count(*) from linked where status in ('delivered','completed')) as linked_delivery_states,
 (select count(*) from public.payment_records where status='confirmed' and order_id in (select id from linked)) as linked_payments,
 (select count(*) from public.sales_returns where offset_amount>0 and order_id in (select id from linked)) as linked_return_offsets
"""


def sample():
    reader = runpy.run_path(str(ROOT/'backend/app/modules/shipment/jst_outbound_read.py'))
    detail = dict(oi_id=12, ioi_id=34, sku_id='demo', qty=1, unit='件')
    page = dict(data=dict(datas=[dict(items=[detail])], page_index=1, has_next=False))
    item = reader['parse_page'](page, 1)['records'][0]['items'][0]
    assert item.get('ioi_id') == 34
    return {key: item.get(key) == val for key, val in detail.items()}


async def check_synthetic(conn):
    # Inline literal rows only. No application table is accessed by this query.
    fixtures = {
        'jst_orders': """select 1 as order_id,
          '{"items":[{}],"fulfillment_lines":[{"oi_id":9,"unit":"件","sku":"A"}]}'::jsonb as payload""",
        'jst_shipments': """select 1 as o_id, i as io_id, 'Confirmed' as status,
          jsonb_build_object('items',jsonb_build_array(jsonb_build_object(
          'oi_id',9,'ioi_id',i,'sku_id','A','unit',case when i=3 then '箱' else '件' end))) as raw
          from generate_series(-1,3) i""",
        'sales_orders': "select 2 as id, '1' as jst_o_id, 'delivered' as status",
        'payment_records': "select 2 as order_id, 'confirmed' as status",
        'sales_returns': "select 2 as order_id, 0 as offset_amount",
    }
    query = SQL
    for name, seed in fixtures.items():
        query = query.replace("public." + name, "(" + seed + ") as fixture")
    assert "public." not in query
    row = await conn.fetchrow(query)
    assert row["candidate_details"] == 2 and row["linked_payments"] == 1
    assert row["linked_delivery_states"] == 1 and row["linked_return_offsets"] == 0
    print("synthetic checks passed")


async def local():
    url = make_url(dotenv_values(ROOT/'backend/.env', interpolate=False)['DATABASE_URL'])
    if (url.host, url.port, url.database) != ('127.0.0.1', 5432, DB):
        raise SystemExit('Expected local development database only')
    conn = await asyncpg.connect(host='127.0.0.1', port=5432, user=url.username, password=url.password,
                                 database=DB, timeout=4, server_settings={'default_transaction_read_only':'on',
                                 'statement_timeout':'10000', 'search_path':'pg_catalog'})
    try:
        async with conn.transaction(isolation='repeatable_read', readonly=True):
            assert await conn.fetchval('show transaction_read_only') == 'on'
            await check_synthetic(conn)
            print(dict(await conn.fetchrow(SQL)))
    finally:
        await conn.close()


if __name__ == '__main__':
    print(json.dumps(sample()))
    if sys.argv[1:] == ['--local']:
        asyncio.run(local())
