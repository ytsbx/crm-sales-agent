"""出货汇总层回归（2026-12-09 主人拍板 A）：每日出货榜 / 点人看单窗口 / 订单货款只算一次。

口径：
- 榜按归属业务员加总当天出库单明细货值；作废（Delete/Cancelled）排除；
- 待核/异常金额不进合计，张数照计并单列；
- 未归属单进未归属桶，排最后，不猜录单人；
- 订单核账货款取 CRM 订单总额单源，一单不论几批只算一次；未接号标待核。
"""

from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.audit import AuditLog
from app.modules.customer.model import Customer
from app.modules.integration.model import ExternalSyncWatermark, IntegrationLog
from app.modules.shipment import service as svc
from app.modules.shipment.model import (
    AMOUNT_PENDING, AMOUNT_VERIFIED,
    JstBuyerLink, JstDrpLink, JstSalesLink, JstShipment, JstShipmentItem,
)
from app.modules.user.model import User
from conftest import SyncSessionAsAsync, make_engine

LOCAL = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 12, 9, 6, 0, tzinfo=LOCAL)
DAY8 = datetime(2026, 12, 8, 0, 0, tzinfo=LOCAL)
DAY9 = DAY8 + timedelta(days=1)


@pytest.fixture
def board():
    engine = make_engine()
    for model in (JstShipment, JstShipmentItem, JstBuyerLink, JstDrpLink, JstSalesLink,
                  ExternalSyncWatermark, IntegrationLog, AuditLog):
        model.__table__.create(engine, checkfirst=True)
    from app.modules.order.model import SalesOrder
    SalesOrder.__table__.create(engine, checkfirst=True)
    with Session(engine, expire_on_commit=False) as db:
        yield db, SyncSessionAsAsync(db)
    engine.dispose()


def row(io_id=1, **values):
    base = {
        'io_id': io_id, 'shop_id': '1001', 'shop_name': '线下批发', 'status': 'Confirmed',
        'order_type': '普通订单', 'io_date': '2026-12-08 10:00:00',
        'pay_amount': '100', 'freight': '0', 'free_amount': '0',
        'buyer_id': '1346530',
        'items': [{'ioi_id': io_id * 10 + 1, 'sku_id': 'SKU-1', 'name': '桶',
                   'qty': '2', 'sale_price': '50', 'sale_amount': '100'}],
    }
    base.update(values)
    return base


async def _seed(db, session, io_id, *, owner=None, **values):
    """落一张单并直接指定归属（汇总层只关心聚合，不重测归属链路）。"""
    await svc.upsert_shipment(session, row(io_id, **values), now=NOW)
    shipment = db.scalar(select(JstShipment).where(JstShipment.io_id == io_id))
    shipment.sales_owner_id = owner
    db.commit()
    return shipment


@pytest.mark.anyio
async def test_board_excludes_void_and_unverified(board):
    db, session = board
    db.add(User(id=9, username='sally', name='刘帅帅', password_hash='x'))
    db.commit()
    await _seed(db, session, 1, owner=9)                                   # 已核 100
    await _seed(db, session, 2, owner=9, status='Delete')                  # 作废 → 排除
    await _seed(db, session, 3, owner=9, pay_amount=None, buyer_paid_amount=None)  # 待核
    await _seed(db, session, 4, owner=None, pay_amount='50',
                items=[{'ioi_id': 41, 'sku_id': 'SKU-2', 'name': '盖',
                        'qty': '1', 'sale_price': '50', 'sale_amount': '50'}])
    result = await svc.daily_board(session, start=DAY8, end=DAY9)
    assert result['shipment_count'] == 3                      # 作废不算张数
    by_owner = {i['sales_owner_id']: i for i in result['items']}
    assert Decimal(by_owner[9]['goods_amount']) == Decimal('100')               # 待核金额不进合计
    assert by_owner[9]['shipment_count'] == 2
    assert by_owner[9]['pending_count'] == 1
    assert Decimal(by_owner[None]['goods_amount']) == Decimal('50')
    assert result['items'][-1]['sales_owner_id'] is None      # 未归属桶排最后
    assert Decimal(result['total_goods_amount']) == Decimal('150')


