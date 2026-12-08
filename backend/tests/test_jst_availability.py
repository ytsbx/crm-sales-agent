from datetime import datetime,UTC
from decimal import Decimal
import httpx,pytest
from fastapi import FastAPI
from sqlalchemy import select
from app.core.database import get_db
from app.core.deps import get_current_user
from app.core.errors import register_exception_handlers,AppError
from app.core.jsonio import DecimalJSONResponse
from app.modules.product import jst_sync as sync
from app.modules.product.model import Product,Sku,SkuWarehouseStock
from app.modules.product.service import sku_blocked_reason,serialize_sku
from app.modules.product.router import router
from conftest import make_user
from test_jst_product_sync import catalog,record

@pytest.mark.anyio
async def test_import_disabled_and_reenable_with_stable_identity_preserves_manual_data(catalog):
 db,s=catalog
 result=await sync.apply_records(s,[record(enabled=-1),record(2,enabled=0)])
 await s.commit();assert result['created']==2
 first=db.scalars(select(Sku).where(Sku.jst_id=='1')).one()
 assert first.status=='disabled' and first.jst_enabled==-1 and sku_blocked_reason(first)
 first.weight=Decimal('1.234');first.carton_extra_labor_cost=Decimal('9.99')
 parent=db.get(Product,first.product_id);parent.name='人工通用名';await s.commit()
 await sync.apply_records(s,[record(enabled=1,sku_id='RENAMED',name='来源新名')]);await s.commit()
 assert first.id and first.sku_code=='RENAMED' and first.status=='active' and first.jst_enabled==1
 assert first.weight==Decimal('1.234') and first.carton_extra_labor_cost==Decimal('9.99') and parent.name=='人工通用名'
 assert sku_blocked_reason(first) is None
 await sync.apply_records(s,[record(enabled=-1,sku_id='RENAMED')]);await s.commit()
 assert first.status=='disabled' and serialize_sku(first)['status']=='disabled'

@pytest.mark.anyio
async def test_A_source_enable_restores_previous_CRM_disable_but_not_deleted(catalog):
 db,s=catalog
 await sync.apply_records(s,[record()]);await s.commit()
 sku=db.scalars(select(Sku)).one();sku.status='disabled';await s.commit()
 await sync.apply_records(s,[record()]);await s.commit();assert sku.status=='active'
 sku.deleted_at=datetime.now(UTC);await s.commit()
 result=await sync.apply_records(s,[record(enabled=1)]);await s.commit()
 assert result['skipped']==1 and sku.deleted_at is not None

@pytest.mark.anyio
async def test_parent_delete_not_restored_and_new_business_blocked(catalog):
 db,s=catalog
 await sync.apply_records(s,[record(enabled=-1)]);await s.commit()
 sku=db.scalars(select(Sku)).one();parent=db.get(Product,sku.product_id)
 from app.modules.product.service import require_available_sku
 with pytest.raises(AppError):await require_available_sku(s,sku.id)
 parent.deleted_at=datetime.now(UTC);await s.commit()
 assert (await sync.apply_records(s,[record()]))['skipped']==1
 assert sku.status=='disabled' and parent.deleted_at is not None

@pytest.mark.anyio
async def test_JST_enable_disable_patch_rejected_but_manual_sku_can_toggle(catalog):
 db,s=catalog
 from app.modules.pricing.model import ProductCost
 ProductCost.__table__.create(db.get_bind(),checkfirst=True)
 SkuWarehouseStock.__table__.create(db.get_bind(),checkfirst=True)
 await sync.apply_records(s,[record(enabled=-1)]);await s.commit()
 sku=db.scalars(select(Sku)).one()
 manual=Sku(product_id=sku.product_id,sku_code='LOCAL',name='人工商品',unit='件');s.add(manual);await s.commit()
 app=FastAPI(default_response_class=DecimalJSONResponse);app.include_router(router);register_exception_handlers(app)
 app.dependency_overrides[get_db]=lambda:s
 app.dependency_overrides[get_current_user]=lambda:make_user(1,roles=('admin',),permissions=())
 async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as c:
  for action in ('enable','disable'):
   assert (await c.post(f'/skus/{sku.id}/{action}')).status_code==409
   assert (await c.post(f'/skus/{manual.id}/{action}')).status_code==200
  assert (await c.patch(f'/skus/{sku.id}',json={'status':'active'})).status_code==409
  response=await c.get(f'/products/{sku.product_id}/skus')
  assert response.status_code==200 and any(x['id']==sku.id and x['status']=='disabled' for x in response.json()['data'])
