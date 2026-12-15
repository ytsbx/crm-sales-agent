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
from app.core.deps import CurrentUser
from app.modules.customer.model import Customer
from app.modules.integration.model import ExternalRecord, ExternalSyncWatermark, IntegrationLog
from app.modules.shipment import service as svc
from app.modules.shipment.model import (
    AMOUNT_PENDING, AMOUNT_VERIFIED,
    JstBuyerLink, JstDrpLink, JstDrpPartner, JstSalesLink, JstShipment, JstShipmentItem,
)
from app.modules.user.model import Department, User
from conftest import SyncSessionAsAsync, make_engine

LOCAL = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 12, 9, 6, 0, tzinfo=LOCAL)
DAY8 = datetime(2026, 12, 8, 0, 0, tzinfo=LOCAL)
DAY9 = DAY8 + timedelta(days=1)


@pytest.fixture
def board():
    engine = make_engine()
    for model in (JstShipment, JstShipmentItem, JstBuyerLink, JstDrpLink, JstSalesLink,
                  # 待归属供销桶按分销商拆分要查档案字典（2026-12-11）
                  JstDrpPartner,
                  ExternalRecord, ExternalSyncWatermark, IntegrationLog, AuditLog):
        model.__table__.create(engine, checkfirst=True)
    from app.modules.order.model import SalesOrder
    from app.modules.order.jst_order_store import JstOrder
    for model in (SalesOrder, JstOrder, ExternalRecord):
        model.__table__.create(engine, checkfirst=True)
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
    base.setdefault('created', base['io_date'])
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
async def test_board_keeps_jst_named_seller_as_own_bucket(board):
    """2026-12-11 主人口径：聚水潭单上写了业务员、CRM 没这个账号的，
    按「本名」单独成桶（n:<本名>），不再混进「未归属」；括号里的花名当工号小字保留。"""
    db, session = board
    db.add(User(id=9, username='sally', name='刘帅帅', password_hash='x'))
    db.commit()
    await _seed(db, session, 1, owner=9)
    await _seed(db, session, 2, owner=None, order_staff_name='孟晓敏（安安）')
    await _seed(db, session, 3, owner=None)

    result = await svc.daily_board(session, start=DAY8, end=DAY9)
    by_key = {i['owner_key']: i for i in result['items']}
    assert by_key['u:9']['sales_name'] == '刘帅帅'
    assert by_key['n:孟晓敏']['shipment_count'] == 1
    assert by_key['n:孟晓敏']['sales_name'] == '孟晓敏'
    assert by_key['n:孟晓敏']['sales_owner_id'] is None
    assert by_key['n:孟晓敏']['sales_titles'] == ['安安']
    # 未归属桶只剩真正没写名字的那张
    assert by_key['unassigned']['shipment_count'] == 1
    assert result['items'][-1]['owner_key'] == 'unassigned'


@pytest.mark.anyio
async def test_board_merges_same_person_two_employee_numbers(board):
    """同一个人两个聚水潭工号（刘倩倩（主管号）/（倩倩））并成一行，工号当小字（2026-12-11）。"""
    db, session = board
    await _seed(db, session, 1, owner=None, order_staff_name='刘倩倩（主管号）')
    await _seed(db, session, 2, owner=None, order_staff_name='刘倩倩（倩倩）')
    await _seed(db, session, 3, owner=None, order_staff_name='张晟源（阿福）')
    await _seed(db, session, 4, owner=None, order_staff_name='张晟源')

    result = await svc.daily_board(session, start=DAY8, end=DAY9)
    by_key = {i['owner_key']: i for i in result['items']}
    assert by_key['n:刘倩倩']['shipment_count'] == 2
    assert by_key['n:刘倩倩']['sales_titles'] == ['主管号', '倩倩']
    # 有无括号是同一个人：本名相同就并到一起
    assert by_key['n:张晟源']['shipment_count'] == 2
    assert 'n:刘倩倩（倩倩）' not in by_key

    # 点进合并后的那一行，两段工号的单都要能看到（否则合并后明细变空）
    viewer = CurrentUser(User(id=99, username='admin', name='管理员'), {'order:view'}, [], 'all')
    detail = await svc.board_shipments(session, user=viewer, start=DAY8, view='count',
                                       entry='n:刘倩倩', supply_only=None, page=1)
    assert detail['total'] == 2


