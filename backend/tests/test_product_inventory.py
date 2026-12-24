from contextlib import asynccontextmanager
from decimal import Decimal
import httpx,pytest
from fastapi import FastAPI
from sqlalchemy import select
from app.core.database import get_db
from app.core.deps import get_current_user
from app.core.errors import register_exception_handlers
from app.core.jsonio import DecimalJSONResponse
from app.modules.product.model import Sku,SkuWarehouseStock
from app.modules.integration.model import ExternalSyncWatermark
from app.modules.product import jst_sync
from app.modules.product.stocks import run_stock_sync,normalize_records
from app.modules.product.inventory_api import router
from conftest import make_user
from test_jst_product_sync import catalog,record

@pytest.fixture
def inventory_db(catalog):
 db,s=catalog;SkuWarehouseStock.__table__.create(db.get_bind(),checkfirst=True)
 return db,s

@pytest.mark.parametrize('value',[None,True,'NaN','bad','1.0001'])
def test_invalid_stock_is_not_zero(value):
 with pytest.raises(ValueError):normalize_records([{'sku_id':'A','qty':value}],{'A'},'13673110')

@pytest.mark.anyio
async def test_warehouse_sync_missing_record_failure_and_replay(inventory_db):
 db,s=inventory_db
 await jst_sync.apply_records(s,[record(),record(2)]);await s.commit()
 @asynccontextmanager
 async def sessions():
  try:yield s;await s.commit()
  except BaseException:await s.rollback();raise
 async def reader(codes,warehouse,page):
  assert not db.in_transaction()
  assert codes==['SKU-1','SKU-2'] and page==1
  return {'page':1,'has_next':False,'records':[{'sku_id':'SKU-1','qty':0 if warehouse=='13673110' else 12,'modified':'2026-12-05 12:00:00'}]}
 await run_stock_sync(sessions=sessions,reader=reader)
 rows=db.scalars(select(SkuWarehouseStock)).all()
 assert len(rows)==4
 assert sum(r.qty is None for r in rows)==2
 assert sorted(r.qty for r in rows if r.qty is not None)==[Decimal(0),Decimal(12)]
 await s.commit()
 await run_stock_sync(sessions=sessions,reader=reader)
 assert len(db.scalars(select(SkuWarehouseStock)).all())==4
 await s.commit()
 async def failed(*args):raise ValueError('unavailable')
 await run_stock_sync(sessions=sessions,reader=failed)
 assert sorted(r.qty for r in db.scalars(select(SkuWarehouseStock)) if r.qty is not None)==[Decimal(0),Decimal(12)]
 assert all(c.status=='failed' for c in db.scalars(select(ExternalSyncWatermark).where(ExternalSyncWatermark.object_type=='product_stock')))
 app=FastAPI(default_response_class=DecimalJSONResponse);app.include_router(router);register_exception_handlers(app)
 app.dependency_overrides[get_db]=lambda:s
 app.dependency_overrides[get_current_user]=lambda:make_user(1,roles=('salesperson',),permissions=())
 async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as c:
  assert (await c.get('/product-inventory')).status_code==403
  app.dependency_overrides[get_current_user]=lambda:make_user(1,roles=('salesperson',),permissions=('product:view',))
  response=await c.get('/product-inventory?page_size=1');assert response.status_code==200,response.text
  result=response.json()['data'];assert result['total']==2 and len(result['items'])==1
  row=result['items'][0]
  assert Decimal(row['warehouses']['13673110']['qty'])==0
  assert row['warehouses']['13673110']['sync_status']=='failed'
  assert 'carton_extra_labor_cost' not in row
  assert (await c.get('/product-inventory?stock_state=positive')).json()['data']['total']==1
  assert (await c.get('/product-inventory?stock_state=zero')).json()['data']['total']==1
  assert (await c.get('/product-inventory?stock_state=missing')).json()['data']['total']==1
  assert (await c.patch('/product-inventory',json={'qty':99})).status_code==405


