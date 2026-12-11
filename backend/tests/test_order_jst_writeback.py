"""订单写回聚水潭回归（二期第 2 步，2026-12-09 主人拍板四条口径）。

writer/querier 全部注入替身：测试绝不真打聚水潭写接口。
"""

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.modules.customer.model import Contact, Customer
from app.modules.order import jst_writeback as wb
from app.modules.order.model import JstOrderWritebackJob, SalesOrder, SalesOrderItem
from app.modules.payment.model import PaymentRecord
from app.modules.product.model import Product, Sku
from app.modules.shipment.model import JstSalesLink, JstShipment
from app.modules.user.model import User
from conftest import SyncSessionAsAsync, make_engine

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)


@pytest.fixture
def bench():
    engine = make_engine()
    for model in (Product, Sku, Customer, Contact, User, SalesOrder, SalesOrderItem,
                  PaymentRecord, JstOrderWritebackJob, JstSalesLink, JstShipment):
        model.__table__.create(engine, checkfirst=True)
    with Session(engine, expire_on_commit=False) as db:
        db.add(Product(id=1, name='周转箱', jst_style_code='ZX-6040'))
        db.add(Sku(id=1, product_id=1, sku_code='ZX-6040-B', name='周转箱蓝',
                   jst_id='ZX-6040-B', specification='600×400'))
        db.add(Customer(id=55, name='百年羚', address='义乌市恩城镇1号', phone='13800000000'))
        db.add(Contact(id=1, customer_id=55, name='王老板', mobile='13900000000', is_primary=True))
        db.add(User(id=9, username='sally', name='刘帅帅', password_hash='x'))
        db.add(SalesOrder(id=77, order_no='SO202612090001', customer_id=55, owner_id=9,
                          sales_owner_id=9, total_amount=Decimal('100'),
                          goods_amount=Decimal('100'), logistics_amount=Decimal('0'),
                          currency='CNY', status='pending'))
        db.add(SalesOrderItem(id=1, order_id=77, sku_id=1, sku_snapshot='周转箱蓝',
                              quantity=Decimal('2'), unit_price=Decimal('50'),
                              amount=Decimal('100')))
        db.commit()
        yield db, SyncSessionAsAsync(db)
    engine.dispose()


def ok_writer(o_id='7155032'):
    async def writer(payload):
        return {'code': '0', 'msg': 'ok', 'data': [{'so_id': payload[0]['so_id'], 'o_id': o_id}]}
    return writer


@pytest.mark.anyio
async def test_enqueue_gates(bench):
    db, session = bench
    order = db.get(SalesOrder, 77)
    # 已发货不能写
    order.status = 'shipped'
    with pytest.raises(AppError):
        await wb.enqueue_create(session, order, shop_id='16367943', shop_name='线下批发', operator_id=9)
    order.status = 'pending'
    # 优惠非零不能写
    order.discount_amount = Decimal('5')
    with pytest.raises(AppError):
        await wb.enqueue_create(session, order, shop_id='16367943', shop_name='线下批发', operator_id=9)
    order.discount_amount = Decimal('0')
    # 缺地址不能写
    db.get(Customer, 55).address = None
    with pytest.raises(AppError):
        await wb.enqueue_create(session, order, shop_id='16367943', shop_name='线下批发', operator_id=9)
    db.get(Customer, 55).address = '义乌市恩城镇1号'
    # 组合装不能写
    db.get(Sku, 1).jst_bundle_code = 'BUNDLE-1'
    with pytest.raises(AppError):
        await wb.enqueue_create(session, order, shop_id='16367943', shop_name='线下批发', operator_id=9)
    db.get(Sku, 1).jst_bundle_code = None
    job = await wb.enqueue_create(session, order, shop_id='16367943', shop_name='线下批发', operator_id=9)
    assert job.status == 'pending' and job.kind == 'create'