@pytest.mark.anyio
async def test_board_rankings_use_active_sku_statuses_and_customer_scope(board):
    db, session = board
    viewer = User(id=9, username='sally', name='刘帅帅', password_hash='x')
    db.add_all([viewer, Customer(id=1, name='公开客户', pool_status='public'),
                Customer(id=2, name='其他客户')])
    db.commit()
    for number, customer, status in [(1, 1, 'Confirmed'), (2, 2, 'Confirmed'),
                                     (3, None, 'Confirmed'), (4, 1, 'WaitConfirm'), (5, 1, 'Delete')]:
        shipment = await _seed(db, session, number, owner=9, status=status)
        shipment.customer_id = customer
        db.commit()

    result = await svc.daily_board(session, start=DAY8, end=DAY9,
                                   ranking_user=CurrentUser(viewer, {'customer:view'}, [], 'self'))
    products = result['rankings']['products']
    assert [(r['sku'], Decimal(r['qty']), r['shipment_count']) for r in products] == [('SKU-1', 8, 4)]
    customers = result['rankings']['customers']['offline']
    assert [(r['customer_id'], r['shipment_count'], Decimal(r['amount'])) for r in customers] == [
        (1, 2, 200), (None, 1, 100),
    ]
    current = CurrentUser(viewer, {'customer:view'}, [], 'self')
    sku_detail = await svc.board_shipments(session, user=current, start=DAY8, view='products',
                                           entry='SKU-1', supply_only=None, page=1)
    assert sku_detail['total'] == 4
    assert sum(Decimal(row['sku_quantity']) for row in sku_detail['items']) == 8
    customer_detail = await svc.board_shipments(session, user=current, start=DAY8, view='customers',
                                                entry='1', supply_only=False, page=1)
    assert {row['io_id']: Decimal(row['counted_amount']) for row in customer_detail['items']} == {1: 100, 4: 100}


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
    await _seed(db, session, 2, owner=9, o_id=7164937, order_type='普通订单,供销Plus',
                pay_amount=None, buyer_paid_amount=None,
                items=[{'ioi_id': 21, 'sku_id': 'S', 'name': '桶', 'qty': '1',
                        'sale_price': None, 'sale_amount': None}])        # 未结算
    result = await svc.daily_board(session, start=DAY8, end=DAY9)
    by_owner = {i['sales_owner_id']: i for i in result['items']}
    supply = result['supply']['items'][0]
    assert supply['no_price_count'] == 1
    assert supply['pending_count'] == 0
    assert by_owner[9]['shipment_count'] == 1
    assert supply['shipment_count'] == 1
    assert Decimal(by_owner[9]['goods_amount']) == Decimal('100')
    assert Decimal(result['total_goods_amount']) == Decimal('100')
