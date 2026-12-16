"""Count unit evidence only. Never infer historical units from SKU, quote or kit components."""
import asyncio
import sys
from pathlib import Path

SQL = """
with orders as (select order_id,payload::jsonb p,quote_version_id from public.jst_orders),
items as (select order_id,x from orders cross join lateral
 jsonb_array_elements(case when jsonb_typeof(p->'items')='array' then p->'items' else '[]' end) x),
lines as (select order_id,x from orders cross join lateral
 jsonb_array_elements(case when jsonb_typeof(p->'fulfillment_lines')='array' then p->'fulfillment_lines' else '[]' end) x),
outbound as (select o_id,x from public.jst_shipments cross join lateral
 jsonb_array_elements(case when jsonb_typeof(raw::jsonb->'items')='array' then raw::jsonb->'items' else '[]' end) x
 where status='Confirmed'),
history as (select m.sku_id,m."values"::jsonb p,s.jst_bundle_code from public.sku_master_versions m
 join public.skus s on s.id=m.sku_id)
select
 (select count(*) from orders) as orders,
 (select count(*) from orders where quote_version_id is not null) as quote_links,
 (select count(*) from items) as display_items,
 (select count(*) from items where trim(x->>'unit')<>'') as display_units,
 (select count(*) from items where trim(x->>'bundle')<>'') as kit_components,
 (select count(*) from lines) as original_rows,
 (select count(*) from lines where trim(x->>'unit')<>'' and x->>'oi_id' ~ '^[1-9][0-9]*$') as original_units_with_id,
 (select count(*) from outbound) as shipment_rows,
 (select count(*) from outbound where trim(x->>'unit')<>'') as shipment_units,
 (select count(*) from outbound where trim(x->>'unit')<>'' and x->>'oi_id' ~ '^[1-9][0-9]*$'
 and x->>'ioi_id' ~ '^[1-9][0-9]*$') as shipment_units_with_ids,
 (select count(*) from history) as master_versions,
 (select count(*) from history where trim(p->>'unit')<>'') as master_units,
 (select count(*) from history where jst_bundle_code is not null and trim(p->>'unit')<>'') as kit_master_units,
 (select count(*) from public.skus where jst_bundle_code is not null) as kits,
 (select count(*) from public.skus where jst_bundle_code is not null and trim(unit)<>'') as kit_current_units,
 (select count(*) from public.quote_items) as quote_rows,
 (select count(*) from public.quote_items where trim(unit_snapshot)<>'') as quote_units,
 (select count(*) from public.quote_items i join public.skus s on s.id=i.sku_id
 where s.jst_bundle_code is not null and trim(i.unit_snapshot)<>'') as kit_quote_units,
 (select count(*) from public.sales_order_items) as crm_rows,
 (select count(*) from public.sales_order_items a join public.quote_items b on b.id=a.quote_item_id where trim(b.unit_snapshot)<>'') as crm_linked_quote_units,
 (select count(*) from public.sales_order_items where trim(source_snapshot::jsonb->>'unit')<>'') as crm_source_units
"""


async def local():
    import asyncpg
    from dotenv import dotenv_values
    from sqlalchemy.engine import make_url
    url = make_url(dotenv_values(Path(__file__).resolve().parents[2]/'backend/.env',
                                 interpolate=False)['DATABASE_URL'])
    if (url.host, url.port, url.database) != ('127.0.0.1', 5432, 'crm_dev_recovery_oa_20261204'):
        raise SystemExit('Local CRM development database only')
    conn = await asyncpg.connect(host='127.0.0.1', port=5432, database=url.database, user=url.username,
                                 password=url.password, timeout=4, server_settings={
                                 'default_transaction_read_only':'on','statement_timeout':'10000',
                                 'search_path':'pg_catalog'})
    try:
        async with conn.transaction(readonly=True, isolation='repeatable_read'):
            if await conn.fetchval('show transaction_read_only') != 'on':
                raise RuntimeError('Read only required')
            print(dict(await conn.fetchrow(SQL)))
    finally:
        await conn.close()


if __name__ == '__main__' and sys.argv[1:] == ['--local']:
    asyncio.run(local())
