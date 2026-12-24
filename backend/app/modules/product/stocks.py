"""库存独立同步；失败保留旧值，完整查完批次后才标记无记录。"""
import asyncio,json,os,logging
from datetime import datetime,UTC
from decimal import Decimal,InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo
from sqlalchemy import or_, select
from app.modules.product.sync_alerts import report_sync
from app.core.config import settings
from app.core.database import SessionLocal
from app.modules.erp.collection import get_or_create_cursor,_claim_cursor,_lock_owned_cursor
from app.modules.product.model import Sku,SkuWarehouseStock,Product
from app.modules.integration.model import ExternalSyncWatermark

WAREHOUSES={'13673110':'山东汇馨仓库','13708115':'金华天初仓库'}


def filter_warehouse_stock(stmt, state):
    """按任一指定仓匹配，缺行和空值都不当作零库存。"""
    if not state:
        return stmt
    stock = select(SkuWarehouseStock.id).where(
        SkuWarehouseStock.sku_id == Sku.id,
        SkuWarehouseStock.warehouse_code.in_(WAREHOUSES),
    ).correlate(Sku)
    if state == "missing":
        return stmt.where(or_(*(
            ~stock.where(SkuWarehouseStock.warehouse_code == code, SkuWarehouseStock.qty.is_not(None)).exists()
            for code in WAREHOUSES
        )))
    qty = SkuWarehouseStock.qty
    condition = {"positive": qty > 0, "zero": qty == 0, "negative": qty < 0}[state]
    return stmt.where(stock.where(condition).exists())


def _sync_status(row, cursor):
    if not cursor:
        return 'not_started'
    if cursor.status == 'failed' and row and row.synced_at and cursor.last_started_at:
        def utc(t):
            return t if t.tzinfo else t.replace(tzinfo=UTC)
        if utc(row.synced_at) >= utc(cursor.last_started_at):
            return 'idle'
    return cursor.status


async def warehouse_payloads(session, sku_ids: list[int]) -> dict[int, dict[str, dict]]:
    """批量返回 SKU 的两仓库存与同步状态，库存页和产品详情共用。"""
    ids = list(dict.fromkeys(sku_ids))
    if not ids:
        return {}
    stocks = (await session.scalars(select(SkuWarehouseStock).where(
        SkuWarehouseStock.sku_id.in_(ids),
        SkuWarehouseStock.warehouse_code.in_(WAREHOUSES),
    ))).all()
    mapping = {(row.sku_id, row.warehouse_code): row for row in stocks}
    cursors = (await session.scalars(select(ExternalSyncWatermark).where(
        ExternalSyncWatermark.system_type == 'JST',
        ExternalSyncWatermark.object_type == 'product_stock',
        ExternalSyncWatermark.shop_id.in_(WAREHOUSES),
    ))).all()
    states = {cursor.shop_id: cursor for cursor in cursors}
    result = {}
    for sku_id in ids:
        warehouses = {}
        for code, name in WAREHOUSES.items():
            row = mapping.get((sku_id, code))
            cursor = states.get(code)
            warehouses[code] = {
                'name': name,
                'qty': str(row.qty) if row and row.qty is not None else None,
                # 仓库待发单列，不从实物库存中重复扣减，也不计入虚拟或在途库存。
                'remaining_qty': str(row.qty - row.order_lock)
                if row and row.qty is not None and row.order_lock is not None else None,
                'order_lock': str(row.order_lock) if row and row.order_lock is not None else None,
                'pick_lock': str(row.pick_lock) if row and row.pick_lock is not None else None,
                'source_modified_at': row.source_modified_at if row else None,
                'synced_at': row.synced_at if row else None,
                'sync_status': _sync_status(row, cursor),
                'warehouse_failed': bool(cursor and cursor.status == 'failed'),
            }
        result[sku_id] = warehouses
    return result


def number(value,*,required=False):
    if value is None and not required:return None
    try:
        if isinstance(value,bool):raise ValueError()
        n=Decimal(str(value))
        if not n.is_finite() or n.as_tuple().exponent < -3 or abs(n)>=Decimal('1000000000000000'):raise ValueError()
        return n
    except (ValueError,InvalidOperation):raise ValueError('库存数量无效，本批次未更新') from None


def normalize_records(records,codes,warehouse):
    result={}
    for x in records:
        code=x.get('sku_id')
        if code not in codes or code in result:raise ValueError('库存返回编码超出请求或重复，本批次未更新')
        if x.get('wms_co_id') is not None and str(x['wms_co_id'])!=warehouse:raise ValueError('库存仓库不匹配，本批次未更新')
        modified=x.get('modified');dt=None
        if modified:
            try:
                dt=datetime.fromisoformat(modified)
                if dt.tzinfo is None:dt=dt.replace(tzinfo=ZoneInfo('Asia/Shanghai'))
            except (TypeError,ValueError):raise ValueError('库存更新时间无效，本批次未更新') from None
        result[code]={'qty':number(x.get('qty'),required=True),'order_lock':number(x.get('order_lock')),
                      'pick_lock':number(x.get('pick_lock')),'source_modified_at':dt}
    return result


class StockReadError(ValueError):
    pass