@pytest.mark.anyio
async def test_supply_board_counts_due_export_once_across_days(board, tmp_path):
    from openpyxl import Workbook
    from app.modules.order.jst_order_store import JstOrder
    from app.modules.order.jst_paid import ingest_export

    db, session = board
    order_type = '普通订单,供销Plus'
    for shipment_no, status in [(11, 'SentCancelled'), (12, 'Delete'), (13, 'Cancelled')]:
        await _seed(db, session, shipment_no, o_id=7164937, order_type=order_type, status=status,
                    io_date='2026-12-07 09:00:00')
    await _seed(db, session, 1, o_id=7164937, order_type=order_type, status='WaitConfirm',
                io_date='2026-12-07 10:00:00')
    await _seed(db, session, 2, o_id=7164937, order_type=order_type, pay_amount=None)
    await _seed(db, session, 3, o_id=7164937, order_type=order_type, pay_amount=None,
                io_date='2026-12-09 10:00:00')
    await _seed(db, session, 4, o_id=7169051, order_type=order_type, pay_amount='80')
    db.add(JstOrder(order_id=7169051, ordered_at=DAY8, synced_at=NOW,
                    payload={'channel': '供销分销', 'amount': '61.95', 'paid_amount': '12998.70'}))
    db.commit()

    workbook = Workbook()
    workbook.active.append(['内部订单号', '已付金额', '应付金额'])
    workbook.active.append([7164937, 12998.70, 91])
    workbook.active.append([7164937, 12998.70, 91])
    workbook.active.append([7169051, 55, 0])
    path = tmp_path / '订单.xlsx'
    workbook.save(path)
    assert await ingest_export(session, path) == 2
    assert await ingest_export(session, path) == 0

    viewer = CurrentUser(User(id=99, username='admin', name='管理员'), {'customer:view'}, [], 'all')
    initial = await svc.daily_board(session, start=DAY8 - timedelta(days=1), end=DAY8, ranking_user=viewer)
    initial_detail = await svc.board_shipments(session, user=viewer, start=DAY8 - timedelta(days=1),
                                               view='amount', entry='unassigned', supply_only=True, page=1)
    assert initial['supply']['shipment_count'] == initial_detail['total'] == 1
    assert Decimal(initial['supply']['total_goods_amount']) == Decimal(initial_detail['items'][0]['counted_amount']) == 91
    first_board = await svc.daily_board(session, start=DAY8, end=DAY9, ranking_user=viewer)
    later_board = await svc.daily_board(session, start=DAY9, end=DAY9 + timedelta(days=1), ranking_user=viewer)
    first, later = first_board['supply'], later_board['supply']
    assert Decimal(first_board['rankings']['customers']['supply'][0]['amount']) == Decimal('61.95')
    later_bucket = later_board['rankings']['customers']['supply'][0]
    assert later_bucket['amount'] is None
    assert later_bucket['missing_amount_count'] == 0
    first_detail = await svc.board_shipments(session, user=viewer, start=DAY8,
                                             view='amount', entry='unassigned', supply_only=True, page=1)
    later_detail = await svc.board_shipments(session, user=viewer, start=DAY9,
                                             view='amount', entry='unassigned', supply_only=True, page=1)
    assert {row['o_id']: row['later_batch'] for row in first_detail['items']} == {7164937: True, 7169051: False}
    assert sum(Decimal(row['counted_amount'] or 0) for row in first_detail['items']) == Decimal('61.95')
    assert later_detail['items'][0]['counted_amount'] is None
    assert later_detail['items'][0]['later_batch'] is True
    assert Decimal(first['total_goods_amount']) == Decimal('61.95')
    assert first['shipment_count'] == 2
    assert first['items'][0]['no_price_count'] == 0
    assert Decimal(later['total_goods_amount']) == 0
    assert later['shipment_count'] == 1
    assert later['items'][0]['no_price_count'] == 0


@pytest.mark.anyio
async def test_claim_queue_public_unowned_and_scoped_owned(board):
    from app.core.errors import AppError

    db, session = board
    viewer = User(id=9, username='sally', name='刘帅帅', password_hash='x')
    other = User(id=10, username='other', name='其他业务员', password_hash='x')
    db.add_all([viewer, other, Customer(id=21, name='公开客户', pool_status='public')])
    db.commit()
    current = CurrentUser(viewer, {'customer:view', 'customer:update', 'order:view'}, [], 'self')
    free = await _seed(db, session, 101, owner=None, buyer_id='free')
    mine = await _seed(db, session, 102, owner=9, buyer_id='mine')
    theirs = await _seed(db, session, 103, owner=10, buyer_id='theirs')
    await _seed(db, session, 104, status='Delete', buyer_id='void')
    found, total, _ = await svc.list_shipments(session, queue_kind='customer', queue_owner_ids=[9])
    assert total == 2
    assert {row['id'] for row in found} == {free.id, mine.id}
    found, total, _ = await svc.list_shipments(session, queue_kind='owner', queue_owner_ids=[10])
    assert total == 1 and found[0]['id'] == free.id

    with pytest.raises(AppError) as denied:
        await svc.claim_shipment(session, shipment_id=theirs.id, customer_id=21, sales_owner_id=None,
                                 operator_id=9, queue_user=current, queue_kind='customer')
    assert denied.value.http_status == 403

    await svc.claim_shipment(session, shipment_id=free.id, customer_id=21, sales_owner_id=9,
                             operator_id=9, preserve_sales_owner=True, queue_user=current, queue_kind='customer')
    assert free.customer_id == 21 and free.sales_owner_id == 9
    with pytest.raises(AppError) as conflict:
        await svc.claim_shipment(session, shipment_id=free.id, customer_id=21, sales_owner_id=None,
                                 operator_id=9, queue_user=current, queue_kind='customer')
    assert conflict.value.http_status == 409

    mine.sales_owner_id = None
    mine.customer_id = 21
    db.flush()
    await svc.claim_shipment(session, shipment_id=mine.id, customer_id=None, sales_owner_id=None,
                             operator_id=9, queue_user=current, queue_kind='owner')
    assert mine.sales_owner_id == 9 and mine.customer_id == 21
    basis = mine.attribution_basis
    db.commit()
    refreshed, outcome = await svc.upsert_shipment(
        session, row(102, buyer_id='mine', order_staff_name='', modified='2026-12-09 10:00:00'),
        now=NOW,
    )
    assert outcome == 'updated'
    assert (refreshed.sales_owner_id, refreshed.customer_id) == (9, 21)
    assert refreshed.attribution_basis == basis and refreshed.claimed_by == 9