@pytest.mark.anyio
async def test_payload_unpaid_and_creator_name(bench):
    db, session = bench
    db.add(JstSalesLink(jst_name='阿福（木棉）', user_id=9, source='manual'))
    db.commit()
    order = db.get(SalesOrder, 77)
    payload = await wb.build_create_payload(session, order, shop_id='16367943')
    assert payload['shop_status'] == 'WAIT_BUYER_PAY' and 'pay' not in payload
    assert payload['so_id'] == 'SO202612090001'
    assert payload['shop_buyer_id'] == '55'
    assert payload['receiver_mobile'] == '13900000000'
    assert payload['creator_name'] == '阿福（木棉）'
    assert payload['items'][0]['sku_id'] == 'ZX-6040-B'
    assert payload['items'][0]['outer_oi_id'] == '77-1'
    assert payload['pay_amount'] == 100.0 and payload['freight'] == 0.0


@pytest.mark.anyio
async def test_payload_paid_maps_to_send_goods(bench):
    db, session = bench
    db.add(PaymentRecord(order_id=77, received_date=date(2026, 12, 9),
                         received_amount=Decimal('100'), status='confirmed',
                         created_at=NOW))
    db.commit()
    payload = await wb.build_create_payload(session, db.get(SalesOrder, 77), shop_id='16367943')
    assert payload['shop_status'] == 'WAIT_SELLER_SEND_GOODS'
    assert payload['pay']['amount'] == 100.0


@pytest.mark.anyio
async def test_process_success_fills_order_link(bench):
    db, session = bench
    order = db.get(SalesOrder, 77)
    await wb.enqueue_create(session, order, shop_id='16367943', shop_name='线下批发', operator_id=9)
    await session.commit()
    summary = await wb.process_pending(session, writer=ok_writer(), now=NOW)
    assert summary['success'] == 1
    job = db.scalar(select(JstOrderWritebackJob))
    assert job.status == 'success' and job.jst_o_id == '7155032'
    assert db.get(SalesOrder, 77).jst_o_id == '7155032'
    # 已成功写回的单不再入箱
    with pytest.raises(AppError):
        await wb.enqueue_create(session, db.get(SalesOrder, 77), shop_id='16367943',
                                shop_name='线下批发', operator_id=9)


@pytest.mark.anyio
async def test_failed_attempts_then_retry(bench):
    db, session = bench
    order = db.get(SalesOrder, 77)
    await wb.enqueue_create(session, order, shop_id='16367943', shop_name='线下批发', operator_id=9)
    await session.commit()

    async def bad_writer(payload):
        return {'code': '130', 'msg': '店铺不存在'}
    for _ in range(wb.MAX_ATTEMPTS):
        await wb.process_pending(session, writer=bad_writer, now=NOW)
    job = db.scalar(select(JstOrderWritebackJob))
    assert job.status == 'failed' and job.attempts == wb.MAX_ATTEMPTS
    await wb.retry_job(session, job.id)
    await session.commit()
    assert db.scalar(select(JstOrderWritebackJob)).status == 'pending'
    summary = await wb.process_pending(session, writer=ok_writer(), now=NOW)
    assert summary['success'] == 1


@pytest.mark.anyio
async def test_cancel_pre_ship_enqueues_cancel(bench, monkeypatch):
    db, session = bench
    monkeypatch.setattr(wb.settings, 'jst_order_writeback_enabled', True)
    order = db.get(SalesOrder, 77)
    await wb.enqueue_create(session, order, shop_id='16367943', shop_name='线下批发', operator_id=9)
    await session.commit()
    await wb.process_pending(session, writer=ok_writer(), now=NOW)

    async def querier(so_id, shop_id):
        return '7155032'
    # 替身 helper：对面状态待审核（未发货）
    async def fake_helper(mode, **args):
        return {'code': '0', 'orders': [{'status': 'WaitConfirm'}]}
    monkeypatch.setattr(wb, '_helper', fake_helper)
    result = await wb.enqueue_cancel_if_pre_ship(session, order, operator_id=9)
    assert result['synced'] is True and result['warning'] is None
    cancel = db.scalar(select(JstOrderWritebackJob).where(JstOrderWritebackJob.kind == 'cancel'))
    assert cancel is not None
    assert cancel.payload['items'][0]['refund_status'] == 'success'


