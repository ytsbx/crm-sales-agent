"""SKU级库存列表，分页后批量取两仓数据。"""
from fastapi import APIRouter,Depends,Query
from sqlalchemy import select,or_,exists
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.database import get_db
from app.core.deps import CurrentUser,require_permission
from app.core.response import ok,paginate,page_data
from app.modules.product.model import Sku,Product,SkuWarehouseStock
from app.modules.product.service import serialize_sku
from app.modules.integration.model import ExternalSyncWatermark
from app.modules.product.stocks import WAREHOUSES
router=APIRouter(tags=['Product'])

@router.get('/product-inventory')
async def inventory(keyword:str|None=None,stock_state:str|None=Query(None,pattern='^(positive|zero|missing)$'),
                    page:int=Query(1,ge=1),page_size:int=Query(10,ge=1,le=100),
                    _:CurrentUser=Depends(require_permission('product:view')),s:AsyncSession=Depends(get_db)):
    stmt=select(Sku).join(Product,Product.id==Sku.product_id).where(Sku.deleted_at.is_(None),Product.deleted_at.is_(None))
    if keyword:
        like='%'+keyword.strip()+'%';stmt=stmt.where(or_(Sku.sku_code.ilike(like),Sku.name.ilike(like),Product.name.ilike(like)))
    stock=select(SkuWarehouseStock.id).where(SkuWarehouseStock.sku_id==Sku.id,SkuWarehouseStock.warehouse_code.in_(WAREHOUSES))
    if stock_state=='positive':stmt=stmt.where(stock.where(SkuWarehouseStock.qty>0).exists())
    elif stock_state=='zero':stmt=stmt.where(stock.where(SkuWarehouseStock.qty==0).exists())
    elif stock_state=='missing':
        stmt=stmt.where(or_(*[~stock.where(SkuWarehouseStock.warehouse_code==code,SkuWarehouseStock.qty.is_not(None)).exists() for code in WAREHOUSES]))
    rows,total=await paginate(s,stmt.order_by(Sku.id),page,page_size)
    ids=[row.id for row in rows]
    products={p.id:p for p in (await s.scalars(select(Product).where(Product.id.in_({r.product_id for r in rows})))).all()} if rows else {}
    stocks=(await s.scalars(select(SkuWarehouseStock).where(SkuWarehouseStock.sku_id.in_(ids),SkuWarehouseStock.warehouse_code.in_(WAREHOUSES)))).all() if ids else []
    mapping={(x.sku_id,x.warehouse_code):x for x in stocks}
    cursors=(await s.scalars(select(ExternalSyncWatermark).where(ExternalSyncWatermark.system_type=='JST',ExternalSyncWatermark.object_type=='product_stock',ExternalSyncWatermark.shop_id.in_(WAREHOUSES)))).all()
    states={x.shop_id:x for x in cursors}
    items=[]
    for sku in rows:
        product=products[sku.product_id];warehouses={}
        for code,name in WAREHOUSES.items():
            row=mapping.get((sku.id,code));cursor=states.get(code)
            warehouses[code]={'name':name,'qty':str(row.qty) if row and row.qty is not None else None,
                 'order_lock':str(row.order_lock) if row and row.order_lock is not None else None,
                 'pick_lock':str(row.pick_lock) if row and row.pick_lock is not None else None,
                 'source_modified_at':row.source_modified_at if row else None,'synced_at':row.synced_at if row else None,
                 'sync_status':cursor.status if cursor else 'not_started'}
        items.append({**serialize_sku(sku,product_name=product.name),'source_image_url':sku.source_image_url or product.source_image_url,'warehouses':warehouses})
    return ok(page_data(items,total,page,page_size))