@pytest.mark.parametrize('wrapped',[False,True])
def test_live_inventory_response_shape_and_field_allowlist(wrapped):
 from app.modules.product.jst_stock_read import parse_stock_page
 data={'page_index':1,'has_next':False,'inventorys':[{'sku_id':'0010101','qty':1031,'order_lock':1,'pick_lock':1,'modified':'2026-12-05 14:24:36','wms_co_id':13673110,'cost_price':999}]}
 result=parse_stock_page({'data':data} if wrapped else data,1)
 assert result['records'][0]['qty']==1031
 assert 'cost_price' not in result['records'][0]
 with pytest.raises(ValueError):parse_stock_page(data,2)
 with pytest.raises(ValueError):parse_stock_page({'page_index':1,'has_next':False},1)


def test_failed_batch_does_not_mark_updated_rows_as_failed():
    from datetime import datetime, UTC
    from types import SimpleNamespace
    from app.modules.product.stocks import _sync_status
    now = datetime.now(UTC)
    cursor = SimpleNamespace(status='failed', last_started_at=now)
    assert _sync_status(SimpleNamespace(synced_at=now.replace(tzinfo=None)), cursor) == 'idle'
    assert _sync_status(SimpleNamespace(synced_at=datetime(2020, 1, 1)), cursor) == 'failed'
    assert _sync_status(None, cursor) == 'failed'


@pytest.mark.anyio
async def test_inventory_queue_retries_same_page(inventory_db, monkeypatch):
    from app.modules.product import stocks
    from app.modules.product.jst_stock_read import failure_kind
    class Busy(RuntimeError):
        pass
    assert failure_kind(Busy('聚水潭调用排队超时')) == 'queue'
    db, s = inventory_db
    await jst_sync.apply_records(s, [record()])
    await s.commit()
    @asynccontextmanager
    async def sessions():
        yield s
    calls = []
    async def reader(codes, warehouse, page):
        calls.append((warehouse, page))
        if len(calls) <= 2:
            raise stocks.StockReadError('queue')
        return {'has_next': False, 'records': [{'sku_id': codes[0], 'qty': 12}]}
    from unittest.mock import AsyncMock
    monkeypatch.setattr(stocks.asyncio, 'sleep', AsyncMock())
    await run_stock_sync(sessions=sessions, reader=reader)
    assert calls == [('13673110', 1)] * 3 + [('13708115', 1)]
    assert len(db.scalars(select(SkuWarehouseStock)).all()) == 2


@pytest.mark.anyio
async def test_stock_failure_messages_are_per_warehouse(inventory_db):
    from app.modules.notification.model import Notification
    from app.modules.settings.model import SystemSetting
    from app.modules.user.model import Role, User, user_roles

    db, session = inventory_db
    for table in (Role.__table__, User.__table__, user_roles, Notification.__table__, SystemSetting.__table__):
        table.create(db.get_bind(), checkfirst=True)
    db.add(Role(id=1, code="admin", name="管理员", status="active"))
    db.add(User(id=5, username="liutao", name="测试", status="active", password_hash="x"))
    db.flush()
    db.execute(user_roles.insert().values(user_id=5, role_id=1))
    await jst_sync.apply_records(session, [record()])
    await session.commit()

    @asynccontextmanager
    async def sessions():
        yield session

    async def read(codes, warehouse, page):
        if warehouse == "13673110" and attempt < 4:
            raise ValueError("模拟仓库异常")
        return {"records": [], "has_next": False}

    for attempt, expected in enumerate([0, 0, 1, 1, 2, 2]):
        await run_stock_sync(sessions=sessions, reader=read)
        messages = db.scalars(select(Notification).where(Notification.type == "system_alert")).all()
        assert len(messages) == expected
        assert all(n.user_id == 5 and "山东" in n.title for n in messages)
    assert messages[-1].title.endswith("已恢复")
