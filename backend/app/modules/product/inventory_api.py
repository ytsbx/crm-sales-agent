"""SKU级库存列表，分页后批量取两仓数据。"""
from fastapi import APIRouter,Depends,Query
from sqlalchemy import select,or_
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.database import get_db
from app.core.deps import CurrentUser,require_permission
from app.core.response import ok,paginate,page_data
from app.modules.product.model import Sku,Product,SkuWarehouseStock
from app.modules.product.service import serialize_sku
from app.modules.product.stocks import WAREHOUSES, warehouse_payloads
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
    warehouse_map=await warehouse_payloads(s,ids)
    items=[]
    for sku in rows:
        product=products[sku.product_id]
        items.append({**serialize_sku(sku,product_name=product.name),'source_image_url':sku.source_image_url or product.source_image_url,'warehouses':warehouse_map.get(sku.id,{})})
    return ok(page_data(items,total,page,page_size))