@pytest.mark.anyio
async def test_claim_owner_compares_base_name_not_full_name(board):
    """认领业务员比本名：聚水潭写「张晟源（阿福）」，账号叫「张晟源」，不该被挡（2026-12-11）。"""
    db, session = board
    user = User(id=9, username='afu', name='张晟源', password_hash='x')
    db.add_all([user, Customer(id=21, name='客户甲', pool_status='public')])
    db.commit()
    shipment = await _seed(db, session, 301, owner=None, order_staff_name='张晟源（阿福）')
    # upsert 时可能已按字典自动认亲，这里还原成「客户已挂、业务员待认领」
    shipment.sales_owner_id = None
    shipment.customer_id = 21
    db.commit()

    current = CurrentUser(user, {'customer:view', 'customer:update', 'order:view'}, [], 'self')
    await svc.claim_shipment(session, shipment_id=shipment.id, customer_id=None, sales_owner_id=None,
                             operator_id=9, queue_user=current, queue_kind='owner')
    assert shipment.sales_owner_id == 9


@pytest.mark.anyio
async def test_customer_supply_unassigned_bucket_lists_distributors(board):
    """客户视图的待归属大桶要按分销商拆开，能说清「几家 · 各多少张」（2026-12-11）。"""
    db, session = board
    db.add(JstDrpPartner(drp_co_id='DRP-A', name='每时美家', status='启用'))
    db.commit()
    await _seed(db, session, 401, owner=None, o_id=7001, drp_co_id_from='DRP-A',
                order_type='普通订单,供销Plus')
    await _seed(db, session, 402, owner=None, o_id=7002, drp_co_id_from='DRP-A',
                order_type='普通订单,供销Plus')
    await _seed(db, session, 403, owner=None, o_id=7003, drp_co_id_from='DRP-B',
                order_type='普通订单,供销Plus')

    viewer = CurrentUser(User(id=99, username='admin', name='管理员'), {'customer:view'}, [], 'all')
    result = await svc.daily_board(session, start=DAY8, end=DAY9, ranking_user=viewer)
    bucket = result['rankings']['customers']['supply'][0]
    assert bucket['customer_id'] is None
    assert bucket['shipment_count'] == 3
    assert bucket['distributor_count'] == 2
    assert [(d['drp_co_id'], d['shipment_count']) for d in bucket['distributors']] == [
        ('DRP-A', 2), ('DRP-B', 1),
    ]
    # 档案字典有名字的用名字，查不到的留空由前端显示编号
    assert bucket['distributors'][0]['name'] == '每时美家'
    assert bucket['distributors'][1]['name'] is None


