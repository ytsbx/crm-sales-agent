"""专用 PostgreSQL 测试库执行，所有写入限于会话临时表，结束时回滚。"""
import asyncio
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import text

from scripts._test_support import require_isolated_db

DB_NAME = require_isolated_db()

from app.core.database import SessionLocal, engine
from app.core.errors import AppError
from app.core.timebase import now_business
from app.modules.analytics import customer_sales_store as store
from app.modules.analytics.customer_product_sales import product_sales


async def verify(session):
    await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
    assert await session.scalar(text("SELECT current_database()")) == DB_NAME
    for table in ("jst_shipments", "jst_shipment_items", "jst_orders", "external_records",
                  "customer_sale_lines", "audit_logs", "skus"):
        await session.execute(text(f"CREATE TEMP TABLE {table} (LIKE public.{table} INCLUDING GENERATED "
                                   "INCLUDING INDEXES) ON COMMIT DROP"))
    async def sql(query):
        return await session.execute(text(query))

    async def report(owner=None, cid=1, *, denied=False):
        user = SimpleNamespace(id=owner or 1, data_scope="self" if owner else "all", has=lambda _: False)
        async def read():
            try:
                return await product_sales(session, customer_id=cid, user=user,
                                           date_from=date(2021, 1, 1), date_to=date(2021, 12, 31))
            except AppError as error:
                assert denied and error.http_status == 422 and "人民币" in error.message
                return None
        with patch.object(store, "projection_available", AsyncMock(return_value=False)):
            expected = await read()
        actual = await read()
        assert actual == expected, (actual, expected)
        assert (actual is None) == denied
        return actual

    now = now_business()
    await sql("""
        INSERT INTO jst_shipments (id,o_id,io_id,shop_id,status,order_type,amount_status,attribution_status,
            collected_count,raw,customer_id,sales_owner_id,created_at,updated_at)
        SELECT i,i,1000+i,'1','Confirmed','普通订单','verified','auto',1,
            json_build_object('created','2021-03-01 12:00:00','currency','CNY','items',
              json_build_array(json_build_object('sku_id','A','qty',2,'sale_price','7','sale_amount','14'))),
            1,1,now(),now() FROM generate_series(1,4) t(i)
    """)
    await sql("""
        INSERT INTO jst_orders (order_id,ordered_at,synced_at,payload)
        SELECT i,now(),now(),json_build_object('items',json_build_array(
            json_build_object('sku','A','quantity',2,'price',i+10,'name','商品'||i)))
        FROM generate_series(1,3) t(i)
    """)
    await sql("UPDATE jst_shipments SET drp_co_id_from='25' WHERE id=3")
    before = await report()
    assert await store.sync(session, now) == 4
    assert await store.sync(session, now) == 0
    assert await report() == before
    # 用原核算函数作为探针，证明已命中的单据没有在读取时逐单重算。
    with patch("app.modules.analytics.customer_product_sales._lines", side_effect=AssertionError):
        who = SimpleNamespace(id=1, data_scope="all", has=lambda _: False)
        assert await product_sales(session, customer_id=1, user=who, date_from=date(2021, 1, 1),
                                   date_to=date(2021, 12, 31)) == before
    await sql("""UPDATE jst_orders SET payload=json_build_object('items',json_build_array(
        json_build_object('sku','A','quantity',2,'price','11.1255'))) WHERE order_id=1""")
    changed = await report()
    assert Decimal(changed['ordinary']['amount']) - Decimal(before['ordinary']['amount']) == Decimal("0.25")
    assert await store.sync(session, now) == 1
    assert await report() == changed
    # 用户和客户变更立即生效，无须等待后台重建。
    await sql("UPDATE jst_shipments SET sales_owner_id=2, customer_id=2 WHERE id=2")
    assert not (await report(1, 2))['ordinary']['products']
    assert (await report(2, 2))['ordinary']['products'][0]['qty'] == '2'
    # 同一订单出现跨客户、跨员工批次；不允许再使用旧的整单价。
    await sql("UPDATE jst_shipments SET o_id=1 WHERE id=2")
    assert (await report(2, 2))['ordinary']['products'][0]['amount'] == '14'
    await report(1)
    assert await store.sync(session, now) == 2
    await sql("UPDATE jst_shipments SET customer_id=1,status='SentCancelled' WHERE id=2")
    assert (await report(1))['ordinary']['amount'] != (await report())['ordinary']['amount']
    await sql("UPDATE jst_shipments SET status='Cancelled' WHERE id=2")
    await report(1)
    await sql("DELETE FROM jst_shipments WHERE id=2")
    assert await store.sync(session, now) == 1
    # 订单单独补价格凭证，出库时间和同步时间均未变。
    await sql("""
        INSERT INTO external_records
            (id,collected_count,system_type,shop_id,object_type,dedupe_key,external_id,currency,raw_digest,payload,
             first_seen_at,last_seen_at,created_at,updated_at)
        VALUES (4,1,'jushuitan','*','supply_price_export','4','4','CNY','x',
             jsonb_build_object('items',jsonb_build_array(jsonb_build_object('sku','A','quantity',2,'price',36))),
             now(),now(),now(),now())
    """)
    await report()
    assert await store.sync(session, now) == 1
    await report()
    await sql("UPDATE jst_orders SET payload=json_build_object('currency','USD') WHERE order_id=3")
    await report(1, denied=True)
    assert await store.sync(session, now) == 1
    await report(1, denied=True)
    await sql("UPDATE jst_shipments SET status='Delete' WHERE id=3")
    await report()
    assert await store.sync(session, now) == 1
    assert await store.sync(session, now + timedelta(days=8)) == 2
    assert await store.sync(session, now + timedelta(days=8)) == 0
    # 并发调度器只允许一个刷新任务。
    async with SessionLocal() as other:
        await other.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        assert await store.sync(other, now) is None
    print("PASS: current vs stored sales, old order, transferred owner, split, cancellation, "
          "export, currency, reconciliation and worker lock")


async def main():
    try:
        async with SessionLocal() as session:
            await verify(session)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
