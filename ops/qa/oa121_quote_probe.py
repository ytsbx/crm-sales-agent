"""F03e coverage only. No identifiers, cost or floor amounts leave the database."""
import asyncio
from pathlib import Path
import sys

SQL = """
with q as (select id,current_version_id from quotes where deleted_at is null),
v as (select ver.* from quote_versions ver join q on q.id=ver.quote_id),
i as (
 select item.*, v.currency='CNY' and v.pricing_basis='actual_pass_through'
 and item.sku_id>0 and item.inquiry_id is null and trim(item.sku_code_snapshot)<>''
 and trim(item.unit_snapshot)<>'' and item.cost_present_snapshot and item.cost_complete_snapshot
 and item.cost_snapshot>=0 as ready
 from quote_items item join v on v.id=item.quote_version_id
), counts as (
 select v.id, v.quote_id,v.version_no,count(i.id) as n,count(distinct i.sku_id) as skus
 from v left join i on i.quote_version_id=v.id group by v.id,v.quote_id,v.version_no
), pairs as (
 select b.id as old_id,c.id as new_id,b.n as bn,c.n as cn,b.skus as bs,c.skus as cs
 from q join counts c on c.id=q.current_version_id and c.quote_id=q.id
 join counts b on b.quote_id=q.id and b.version_no<c.version_no
), candidates as (
 select p.*,a.ready and b.ready as ready,
 a.sku_id=b.sku_id and a.sku_code_snapshot=b.sku_code_snapshot and
 trim(a.spec_snapshot)<>'' and a.spec_snapshot=b.spec_snapshot and a.quantity>0
 and a.quantity=b.quantity and a.unit_snapshot=b.unit_snapshot as same
 from pairs p join i a on a.quote_version_id=p.old_id join i b on b.quote_version_id=p.new_id
 where bn=1 and cn=1
)
select (select count(*) from q) as quotes,
 (select count(*) from v) as versions,
 (select count(*) from i) as items,
 (select count(*) from i where quantity>0) as positive_qty,
 (select count(*) from i where trim(unit_snapshot)<>'') as with_unit,
 (select count(*) from i where trim(spec_snapshot)<>'') as with_spec,
 (select count(*) from i where master_version_no is not null) as with_master_version,
 (select count(*) from i where cost_present_snapshot and cost_complete_snapshot and cost_snapshot>=0) as cost_supported,
 (select count(*) from i where ready) as reference_rows,
 (select count(*) from counts where n>1) as multiline_versions,
 (select count(*) from pairs) as historical_pairs,
 (select count(*) from pairs where bn>1 or cn>1) as multiline_pairs,
 (select count(*) from pairs where bn>1 and bn=cn and bn=bs and cn=cs
 and not exists (select 1 from i a where a.quote_version_id=old_id and not exists
 (select 1 from i b where b.quote_version_id=new_id and b.sku_id=a.sku_id))) as multi_same_unique_skus,
 (select count(*) from candidates) as single_pairs,
 (select count(*) from candidates where ready) as reference_pairs,
 (select count(*) from candidates where ready and same) as matching_before_process
"""


async def local():
    import asyncpg
    from dotenv import dotenv_values
    from sqlalchemy.engine import make_url
    url = make_url(dotenv_values(Path(__file__).resolve().parents[2]/'backend/.env',
                                 interpolate=False)['DATABASE_URL'])
    if (url.host, url.port, url.database) != ('127.0.0.1', 5432, 'crm_dev_recovery_oa_20261204'):
        raise SystemExit('Expected local CRM development database')
    db = await asyncpg.connect(host='127.0.0.1', port=5432, database=url.database, user=url.username,
                               password=url.password, timeout=4,
                               server_settings={'default_transaction_read_only':'on',
                                                'search_path':'pg_catalog,public','statement_timeout':'10000'})
    try:
        async with db.transaction(readonly=True, isolation='repeatable_read'):
            if await db.fetchval('show transaction_read_only') != 'on':
                raise RuntimeError('Requires read-only transaction')
            print(dict(await db.fetchrow(SQL)))
            print('process_columns', await db.fetchval("""
                select count(*) from information_schema.columns where table_schema='public'
                and table_name in ('quotes','quote_versions','quote_items')
                and (column_name like '%process%' or column_name like '%craft%' or column_name like '%routing%')
            """))
    finally:
        await db.close()


if __name__ == '__main__':
    if sys.argv[1:] != ['--local']:
        raise SystemExit('Use --local for aggregate coverage on the allowlisted local development DB')
    asyncio.run(local())