async def read_stock_page(codes,warehouse,page):
    process=await asyncio.create_subprocess_exec(settings.jst_product_reader_python,
        str(Path(__file__).with_name('jst_stock_read.py')),settings.jst_product_bridge_root,
        stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL,
        env={k:v for k,v in os.environ.items() if k in ('PATH','LANG','LC_ALL','TZ')})
    try:
        output,_=await asyncio.wait_for(process.communicate(json.dumps({'codes':codes,'warehouse':warehouse,'page':page}).encode()),45)
    except BaseException:
        process.kill();await process.wait();raise
    if len(output)>2000000:
        raise StockReadError('oversize')
    if process.returncode:
        import re
        try:
            reason = json.loads(output).get('error')
        except (ValueError, AttributeError):
            reason = None
        if not isinstance(reason, str) or not re.fullmatch(
            r'queue|budget|cooldown|throttle|busy|network|timeout|api_[0-9]{1,8}|invalid_response|reader', reason
        ):
            reason = 'process'
        raise StockReadError(reason)
    d=json.loads(output)
    if d.get('page')!=page or type(d.get('has_next')) is not bool or not isinstance(d.get('records'),list):raise ValueError('库存分页返回不完整')
    if d['has_next'] and not d['records']:raise ValueError('库存分页返回空页')
    return d


async def run_stock_sync(*,sessions=SessionLocal,reader=read_stock_page):
    for warehouse in WAREHOUSES:
        token=None
        offset=page=0
        try:
            async with sessions() as s:
                cursor=await get_or_create_cursor(s,system_type='JST',shop_id=warehouse,object_type='product_stock')
                # 旧版库存的 idle 游标可能保留历史累计重试次数。
                if cursor.status == 'idle':
                    cursor.retry_count = 0
                token=await _claim_cursor(s,cursor,now=datetime.now(UTC),lease_seconds=120)
                cursor_id=cursor.id
                ids=(await s.execute(select(Sku.id,Sku.sku_code).join(Product,Product.id==Sku.product_id).where(
                    Sku.deleted_at.is_(None),Product.deleted_at.is_(None),
                    (Sku.jst_id.is_not(None)) | (Sku.jst_bundle_code.is_not(None))).order_by(Sku.id))).all()
                await s.commit()
            for offset in range(0,len(ids),100):
                batch=ids[offset:offset+100];codes=[code for _,code in batch];records=[]
                for page in range(1,101):
                    for attempt in range(3):
                        async with sessions() as s:
                            await _lock_owned_cursor(s,cursor_id,token,lease_seconds=120)
                            await s.commit()
                        try:
                            d=await reader(codes,warehouse,page)
                            break
                        except (StockReadError, TimeoutError) as exc:
                            reason = 'timeout' if isinstance(exc, TimeoutError) else str(exc)
                            if attempt == 2 or reason not in ('timeout','queue','budget','network','api_502','api_503','api_504'):
                                raise
                            delay = (12, 30)[attempt] if reason == 'budget' else (3, 10)[attempt]
                            logging.getLogger(__name__).warning(
                                '库存读取重试 warehouse=%s offset=%d page=%d reason=%s delay=%d',
                                warehouse, offset, page, reason, delay)
                            await asyncio.sleep(delay)
                    records.extend(d['records'])
                    if not d['has_next']:break
                else:raise ValueError('库存页数超出安全上限，本批次未更新')
                normalized=normalize_records(records,set(codes),warehouse)
                async with sessions() as s:
                    cursor=await _lock_owned_cursor(s,cursor_id,token,lease_seconds=120)
                    rows=(await s.scalars(select(SkuWarehouseStock).where(SkuWarehouseStock.warehouse_code==warehouse,
                              SkuWarehouseStock.sku_id.in_([sid for sid,_ in batch])))).all()
                    existing={row.sku_id:row for row in rows};now=datetime.now(UTC)
                    current={sku.id:sku for sku in (await s.scalars(select(Sku).where(Sku.id.in_([sid for sid,_ in batch])))).all()}
                    for sid,code in batch:
                        sku=current.get(sid)
                        if sku is None or sku.deleted_at is not None or sku.sku_code!=code:continue
                        row=existing.get(sid)
                        if row is None:
                            row=SkuWarehouseStock(sku_id=sid,warehouse_code=warehouse);s.add(row)
                        values=normalized.get(code,{'qty':None,'order_lock':None,'pick_lock':None,'source_modified_at':None})
                        for key,value in values.items():setattr(row,key,value)
                        row.synced_at=now
                    cursor.records_collected+=len(records);await s.commit()
            async with sessions() as s:
                cursor=await _lock_owned_cursor(s,cursor_id,token,lease_seconds=120)
                cursor.status='idle';cursor.lease_expires_at=None;cursor.last_error=None;cursor.last_finished_at=datetime.now(UTC)
                if ids:
                    await report_sync(s, cursor, WAREHOUSES[warehouse] + '库存')
                await s.commit()
        except Exception as error:
            reason = str(error) if isinstance(error, StockReadError) else type(error).__name__
            logging.getLogger(__name__).warning('分仓库存同步未完成 warehouse=%s offset=%d page=%d reason=%s',
                                                warehouse, offset, page, reason)
            if token:
                async with sessions() as s:
                    try:
                        cursor=await _lock_owned_cursor(s,cursor_id,token,lease_seconds=120)
                        cursor.status='failed';cursor.last_error='库存同步失败，上次库存保留';cursor.lease_expires_at=None
                        await report_sync(s, cursor, WAREHOUSES[warehouse] + '库存')
                        await s.commit()
                    except Exception:await s.rollback()
