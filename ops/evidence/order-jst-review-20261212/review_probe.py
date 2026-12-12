"""只复现待办，不修改实现；内存库与替身，绝不调用聚水潭写接口。"""
from datetime import datetime,timedelta
from decimal import Decimal as D
from types import SimpleNamespace
import pytest
from test_order_jst_writeback import bench  # noqa: F401
from app.modules.order import jst_writeback as wb,jst_order_sync as sync
from app.modules.order.model import SalesOrder,SalesOrderItem
from app.modules.product.model import Sku
from app.core.errors import AppError

@pytest.mark.anyio
async def test_fractional_quantity_is_silently_truncated_in_current_write_payload(bench):
 db,s=bench
 item=db.get(SalesOrderItem,1);item.quantity=D('1.5');item.unit_price=D(10);item.amount=D(15)
 db.get(Sku,1).unit='米'
 order=db.get(SalesOrder,77);order.total_amount=order.goods_amount=D(15);db.flush()
 p=await wb.build_create_payload(s,order,shop_id='16367943')
 assert p['items'][0]['qty']==1
 assert D(str(p['items'][0]['qty']))*D(str(p['items'][0]['price']))!=D(str(p['items'][0]['amount']))

@pytest.mark.anyio
async def test_taxed_order_cannot_use_existing_writeback(bench):
 db,s=bench;order=db.get(SalesOrder,77)
 order.other_charge_amount=D(8);order.total_amount=D(108);db.flush()
 with pytest.raises(AppError,match='其他费用'):
  await wb.build_create_payload(s,order,shop_id='16367943')

def test_restart_without_persistent_watermark_only_looks_back_default_hour(monkeypatch):
 now=datetime(2026,12,12,12,tzinfo=sync.BUSINESS_TZ)
 monkeypatch.setattr(sync,'_last_success_at',None)
 monkeypatch.setattr(sync.settings,'jst_order_sync_lookback_minutes',60)
 begin,end=sync._sync_window(now)
 assert begin==now-timedelta(hours=1)

def test_only_order_sync_enabled_registers_job_but_does_not_start_scheduler(monkeypatch):
 from app.core import scheduler as module
 from app.modules.wecom import client
 jobs=[];started=[]
 monkeypatch.setattr(module,'scheduler',SimpleNamespace(add_job=lambda *a,**kw:jobs.append(kw['id']),start=lambda:started.append(True)))
 monkeypatch.setattr(client,'get_client',lambda:SimpleNamespace(callback_ready=lambda:False,external_ready=lambda:False))
 for field in ('scheduler_enabled','scheduler_oa_sync_enabled','jst_product_sync_enabled','jst_shipment_sync_enabled','jst_product_writeback_enabled','jst_order_writeback_enabled'):
  monkeypatch.setattr(module.settings,field,False)
 monkeypatch.setattr(module.settings,'jst_order_sync_enabled',True)
 module.start_scheduler()
 assert 'jst_order_sync' in jobs and not started
