import asyncio,json
from decimal import Decimal
from datetime import datetime,UTC
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine,async_sessionmaker
from app.modules.product import jst_sync as sync
from app.modules.product.model import Product,Sku
from app.modules.product.service import sku_blocked_reason
async def main():
 e=create_async_engine('postgresql+asyncpg://audit@127.0.0.1:55484/crm_iso_jst_catalog');sessions=async_sessionmaker(e,expire_on_commit=False)
 async with sessions() as s:
  record={'autoid':1987654321,'sku_id':'ISO-INACTIVE-20261205','i_id':'ISO-INACTIVE','name':'test','enabled':-1}
  await sync.apply_records(s,[record]);await s.flush()
  sku=await s.scalar(select(Sku).where(Sku.jst_id=='1987654321'))
  assert sku.status=='disabled' and sku.jst_enabled==-1 and sku_blocked_reason(sku)
  sku.weight=Decimal('1.234');parent=await s.get(Product,sku.product_id);parent.name='manual'
  record['enabled']=1;await sync.apply_records(s,[record]);await s.flush()
  assert sku.status=='active' and sku.weight==Decimal('1.234') and parent.name=='manual'
  sku.status='disabled';await s.flush();await sync.apply_records(s,[record]);await s.flush();assert sku.status=='active'
  sku.deleted_at=datetime.now(UTC);await s.flush();assert (await sync.apply_records(s,[record]))['skipped']==1
  await s.rollback()
 await e.dispose();print(json.dumps({'isolated_PostgreSQL':True,'disabled_import':True,'source_reenable':True,'A_restores_manual_disable':True,'deleted_not_restored':True,'manual_fields_preserved':True,'rollback':True}))
asyncio.run(main())
