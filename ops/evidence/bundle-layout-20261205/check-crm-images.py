# coding: utf-8
import asyncio,json
from sqlalchemy import select,func
from app.core.database import SessionLocal
from app.modules.product.model import Sku
from app.modules.file.model import BusinessFile,FileRecord
async def main():
 async with SessionLocal() as s:
  rows=(await s.scalars(select(Sku).where(Sku.sku_code.in_(['993343MX-B-1201','993343MX-B-1202','993343MX-B-1203','993343MX-B-1205'])))).all()
  out=[]
  for x in rows:
   count=await s.scalar(select(func.count()).select_from(BusinessFile).join(FileRecord,FileRecord.id==BusinessFile.file_id).where(BusinessFile.business_type=='sku',BusinessFile.business_id==x.id,FileRecord.mime_type.like('image/%')))
   out.append({'code':x.sku_code,'source_image':bool(x.source_image_url),'uploaded_image_count':count})
  print(json.dumps(out))
asyncio.run(main())