@pytest.mark.anyio
async def test_customer_supply_unassigned_detail_drills_down_by_distributor(board):
    """待归属供销明细能按分销商下钻：选一家只出这家，分组条仍是全量（2026-12-12）。"""
    db, session = board
    db.add(JstDrpPartner(drp_co_id='DRP-A', name='每时美家', status='启用'))
    db.commit()
    await _seed(db, session, 411, owner=None, o_id=7101, drp_co_id_from='DRP-A',
                order_type='普通订单,供销Plus')
    await _seed(db, session, 412, owner=None, o_id=7102, drp_co_id_from='DRP-A',
                order_type='普通订单,供销Plus')
    await _seed(db, session, 413, owner=None, o_id=7103, drp_co_id_from='DRP-B',
                order_type='普通订单,供销Plus')

    viewer = CurrentUser(User(id=99, username='admin', name='管理员'), {'customer:view', 'order:view'}, [], 'all')
    page = await svc.board_shipments(session, user=viewer, start=DAY8, view='customers',
                                     entry='unassigned', supply_only=True, page=1)
    assert page['total'] == 3
    groups = {g['drp_co_id']: g for g in page['distributors']}
    assert groups['DRP-A']['shipment_count'] == 2
    assert groups['DRP-A']['name'] == '每时美家'
    assert groups['DRP-B']['shipment_count'] == 1

    only = await svc.board_shipments(session, user=viewer, start=DAY8, view='customers',
                                     entry='unassigned', supply_only=True, page=1, drp_co_id='DRP-A')
    assert only['total'] == 2
    assert {row['drp_co_id_from'] for row in only['items']} == {'DRP-A'}
    # 下钻时分组条仍是全量，切回「全部」不用重算
    assert sum(g['shipment_count'] for g in only['distributors']) == 3


@pytest.mark.anyio
@pytest.mark.parametrize(('scope', 'visible'), [
    ('self', {501}),
    ('department', {501, 502}),
    ('all', {501, 502, 503, 504}),
])
async def test_board_and_drills_share_visibility_and_status_filters(board, scope, visible):
    db, session = board
    viewer = User(id=9, username='viewer', name='业务一', password_hash='x', department_id=1)
    db.add_all([Department(id=1, name='一部'), Department(id=2, name='二部')])
    db.flush()
    db.add_all([
        viewer,
        User(id=10, username='peer', name='业务二', password_hash='x', department_id=1),
        User(id=11, username='other', name='业务三', password_hash='x', department_id=2),
    ])
    db.commit()
    kind = '普通订单,供销Plus'
    await _seed(db, session, 501, owner=9, order_type=kind, drp_co_id_from='DRP-A', status='WaitConfirm')
    await _seed(db, session, 502, owner=10, order_type=kind, drp_co_id_from='DRP-A', status='Archive')
    await _seed(db, session, 503, owner=11, order_type=kind, drp_co_id_from='DRP-B')
    await _seed(db, session, 504, order_type=kind)
    await _seed(db, session, 505, owner=9, order_type=kind, status='SentCancelled')
    user = CurrentUser(viewer, {'order:view', 'customer:view'}, [], scope)

    result = await svc.daily_board(session, start=DAY8, end=DAY9, ranking_user=user)
    compact = await svc.daily_board(session, start=DAY8, end=DAY9, ranking_user=user, include_rankings=False)
    assert compact['supply'] == result['supply']
    assert 'rankings' not in compact
    assert result['supply']['shipment_count'] == len(visible)
    for seller in result['supply']['items']:
        sellers = await svc.board_shipments(session, user=user, start=DAY8, view='count',
                                            entry=seller['owner_key'], supply_only=True, page=1)
        assert sellers['total'] == seller['shipment_count']

    customer = result['rankings']['customers']['supply'][0]
    drill = await svc.board_shipments(session, user=user, start=DAY8, view='customers',
                                    entry='unassigned', supply_only=True, page=1)
    assert {item['io_id'] for item in drill['items']} == visible
    assert customer['shipment_count'] == drill['total'] == len(visible)
    assert customer['distributors'] == drill['distributors']
    for distributor in drill['distributors']:
        filtered = await svc.board_shipments(
            session, user=user, start=DAY8, view='customers', entry='unassigned', supply_only=True,
            page=1, page_size=1, drp_co_id=distributor['drp_co_id'],
        )
        assert filtered['total'] == distributor['shipment_count']
        assert len(filtered['items']) == 1
        assert filtered['distributors'] == drill['distributors']

    for sku_status, eligible in [('all', {501, 502, 503, 504}), ('confirmed', {503, 504}), ('wait', {501})]:
        ranked = await svc.daily_board(
            session, start=DAY8, end=DAY9, ranking_user=user, sku_status=sku_status,
        )
        sku = await svc.board_shipments(
            session, user=user, start=DAY8, view='products', entry='SKU-1',
            supply_only=None, page=1, sku_status=sku_status,
        )
        expected = visible & eligible
        assert {item['io_id'] for item in sku['items']} == expected
        assert sum(item['shipment_count'] for item in ranked['rankings']['products']) == sku['total']
        assert sum(Decimal(item['qty']) for item in ranked['rankings']['products']) == 2 * len(expected)

    queue, _, _ = await svc.list_shipments(session, queue_kind='customer', queue_owner_ids=[9])
    assert {item['io_id'] for item in queue} == {501, 504}


