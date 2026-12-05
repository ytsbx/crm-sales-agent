import asyncio,json
from sqlalchemy import select,func
from app.core.database import SessionLocal
from app.modules.product.model import Sku
from app.modules.integration.model import ExternalSyncWatermark
async def main():
 async with SessionLocal() as s:
  statuses=(await s.execute(select(Sku.status,Sku.jst_enabled,func.count()).where(Sku.deleted_at.is_(None)).group_by(Sku.status,Sku.jst_enabled))).all()
  cursors=(await s.scalars(select(ExternalSyncWatermark).where(ExternalSyncWatermark.object_type.in_(['product_sku_all_states','product_bundle_all_states'])))).all()
  samples=(await s.scalars(select(Sku).where(Sku.sku_code.in_(['N0183FH','N0183HS','N0183TS','N0183MF'])))).all()
  from app.modules.product.service import require_sku_for_new_business
  from app.core.errors import AppError
  gates={}
  for sku in samples:
   try:await require_sku_for_new_business(s,sku.id);gates[sku.sku_code]='allowed'
   except AppError:gates[sku.sku_code]='blocked'
  assert gates.get('N0183TS')=='blocked' and gates.get('N0183MF')=='blocked'
  assert gates.get('N0183FH')=='allowed' and gates.get('N0183HS')=='allowed'
  print(json.dumps({'new_business_gates':gates,'counts':[list(x) for x in statuses],'cursors':[{'kind':x.object_type,'status':x.status,'watermark':x.watermark,'records':x.records_collected,'error':x.last_error} for x in cursors],'samples':[{'code':x.sku_code,'status':x.status,'enabled':x.jst_enabled,'parent':x.product_id} for x in samples]},ensure_ascii=False))
asyncio.run(main())