@pytest.mark.anyio
async def test_cancel_shipped_refuses_sync(bench, monkeypatch):
    db, session = bench
    monkeypatch.setattr(wb.settings, 'jst_order_writeback_enabled', True)
    order = db.get(SalesOrder, 77)
    await wb.enqueue_create(session, order, shop_id='16367943', shop_name='线下批发', operator_id=9)
    await session.commit()
    await wb.process_pending(session, writer=ok_writer(), now=NOW)
    db.add(JstShipment(io_id=13826021, shop_id='16367943', o_id=7155032, status='Confirmed'))
    db.commit()

    async def fake_helper(mode, **args):
        return {'code': '0', 'orders': [{'status': 'Sent'}]}
    monkeypatch.setattr(wb, '_helper', fake_helper)
    result = await wb.enqueue_cancel_if_pre_ship(session, order, operator_id=9)
    assert result['synced'] is False and '退货' in result['warning']


# === 2026-12-11 主人口径：草稿确认即推聚水潭，CRM 单号直接用对面 o_id ===

def capture_writer(result, seen=None):
    async def writer(payload):
        if seen is not None:
            seen.append(payload[0])
        return result
    return writer


@pytest.mark.anyio
async def test_push_create_sync_renames_order_no(bench):
    db, session = bench
    seen = []
    order = db.get(SalesOrder, 77)
    o_id = await wb.push_create_sync(
        session, order, shop_id='16367943', so_id='DY12', operator_id=9,
        writer=capture_writer({'code': '0', 'msg': 'ok',
                               'data': [{'so_id': 'DY12', 'o_id': '7166001'}]}, seen),
    )
    assert o_id == '7166001'
    # 核心口径：CRM 单号 = 聚水潭单号
    assert order.order_no == '7166001' and order.jst_o_id == '7166001'
    # 报文里的自定义单号是草稿级稳定标识，重试同号不重复建单
    assert seen[0]['so_id'] == 'DY12'
    job = db.scalar(select(JstOrderWritebackJob))
    assert job.status == 'success' and job.jst_o_id == '7166001'


@pytest.mark.anyio
async def test_push_create_sync_query_fallback(bench):
    db, session = bench
    order = db.get(SalesOrder, 77)

    async def querier(so_id, shop_id):
        return {'code': '0', 'data': [{'so_id': 'DY12', 'o_id': '7166002'}]}

    o_id = await wb.push_create_sync(
        session, order, shop_id='16367943', so_id='DY12', operator_id=9,
        writer=capture_writer({'code': '0', 'msg': 'ok', 'data': []}),
        querier=querier,
    )
    assert o_id == '7166002' and order.order_no == '7166002'


@pytest.mark.anyio
async def test_push_create_sync_fails_without_renaming(bench):
    db, session = bench
    order = db.get(SalesOrder, 77)
    with pytest.raises(AppError) as err:
        await wb.push_create_sync(
            session, order, shop_id='16367943', so_id='DY12', operator_id=9,
            writer=capture_writer({'code': '130', 'msg': '店铺不存在'}),
        )
    assert '聚水潭没有建成单' in err.value.message
    # 失败时单号不动、不记成功箱——上层事务回滚后订单不落库
    assert order.order_no == 'SO202612090001' and order.jst_o_id is None
    assert db.scalar(select(JstOrderWritebackJob)) is None


@pytest.mark.anyio
async def test_push_create_sync_refuses_duplicate_o_id(bench):
    db, session = bench
    db.add(SalesOrder(id=78, order_no='7166003', customer_id=55, owner_id=9,
                      sales_owner_id=9, total_amount=Decimal('10'), currency='CNY', status='pending'))
    db.commit()
    order = db.get(SalesOrder, 77)
    with pytest.raises(AppError) as err:
        await wb.push_create_sync(
            session, order, shop_id='16367943', so_id='DY12', operator_id=9,
            writer=capture_writer({'code': '0', 'msg': 'ok',
                                   'data': [{'so_id': 'DY12', 'o_id': '7166003'}]}),
        )
    assert '已被 CRM 另一张订单占用' in err.value.message
    assert order.order_no == 'SO202612090001'
    assert db.scalar(select(JstOrderWritebackJob).where(JstOrderWritebackJob.kind == 'cancel')) is None