@pytest.mark.anyio
async def test_claim_buyer_account_distinct_receivers(board):
    from app.modules.shipment.router import list_claim_queue

    db, session = board
    viewer = User(id=99, username='admin', name='管理员', password_hash='x')
    db.add_all([viewer, Customer(id=21, name='采购客户', pool_status='public')])
    db.commit()
    current = CurrentUser(viewer, {'customer:view', 'customer:update', 'order:view'}, [], 'all')
    account = dict(shop_buyer_id='采购店', buyer_id='buyer-1')
    one = await _seed(db, session, 811, receiver_name='收件甲', **account)
    two = await _seed(db, session, 812, receiver_name='收件乙', **account)
    other = await _seed(db, session, 813, receiver_name='收件甲', shop_buyer_id='采购店', buyer_id='buyer-2')
    queue = await list_claim_queue(kind='customer', session=session, user=current, keyword='采购店', page=1, page_size=20)
    assert {r['receiver_name'] for r in queue['data']['items']} == {'收件甲', '收件乙'}
    assert all(r['shop_buyer_id'] == '采购店' and 'receiver_mobile' not in r for r in queue['data']['items'])
    detail = await svc.board_shipments(session, user=current, start=DAY8, view='amount',
                                       entry='unassigned', supply_only=False, page=1)
    assert [r['shop_buyer_id'] for r in detail['items']] == ['采购店'] * 3
    await svc.claim_shipment(session, shipment_id=one.id, customer_id=21, sales_owner_id=99,
                             operator_id=99, queue_user=current, queue_kind='customer')
    assert two.customer_id == 21 and other.customer_id is None
    assert await svc.resolve_customer(session, dict(account, receiver_name='收件丙')) == (21, 'buyer_link')


@pytest.mark.anyio
async def test_board_non_delivery_reconciliation(board):
    from app.modules.order.jst_order_read import parse_page
    from app.modules.order.jst_order_store import import_orders
    db, session = board
    await _seed(db, session, 13851087, o_id=7183283, pay_amount='3590', items=[
        dict(ioi_id=1, sku_id='3343GP-B', qty=100, sale_price=35, sale_amount=3500)])
    await _seed(db, session, 2, pay_amount=None, buyer_paid_amount=None)
    source = dict(o_id=7183283, shop_id='1001', order_date=DAY8.isoformat(), pay_amount=3590, items=[
        dict(sku_id='3343GP-B', sku_type='normal', qty=100, price=35, amount=3500),
        dict(sku_id='GSYP', sku_type='no_deliver', qty=10, price=9, amount=90)])
    for i, (kind, review) in enumerate([(None, 1), ('no_deliver', 0), ('normal', 1), ('no_deliver', 1)]):
        if kind:
            source['items'][1]['sku_type'] = kind
            if i == 3:
                source['items'][0]['sku_id'] = 'other'
            records = parse_page(dict(code=0, orders=[source], page_index=1, has_next=False), 1)['items']
            await import_orders(session, records, captured_at=NOW + timedelta(seconds=i), offline_shop_ids={'1001'})
        result = await svc.daily_board(session, start=DAY8, end=DAY9)
        bucket = result['items'][0]
        assert bucket['counted_review_count'] == bucket['anomaly_count'] == review
        assert bucket['no_price_count'] == bucket['counted_amount_count'] == 1
        assert Decimal(bucket['goods_amount']) == 3590