@pytest.mark.anyio
async def test_board_split_batches_add_across_days(board):
    db, session = board
    db.add(User(id=9, username='sally', name='刘帅帅', password_hash='x'))
    db.commit()
    await _seed(db, session, 1, owner=9, io_date='2026-12-08 10:00:00',
                items=[{'ioi_id': 11, 'sku_id': 'S', 'name': 'a', 'qty': '1',
                        'sale_price': '3000', 'sale_amount': '3000'}],
                pay_amount='3000')
    await _seed(db, session, 2, owner=9, io_date='2026-12-09 10:00:00',
                items=[{'ioi_id': 21, 'sku_id': 'S', 'name': 'a', 'qty': '1',
                        'sale_price': '4000', 'sale_amount': '4000'}],
                pay_amount='4000')
    d8 = await svc.daily_board(session, start=DAY8, end=DAY9)
    d9 = await svc.daily_board(session, start=DAY9, end=DAY9 + timedelta(days=1))
    assert Decimal(d8['total_goods_amount']) == Decimal('3000')
    assert Decimal(d9['total_goods_amount']) == Decimal('4000')                 # 分批天然可加、不重算


@pytest.mark.anyio
async def test_board_window_end_exclusive(board):
    db, session = board
    await _seed(db, session, 1, io_date='2026-12-09 00:00:00')
    d8 = await svc.daily_board(session, start=DAY8, end=DAY9)
    assert d8['shipment_count'] == 0                          # 次日零点归次日


@pytest.mark.anyio
async def test_reconcile_payment_counted_once(board):
    db, session = board
    from app.modules.order.model import SalesOrder
    db.add(Customer(id=55, name='百年羚'))
    db.add(User(id=9, username='sally', name='刘帅帅', password_hash='x'))
    db.add(SalesOrder(id=77, order_no='SO202612090001', customer_id=55, owner_id=9,
                      sales_owner_id=9, jst_o_id='7155032',
                      total_amount=Decimal('10000'),
                      currency='CNY', status='pending'))
    db.commit()
    for io_id, day, amount in ((1, '2026-12-08 10:00:00', '3000'),
                               (2, '2026-12-09 10:00:00', '4000'),
                               (3, '2026-12-10 10:00:00', '3000')):
        await _seed(db, session, io_id, owner=9, o_id=7155032, io_date=day,
                    pay_amount=amount,
                    items=[{'ioi_id': io_id * 10 + 1, 'sku_id': 'S', 'name': 'a',
                            'qty': '1', 'sale_price': amount, 'sale_amount': amount}])
    result = await svc.order_reconcile(session, start=DAY8, end=DAY9 + timedelta(days=3))
    assert len(result['items']) == 1                          # 三批归一单
    only = result['items'][0]
    assert only['batch_count'] == 3
    assert Decimal(only['goods_amount']) == Decimal('10000')                    # 出货额按批加总
    assert Decimal(only['order_amount']) == Decimal('10000')                    # 货款只算一次
    assert only['crm_order_no'] == 'SO202612090001'


@pytest.mark.anyio
async def test_reconcile_unlinked_marks_pending(board):
    db, session = board
    await _seed(db, session, 1, o_id=999001)
    await _seed(db, session, 2, o_id=999001, io_date='2026-12-09 10:00:00')
    result = await svc.order_reconcile(session, start=DAY8, end=DAY9 + timedelta(days=2))
    assert len(result['items']) == 1
    only = result['items'][0]
    assert only['order_amount'] is None                       # 不猜货款
    assert only['amount_note'] and '待核' in only['amount_note']
    assert only['batch_count'] == 2 and Decimal(only['goods_amount']) == Decimal('200')


@pytest.mark.anyio
async def test_board_no_price_bucket_separate(board):
    """供销整单无价=未结算灰桶：单列张数、不进合计、不混进待核。"""
    db, session = board
    db.add(User(id=9, username='sally', name='刘帅帅', password_hash='x'))
    db.commit()
    await _seed(db, session, 1, owner=9)                                   # 已核 100
    await _seed(db, session, 2, owner=9, order_type='普通订单,供销Plus',
                pay_amount=None, buyer_paid_amount=None,
                items=[{'ioi_id': 21, 'sku_id': 'S', 'name': '桶', 'qty': '1',
                        'sale_price': None, 'sale_amount': None}])        # 未结算
    result = await svc.daily_board(session, start=DAY8, end=DAY9)
    by_owner = {i['sales_owner_id']: i for i in result['items']}
    assert by_owner[9]['no_price_count'] == 1
    assert by_owner[9]['pending_count'] == 0
    assert by_owner[9]['shipment_count'] == 2
    assert Decimal(by_owner[9]['goods_amount']) == Decimal('100')
    assert Decimal(result['total_goods_amount']) == Decimal('100')