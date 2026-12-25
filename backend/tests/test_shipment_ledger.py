"""出货台账回归（2026-12-09 主人确认清单）：范围/金额关/归属/认领/作废/重跑幂等。"""

from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.audit import AuditLog
from app.core.database import get_db
from app.core.deps import get_current_user
from app.core.errors import register_exception_handlers
from app.core.jsonio import DecimalJSONResponse
from app.modules.customer.model import Customer
from app.modules.integration.model import ExternalSyncWatermark, IntegrationLog
from app.modules.shipment import service as svc
from app.modules.shipment.model import (
    ATTR_AUTO, ATTR_CLAIMED, ATTR_UNATTRIBUTED,
    AMOUNT_ANOMALY, AMOUNT_NO_PRICE, AMOUNT_PENDING, AMOUNT_VERIFIED,
    JstBuyerLink, JstDrpLink, JstDrpPartner, JstSalesLink, JstShipment, JstShipmentItem,
)
from app.modules.user.model import User
from conftest import SyncSessionAsAsync, make_engine, make_user
from app.modules.shipment.price_change import (
    JstShipmentPriceChange, change_item_price, price_context,
)

NOW = datetime(2026, 12, 9, 6, 0, tzinfo=UTC)


@pytest.fixture
def ledger():
    from app.modules.integration.model import ExternalRecord
    engine = make_engine()
    for model in (ExternalRecord, JstShipment, JstShipmentItem, JstBuyerLink, JstDrpLink, JstDrpPartner,
                  JstSalesLink, JstShipmentPriceChange, ExternalSyncWatermark, IntegrationLog, AuditLog):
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
        'order_staff_name': '刘倩倩（主管号）', 'buyer_id': '1346530',
        'items': [{'ioi_id': io_id * 10 + 1, 'sku_id': 'SKU-1', 'name': '桶',
                   'qty': '2', 'sale_price': '50', 'sale_amount': '100'}],
    }
    base.update(values)
    base.setdefault('created', base['io_date'])
    return base


def reader_factory(pages):
    """pages: {date_type: [rows...]}；回看窗（date_type=0）默认空。"""
    async def reader(params):
        rows = pages.get(int(params['date_type']), [])
        page = int(params['page_index'])
        chunk = rows[(page - 1) * 50: page * 50]
        return {'page': page, 'has_next': page * 50 < len(rows), 'records': chunk}
    return reader


@pytest.mark.anyio
async def test_scope_only_offline_drp_monthly(ledger):
    db, session = ledger
    assert svc.in_scope({'shop_name': '线下批发'})
    assert svc.in_scope({'shop_name': '{线下}木棉（Sally）'})
    assert svc.in_scope({'shop_name': '抖店', 'order_type': '普通订单,供销Plus'})
    assert svc.in_scope({'shop_name': '百年正和', 'labels': '月结（业务用）'})
    assert not svc.in_scope({'shop_name': '抖店旗舰店', 'order_type': '普通订单'})
    assert not svc.in_scope({'shop_name': '天猫店', 'labels': 'VIP'})


@pytest.mark.anyio
async def test_amount_gate(ledger):
    db, session = ledger
    status, issues, line_ok = svc.amount_check(row())
    assert status == AMOUNT_VERIFIED and not issues and line_ok[1] is True
    bad = row()
    bad['items'][0]['sale_amount'] = '90'
    status, issues, _ = svc.amount_check(bad)
    assert status == AMOUNT_ANOMALY and issues
    status, _, _ = svc.amount_check(row(pay_amount=None))
    assert status == AMOUNT_PENDING


@pytest.mark.anyio
async def test_amount_gate_no_price_drp(ledger):
    """三口径：供销整单无价=未结算(正常)；有任一价仍待核；零售整单无价=待核。"""
    db, session = ledger
    nop = row(order_type='普通订单,供销Plus', pay_amount=None, buyer_paid_amount=None,
              items=[{'ioi_id': 91, 'sku_id': 'SKU-9', 'name': '桶', 'qty': '1',
                      'sale_price': None, 'sale_amount': None}])
    status, issues, line_ok = svc.amount_check(nop)
    assert status == AMOUNT_NO_PRICE and not issues and line_ok[1] is None
    part = row(order_type='普通订单,供销Plus', pay_amount=None, buyer_paid_amount=None)
    status, _, _ = svc.amount_check(part)
    assert status == AMOUNT_PENDING
    retail = row(pay_amount=None, buyer_paid_amount=None,
                 items=[{'ioi_id': 92, 'sku_id': 'SKU-9', 'name': '桶', 'qty': '1',
                         'sale_price': None, 'sale_amount': None}])
    status, _, _ = svc.amount_check(retail)
    assert status == AMOUNT_PENDING


@pytest.mark.anyio
async def test_price_change_keeps_original_and_audit(ledger):
    """改价必填原因；原价取最早一次改前价，改两次也不丢；明细金额按数量重算。"""
    db, session = ledger
    pages = {2: [row(1)], 0: []}
    await svc.run_sync(session, reader=reader_factory(pages), now=NOW)
    shipment = db.scalar(select(JstShipment).where(JstShipment.io_id == 1))
    item = db.scalar(select(JstShipmentItem).where(JstShipmentItem.ioi_id == 11))
    original = item.sale_price
    with pytest.raises(Exception):
        await change_item_price(session, shipment_id=shipment.id, item_id=item.id,
                                new_price=Decimal('38'), reason='  ', operator_id=9)
    result = await change_item_price(session, shipment_id=shipment.id, item_id=item.id,
                                     new_price=Decimal('38'), reason='按报价修正', operator_id=9)
    assert result['old_price'] == original
    assert item.sale_price == Decimal('38') and item.sale_amount == Decimal('76')
    await change_item_price(session, shipment_id=shipment.id, item_id=item.id,
                            new_price=Decimal('40'), reason='二次修正', operator_id=9)
    ctx = await price_context(session, shipment_id=shipment.id, items=[{
        'ioi_id': item.ioi_id, 'sku_id': item.sku_id, 'sale_price': item.sale_price,
    }])
    assert ctx[0]['original_price'] == original
    assert len(ctx[0]['price_changes']) == 2
    assert ctx[0]['price_changes'][0]['reason'] == '按报价修正'


@pytest.mark.anyio
async def test_base_price_snapshot_saved(ledger):
    """这张单当时的基础售价要单独存快照，别跟成本/当前主档混。"""
    from decimal import Decimal
    from app.modules.shipment.jst_outbound_read import parse_page
    parsed = parse_page({'data': {'datas': [{'io_id': 1, 'items': [{
        'ioi_id': 11, 'sku_id': 'SKU-1', 'name': '桶', 'qty': '2',
        'sale_price': '50', 'sale_amount': '100',
        'sale_base_price': '60', 'order_base_price': None,
    }]}], 'page_index': 1, 'has_next': False}}, 1)
    assert parsed['records'][0]['items'][0]['sale_base_price'] == '60'
    db, session = ledger
    row_data = row(1, items=[parsed['records'][0]['items'][0]])
    await svc.run_sync(session, reader=reader_factory({2: [row_data], 0: []}), now=NOW)
    item = db.scalar(select(JstShipmentItem).where(JstShipmentItem.ioi_id == 11))
    assert item.base_price == Decimal('60')


@pytest.mark.anyio
async def test_sync_scope_attribution_and_rerun(ledger, monkeypatch):
    db, session = ledger
    db.add(User(id=7, username='qq', name='刘倩倩（主管号）', password_hash='x'))
    db.add(Customer(id=55, name='百年羚'))
    db.add(JstBuyerLink(shop_id='1001', buyer_id='1346530', customer_id=55))
    db.commit()
    pages = {
        2: [
            row(1),                                        # 单上有人 + 对照命中 → 自动归属
            row(2, shop_id='9001', shop_name='抖店旗舰店'),   # 平台零售 → 不进台账
            row(3, order_staff_name='李佳雯（佳雯）', buyer_id='888'),  # 代录 → 未归属
        ],
        0: [],
    }
    monkeypatch.setattr(svc.settings, 'jst_shipment_lookback_days', 1)
    result = await svc.run_sync(session, reader=reader_factory(pages), now=NOW)
    assert result['inserted'] == 2 and result['out_of_scope'] == 1
    first = db.scalar(select(JstShipment).where(JstShipment.io_id == 1))
    assert first.sales_owner_id == 7 and first.customer_id == 55
    assert first.attribution_status == ATTR_AUTO
    third = db.scalar(select(JstShipment).where(JstShipment.io_id == 3))
    assert third.attribution_status == ATTR_UNATTRIBUTED and third.customer_id is None
    # 重跑同数据：不重复建行，只记重复
    again = await svc.run_sync(session, reader=reader_factory(pages), now=NOW)
    assert again['inserted'] == 0 and again['duplicates'] == 2
    assert db.scalar(select(JstShipment).where(JstShipment.io_id == 1)).collected_count == 2
    # 作废：状态改 Delete，行保留、归属保留
    pages[2] = [row(1, status='Delete'), row(3, order_staff_name='李佳雯（佳雯）', buyer_id='888')]
    third_run = await svc.run_sync(session, reader=reader_factory(pages), now=NOW)
    assert third_run['updated'] == 1
    voided = db.scalar(select(JstShipment).where(JstShipment.io_id == 1))
    assert voided.status == 'Delete' and voided.customer_id == 55


@pytest.mark.anyio
async def test_staff_name_alone_marks_attributed(ledger, monkeypatch):
    """面单写了业务员、客户还没挂上：业务员照旧认出来，但归属状态保持未归属。

    2026-12-11 主人口径：归属状态只认有没有客户。业务员分桶看 sales_owner_id，
    不受这一栏影响，所以这里同时断言 owner 已认、状态仍是未归属。
    """
    db, session = ledger
    db.add(User(id=7, username='qq', name='刘倩倩（主管号）', password_hash='x'))
    db.commit()
    pages = {2: [row(1, buyer_id='999')], 0: []}
    monkeypatch.setattr(svc.settings, 'jst_shipment_lookback_days', 1)
    await svc.run_sync(session, reader=reader_factory(pages), now=NOW)
    r = db.scalar(select(JstShipment).where(JstShipment.io_id == 1))
    assert r.sales_owner_id == 7
    assert r.customer_id is None
    assert r.attribution_status == ATTR_UNATTRIBUTED


@pytest.mark.anyio
async def test_claim_related_phone_candidates(ledger):
    """有买家号时只列同买家候选，不能因同电话跨买家。"""
    db, session = ledger
    db.add(Customer(id=55, name='汇馨'))
    db.add(User(id=9, username='sally', name='刘帅帅', password_hash='x'))
    db.commit()
    common = dict(shop_id='1001', shop_name='线下批发', receiver_name='汇馨',
                  receiver_mobile='17653419711')
    pages = {2: [
        row(1, **dict(common, buyer_id='101')),
        row(2, **dict(common, buyer_id='101')),
        row(3, **dict(common, buyer_id='303')),
    ], 0: []}
    await svc.run_sync(session, reader=reader_factory(pages), now=NOW)
    first = db.scalar(select(JstShipment).where(JstShipment.io_id == 1))
    result = await svc.claim_shipment(session, shipment_id=first.id, customer_id=55,
                                      sales_owner_id=9, operator_id=9, backfill_ids=[])
    assert result['backfilled'] == 0
    for io_id in (2, 3):
        r = db.scalar(select(JstShipment).where(JstShipment.io_id == io_id))
        assert r.customer_id is None and r.sales_owner_id is None
    candidates = await svc.related_unattributed(session, shipment_id=first.id)
    assert candidates['total'] == 1
    picked = candidates['items'][0]['shipment_id']
    await svc.claim_shipment(session, shipment_id=picked, customer_id=55,
                             sales_owner_id=9, operator_id=9)
    picked_row = db.scalar(select(JstShipment).where(JstShipment.id == picked))
    assert picked_row.io_id == 2 and picked_row.customer_id == 55 and picked_row.sales_owner_id == 9


@pytest.mark.anyio
async def test_claim_default_owner_keeps_existing_assignment(ledger):
    db, session = ledger
    db.add(Customer(id=55, name='认领客户'))
    db.add_all([
        User(id=9, username='current', name='当前业务员', password_hash='x'),
        User(id=10, username='existing', name='原业务员', password_hash='x'),
    ])
    db.add(JstSalesLink(jst_name='原业务员', user_id=10))
    db.commit()
    pages = {2: [
        row(1, order_staff_name='', buyer_id='101'),
        row(2, order_staff_name='原业务员', buyer_id='202'),
        row(3, order_staff_name='尚未映射', buyer_id='303'),
    ], 0: []}
    await svc.run_sync(session, reader=reader_factory(pages), now=NOW)
    shipments = db.scalars(select(JstShipment).order_by(JstShipment.io_id)).all()
    for shipment in shipments:
        await svc.claim_shipment(session, shipment_id=shipment.id, customer_id=55,
                                 sales_owner_id=9, operator_id=9, preserve_sales_owner=True)
    assert [shipment.customer_id for shipment in shipments] == [55, 55, 55]
    assert [shipment.sales_owner_id for shipment in shipments] == [9, 10, None]


@pytest.mark.anyio
async def test_claim_links_buyer_and_future_auto(ledger):
    db, session = ledger
    db.add(Customer(id=55, name='百年羚'))
    db.add(User(id=9, username='sally', name='刘帅帅', password_hash='x'))
    db.commit()
    pages = {2: [row(3, order_staff_name='李佳雯（佳雯）', buyer_id='888',
                     io_date='2026-12-07 10:00:00')], 0: []}
    await svc.run_sync(session, reader=reader_factory(pages), now=NOW)
    old = db.scalar(select(JstShipment).where(JstShipment.io_id == 3))
    assert old.attribution_status == ATTR_UNATTRIBUTED
    result = await svc.claim_shipment(session, shipment_id=old.id, customer_id=55,
                                      sales_owner_id=9, operator_id=9)
    assert result['backfilled'] == 0
    link = db.scalar(select(JstBuyerLink).where(JstBuyerLink.buyer_id == '888'))
    assert link and link.customer_id == 55
    assert db.scalar(select(JstShipment).where(JstShipment.io_id == 3)).attribution_status == ATTR_CLAIMED
    # 之后同买家新单自动挂；认领过的单不被重拉改归属
    pages[2] = [row(3, order_staff_name='李佳雯（佳雯）', buyer_id='888', io_date='2026-12-07 10:00:00'),
                row(4, order_staff_name='李佳雯（佳雯）', buyer_id='888')]
    await svc.run_sync(session, reader=reader_factory(pages), now=NOW)
    new = db.scalar(select(JstShipment).where(JstShipment.io_id == 4))
    assert new.customer_id == 55 and new.attribution_basis == 'buyer_link'
    assert db.scalar(select(JstShipment).where(JstShipment.io_id == 3)).attribution_status == ATTR_CLAIMED


@pytest.mark.anyio
async def test_claim_backfills_history(ledger):
    db, session = ledger
    db.add(Customer(id=55, name='百年羚'))
    db.commit()
    pages = {2: [row(3, order_staff_name='', buyer_id='888', io_date='2026-12-07 10:00:00'),
                 row(5, order_staff_name='', buyer_id='888', io_date='2026-12-08 11:00:00')], 0: []}
    await svc.run_sync(session, reader=reader_factory(pages), now=NOW)
    target = db.scalar(select(JstShipment).where(JstShipment.io_id == 5))
    result = await svc.claim_shipment(session, shipment_id=target.id, customer_id=55,
                                      sales_owner_id=None, operator_id=None)
    assert result['backfilled'] == 1
    old = db.scalar(select(JstShipment).where(JstShipment.io_id == 3))
    assert old.customer_id == 55 and old.attribution_status == ATTR_AUTO


@pytest.mark.anyio
async def test_api_permissions_and_claim(ledger):
    db, session = ledger
    db.add(Customer(id=55, name='百年羚'))
    db.commit()
    pages = {2: [row(3, order_staff_name='', buyer_id='888')], 0: []}
    await svc.run_sync(session, reader=reader_factory(pages), now=NOW)
    target = db.scalar(select(JstShipment).where(JstShipment.io_id == 3))
    from app.modules.shipment.router import router
    app = FastAPI(default_response_class=DecimalJSONResponse)
    app.include_router(router)
    register_exception_handlers(app)
    app.dependency_overrides[get_db] = lambda: session

    def permissions(*values):
        app.dependency_overrides[get_current_user] = lambda: make_user(101, permissions=values)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        permissions()
        assert (await client.get('/shipments')).status_code == 403
        permissions('order:view')
        listing = (await client.get('/shipments?attribution=unattributed')).json()['data']
        assert listing['total'] == 1
        assert (await client.post(f'/shipments/{target.id}/claim',
                                  json={'customer_id': 55})).status_code == 403
        permissions('order:view', 'customer:update')
        claimed = await client.post(f'/shipments/{target.id}/claim', json={'customer_id': 55})
        assert claimed.status_code == 200
        assert claimed.json()['data']['backfilled'] == 0


@pytest.mark.anyio
async def test_list_date_to_includes_whole_day(ledger):
    """纯日期截止含当天整日：白天出库的单不能被 <= 当天0点 漏掉（点人看单空表回归）。"""
    db, session = ledger
    pages = {2: [row(3, order_staff_name='', buyer_id='888', io_date='2026-12-08 11:00:00'),
                 row(4, order_staff_name='', buyer_id='888', io_date='2026-12-08 12:00:00',
                     status='Cancelled')], 0: []}
    await svc.run_sync(session, reader=reader_factory(pages), now=NOW)
    from app.modules.shipment.router import router
    app = FastAPI(default_response_class=DecimalJSONResponse)
    app.include_router(router)
    register_exception_handlers(app)
    app.dependency_overrides[get_db] = lambda: session
    app.dependency_overrides[get_current_user] = lambda: make_user(101, permissions=('order:view',))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        same_day = (await client.get('/shipments?date_from=2026-12-08&date_to=2026-12-08')).json()['data']
        # 2026-12-09 主人拍板「作废的不算」：默认排除作废单，列表与 chips 同口径
        assert same_day['total'] == 1
        with_void = (await client.get(
            '/shipments?date_from=2026-12-08&date_to=2026-12-08&exclude_voided=false')).json()['data']
        assert with_void['total'] == 2
        assert (await client.get('/shipments?date_from=2026-12-08&date_to=2026-12-08&exclude_voided=true')).json()['data']['total'] == 1
        stats = (await client.get('/shipments/sync-status')).json()['data']
        assert stats['voided'] == 1
        assert sum(stats['counts']['amount'].values()) == 1
        next_day = (await client.get('/shipments?date_from=2026-12-09&date_to=2026-12-09')).json()['data']
        assert next_day['total'] == 0

@pytest.mark.anyio
async def test_sales_dictionary_priority_and_pending_queue(ledger):
    db, session = ledger
    db.add(User(id=7, username='qq', name='刘倩倩', password_hash='x'))
    db.add(User(id=9, username='sally', name='刘帅帅', password_hash='x'))
    db.commit()
    # 人工指过的映射优先于花名册认亲：单上写"倩倩主管号"也归到指的人
    await svc.register_sales_link(session, '倩倩主管号', 9, source='manual', operator_id=9)
    await session.commit()
    pages = {2: [row(1, order_staff_name='倩倩主管号'),
                 row(2, order_staff_name='王五（陌生名字）')], 0: []}
    await svc.run_sync(session, reader=reader_factory(pages), now=NOW)
    first = db.scalar(select(JstShipment).where(JstShipment.io_id == 1))
    assert first.sales_owner_id == 9
    # 认不出的名字进待确认队列，不猜
    pending = db.scalar(select(JstSalesLink).where(JstSalesLink.jst_name == '王五（陌生名字）'))
    assert pending is not None and pending.user_id is None
    second = db.scalar(select(JstShipment).where(JstShipment.io_id == 2))
    assert second.sales_owner_id is None
    # 自动认亲成功会登记字典，下次直接走字典
    pages = {2: [row(3, order_staff_name='刘倩倩（倩倩）')], 0: []}
    await svc.run_sync(session, reader=reader_factory(pages), now=NOW)
    auto = db.scalar(select(JstSalesLink).where(JstSalesLink.jst_name == '刘倩倩（倩倩）'))
    assert auto is not None and auto.user_id == 7 and auto.source == 'auto'


@pytest.mark.anyio
async def test_confirm_sales_link_backfills_history(ledger):
    db, session = ledger
    db.add(User(id=9, username='sally', name='刘帅帅', password_hash='x'))
    db.commit()
    pages = {2: [row(1, order_staff_name='阿福（木棉）'), row(2, order_staff_name='阿福（木棉）')], 0: []}
    await svc.run_sync(session, reader=reader_factory(pages), now=NOW)
    result = await svc.confirm_sales_link(session, jst_name='阿福（木棉）', user_id=9, operator_id=9)
    assert result['backfilled'] == 2
    await session.commit()
    for io_id in (1, 2):
        assert db.scalar(select(JstShipment).where(JstShipment.io_id == io_id)).sales_owner_id == 9
    # 人工确认后再同步：字典优先，且自动认亲不改判人工映射
    pages = {2: [row(3, order_staff_name='阿福（木棉）')], 0: []}
    await svc.run_sync(session, reader=reader_factory(pages), now=NOW)
    link = db.scalar(select(JstSalesLink).where(JstSalesLink.jst_name == '阿福（木棉）'))
    assert link.source == 'manual' and link.user_id == 9
    assert db.scalar(select(JstShipment).where(JstShipment.io_id == 3)).sales_owner_id == 9


@pytest.mark.anyio
async def test_buyer_link_confirm_backfills_history(ledger):
    """2026-12-09 真实验收抓到：挂买家对照后历史未归属单必须回填，认领过的不动。"""
    db, session = ledger
    db.add(Customer(id=55, name='百年羚'))
    db.add(Customer(id=56, name='别的客户'))
    db.commit()
    pages = {2: [row(3, order_staff_name='', buyer_id='888', io_date='2026-12-07 10:00:00'),
                 row(5, order_staff_name='', buyer_id='888', io_date='2026-12-08 11:00:00'),
                 row(7, order_staff_name='', buyer_id='999')], 0: []}
    await svc.run_sync(session, reader=reader_factory(pages), now=NOW)
    claimed = db.scalar(select(JstShipment).where(JstShipment.io_id == 7))
    await svc.claim_shipment(session, shipment_id=claimed.id, customer_id=56,
                             sales_owner_id=None, operator_id=None)
    await svc.upsert_buyer_link(session, shop_id='1001', buyer_id='888',
                                customer_id=55, buyer_name='百年羚', operator_id=None)
    await session.commit()
    for io_id in (3, 5):
        r = db.scalar(select(JstShipment).where(JstShipment.io_id == io_id))
        assert r.customer_id == 55 and r.attribution_status == ATTR_AUTO
        assert r.attribution_basis == 'buyer_link'
    still = db.scalar(select(JstShipment).where(JstShipment.io_id == 7))
    assert still.customer_id == 56 and still.attribution_status == ATTR_CLAIMED


@pytest.mark.anyio
async def test_claim_backfill_respects_selected_ids(ledger):
    """认领只回填勾中的同买家单，没勾的原样不动（2026-12-11 主人要求可控）。"""
    db, session = ledger
    db.add(Customer(id=55, name='汇馨'))
    db.commit()
    pages = {2: [row(3, order_staff_name='', buyer_id='888', io_date='2026-12-07 10:00:00'),
                 row(5, order_staff_name='', buyer_id='888', io_date='2026-12-08 11:00:00'),
                 row(7, order_staff_name='', buyer_id='888', io_date='2026-12-09 11:00:00')], 0: []}
    await svc.run_sync(session, reader=reader_factory(pages), now=NOW)
    ids = {r.io_id: r.id for r in db.scalars(select(JstShipment)).all()}
    await svc.claim_shipment(session, shipment_id=ids[5], customer_id=55, sales_owner_id=None,
                             operator_id=None, backfill_ids=[ids[7]])
    await session.commit()
    assert db.scalar(select(JstShipment).where(JstShipment.io_id == 5)).customer_id == 55
    assert db.scalar(select(JstShipment).where(JstShipment.io_id == 7)).customer_id == 55
    assert db.scalar(select(JstShipment).where(JstShipment.io_id == 3)).customer_id is None


@pytest.mark.anyio
async def test_buyer_link_is_global_across_shops(ledger):
    """买家号是聚水潭全局档案：一家店确认过，另一家店的新单和历史单都自动挂（2026-12-11 主人拍板）。"""
    db, session = ledger
    db.add(Customer(id=55, name='汇馨'))
    db.add(JstBuyerLink(shop_id='1001', buyer_id='888', customer_id=55))
    db.commit()
    pages = {2: [row(3, order_staff_name='', buyer_id='888', io_date='2026-12-07 10:00:00'),
                 row(5, order_staff_name='', buyer_id='888', shop_id='2002',
                     shop_name='线下批发二号店', io_date='2026-12-08 11:00:00')], 0: []}
    await svc.run_sync(session, reader=reader_factory(pages), now=NOW)
    for io_id in (3, 5):
        r = db.scalar(select(JstShipment).where(JstShipment.io_id == io_id))
        assert r.customer_id == 55 and r.attribution_status == ATTR_AUTO
        assert r.attribution_basis == 'buyer_link'


@pytest.mark.anyio
async def test_drp_link_confirm_backfills_history(ledger):
    db, session = ledger
    db.add(Customer(id=55, name='飞扬'))
    db.commit()
    pages = {2: [row(3, order_staff_name='', buyer_id='', drp_co_id_from='4269966',
                     order_type='普通订单,供销Plus', io_date='2026-12-07 10:00:00'),
                 row(5, order_staff_name='', buyer_id='', drp_co_id_from='4269966',
                     order_type='普通订单,供销Plus')], 0: []}
    await svc.run_sync(session, reader=reader_factory(pages), now=NOW)
    await svc.upsert_drp_link(session, drp_co_id='4269966', customer_id=55,
                              drp_name='飞扬', operator_id=None)
    await session.commit()
    for io_id in (3, 5):
        r = db.scalar(select(JstShipment).where(JstShipment.io_id == io_id))
        assert r.customer_id == 55 and r.attribution_basis == 'drp_link'


def _link_order(db, *, sales_owner_id=9, jst_o_id='7155032'):
    from decimal import Decimal
    from app.modules.order.model import SalesOrder
    db.add(Customer(id=55, name='百年羚'))
    db.add(User(id=9, username='sally', name='刘帅帅', password_hash='x'))
    db.add(SalesOrder(id=77, order_no='HT-1', customer_id=55, owner_id=sales_owner_id,
                      sales_owner_id=sales_owner_id, jst_o_id=jst_o_id,
                      total_amount=Decimal('0'), currency='CNY', status='pending'))
    db.commit()


@pytest.mark.anyio
async def test_legacy_order_cannot_assign_new_shipment(ledger):
    """旧单可追溯，不参与新单客户及人员归属。"""
    db, session = ledger
    _link_order(db)
    pages = {2: [row(1, order_staff_name='', o_id=7155032, buyer_id='888')], 0: []}
    await svc.run_sync(session, reader=reader_factory(pages), now=NOW)
    r = db.scalar(select(JstShipment).where(JstShipment.io_id == 1))
    assert r.customer_id is None and r.sales_owner_id is None
    assert r.attribution_basis is None and r.attribution_status == ATTR_UNATTRIBUTED
    items = await svc.list_shipments_of_order(session, 77)
    assert len(items) == 1 and items[0]['crm_order_no'] == 'HT-1'


@pytest.mark.anyio
async def test_order_link_never_overrides_written_staff(ledger):
    """面单写了业务员就仍信面单/字典：认得归认得的人，认不出排队，不被订单改判。"""
    db, session = ledger
    _link_order(db)
    db.add(User(id=7, username='qq', name='刘倩倩', password_hash='x'))
    db.commit()
    pages = {2: [row(2, order_staff_name='刘倩倩（倩倩）', o_id=7155032),
                 row(3, order_staff_name='王五（陌生）', o_id=7155032)], 0: []}
    await svc.run_sync(session, reader=reader_factory(pages), now=NOW)
    assert db.scalar(select(JstShipment).where(JstShipment.io_id == 2)).sales_owner_id == 7
    assert db.scalar(select(JstShipment).where(JstShipment.io_id == 3)).sales_owner_id is None


@pytest.mark.anyio
async def test_claimed_survives_order_link_resync(ledger):
    db, session = ledger
    _link_order(db)
    db.add(Customer(id=56, name='别的客户'))
    db.commit()
    pages = {2: [row(4, order_staff_name='', o_id=7155032)], 0: []}
    await svc.run_sync(session, reader=reader_factory(pages), now=NOW)
    r = db.scalar(select(JstShipment).where(JstShipment.io_id == 4))
    r.customer_id, r.sales_owner_id = 55, 9
    r.attribution_status, r.attribution_basis = ATTR_AUTO, 'order_link'
    db.commit()
    await svc.run_sync(session, reader=reader_factory(pages), now=NOW)
    assert (r.customer_id, r.sales_owner_id) == (55, 9)
    from app.core.errors import AppError
    with pytest.raises(AppError, match='已有客户'):
        await svc.claim_shipment(session, shipment_id=r.id, customer_id=56,
                                 sales_owner_id=None, operator_id=None)
    assert r.customer_id == 55
    user = make_user(5, permissions={'customer:assign'}, roles=('admin',), data_scope='all')
    await svc.rebind_customer(session, shipment_id=r.id, customer_id=56, user=user)
    await svc.run_sync(session, reader=reader_factory(pages), now=NOW)
    again = db.scalar(select(JstShipment).where(JstShipment.io_id == 4))
    assert again.attribution_status == ATTR_CLAIMED and again.customer_id == 56


@pytest.mark.anyio
async def test_filters_facets_and_export(ledger):
    """筛选行（店铺/类型）＋facets 选项源＋CSV 导出（带 BOM、跟筛选走）。"""
    db, session = ledger
    pages = {2: [row(1, shop_id='1001', shop_name='线下批发', order_type='普通订单'),
                 row(2, shop_id='2002', shop_name='百年正和', order_type='供销Plus',
                     pay_amount=None,
                     items=[{'ioi_id': 21, 'sku_id': 'SKU-1', 'name': '桶',
                             'qty': '2', 'sale_price': None, 'sale_amount': None}])], 0: []}
    await svc.run_sync(session, reader=reader_factory(pages), now=NOW)
    from app.modules.shipment.router import router
    app = FastAPI(default_response_class=DecimalJSONResponse)
    app.include_router(router)
    register_exception_handlers(app)
    app.dependency_overrides[get_db] = lambda: session
    app.dependency_overrides[get_current_user] = lambda: make_user(101, permissions=('order:view',))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        by_type = (await client.get('/shipments?order_type=供销Plus')).json()['data']
        assert by_type['total'] == 1 and by_type['items'][0]['io_id'] == 2
        by_shop = (await client.get('/shipments?shop_id=2002')).json()['data']
        assert by_shop['total'] == 1
        facets = (await client.get('/shipments/facets')).json()['data']
        assert {s['shop_id'] for s in facets['shops']} == {'1001', '2002'}
        assert {t['value'] for t in facets['order_types']} == {'普通订单', '供销Plus'}
        resp = await client.get('/shipments/export')
        assert resp.status_code == 200
        assert resp.text.startswith('﻿') and '出库单号' in resp.text
        assert resp.headers['x-total-count'] == '2'
        only_no_price = await client.get('/shipments/export?amount_status=no_price')
        lines = [ln for ln in only_no_price.text.splitlines() if ln.strip()]
        assert len(lines) == 2 and '无' in lines[1] and '2' in lines[1]


@pytest.mark.anyio
async def test_drill_payload_items_value_and_paging(ledger):
    """看单三件事（2026-12-10）：哪张单逐张列全、发了什么、算了多少钱。

    货值＝明细金额合计（与榜同口径），应付另列；作废单不出现在看单里；
    page_size 分页兜住「一天超过 100 张」，不再截断。
    """
    db, session = ledger
    big = row(1, pay_amount='230', items=[
        {'ioi_id': 11, 'sku_id': 'SKU-1', 'name': '白色T恤', 'qty': '2', 'sale_price': '50', 'sale_amount': '100'},
        {'ioi_id': 12, 'sku_id': 'SKU-2', 'name': '黑裤', 'qty': '1', 'sale_price': '80', 'sale_amount': '80'},
        {'ioi_id': 13, 'sku_id': 'SKU-3', 'name': '帽子', 'qty': '3', 'sale_price': '10', 'sale_amount': '30'},
        {'ioi_id': 14, 'sku_id': 'SKU-4', 'name': '袜子', 'qty': '5', 'sale_price': '4', 'sale_amount': '20'},
    ])
    voided = row(2, status='Delete')
    second = row(3, pay_amount='100')
    pages = {2: [big, voided, second], 0: []}
    await svc.run_sync(session, reader=reader_factory(pages), now=NOW)

    from app.modules.shipment.router import router
    app = FastAPI(default_response_class=DecimalJSONResponse)
    app.include_router(router)
    register_exception_handlers(app)
    app.dependency_overrides[get_db] = lambda: session
    app.dependency_overrides[get_current_user] = lambda: make_user(101, permissions=('order:view',))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        data = (await client.get('/shipments?date_from=2026-12-08&date_to=2026-12-08&page_size=20')).json()['data']
        assert data['total'] == 2                                  # 作废单不算
        first = next(i for i in data['items'] if i['io_id'] == 1)
        assert first['goods_amount'] == '230.00'
        assert Decimal(str(first['pay_amount'])) == Decimal('230')  # 应付另列，与货值分开
        assert first['items_count'] == 4 and float(first['qty_total']) == 11
        assert first['items_brief'].startswith('白色T恤×2、黑裤×1、帽子×3')
        assert first['items_brief'].endswith('等4项') and len(first['items']) == 4
        # 分页：每页 1 张也能翻到第二张，不会只给前 N 张就没了
        page1 = (await client.get('/shipments?date_from=2026-12-08&date_to=2026-12-08&page=1&page_size=1')).json()['data']
        page2 = (await client.get('/shipments?date_from=2026-12-08&date_to=2026-12-08&page=2&page_size=1')).json()['data']
        assert page1['total'] == page2['total'] == 2
        assert page1['items'][0]['io_id'] != page2['items'][0]['io_id']
        # 单张详情同样带明细与货值
        detail = (await client.get(f"/shipments/{first['id']}")).json()['data']
        assert len(detail['items']) == 4 and detail['items_count'] == 4


@pytest.mark.anyio
async def test_claim_backfill_skips_voided(ledger):
    """作废单不参与「同买家历史单」回填：拿被撤的旧单去挂客户是脏的。"""
    db, session = ledger
    db.add(Customer(id=55, name='百年羚'))
    db.commit()
    pages = {2: [row(3, order_staff_name='', buyer_id='888', status='Delete',
                     io_date='2026-12-07 10:00:00'),
                 row(5, order_staff_name='', buyer_id='888', io_date='2026-12-08 11:00:00')], 0: []}
    await svc.run_sync(session, reader=reader_factory(pages), now=NOW)
    target = db.scalar(select(JstShipment).where(JstShipment.io_id == 5))
    result = await svc.claim_shipment(session, shipment_id=target.id, customer_id=55,
                                      sales_owner_id=None, operator_id=None)
    assert result['backfilled'] == 0
    voided = db.scalar(select(JstShipment).where(JstShipment.io_id == 3))
    assert voided.customer_id is None and voided.attribution_status == ATTR_UNATTRIBUTED


@pytest.fixture
def board_ledger(ledger):
    from app.modules.order.jst_order_store import JstOrder
    from app.modules.integration.model import ExternalRecord
    for model in (JstOrder, ExternalRecord):
        model.__table__.create(ledger[0].get_bind(), checkfirst=True)
    return ledger


@pytest.mark.anyio
async def test_unattributed_bucket_matches_drill(board_ledger):
    """榜「未归属」桶＝没有业务员；看单必须同口径，不能把「客户挂了但业务员空」算成另一个数。"""
    db, session = board_ledger
    db.add(Customer(id=55, name='百年羚'))
    db.commit()
    pages = {2: [
        row(1, order_staff_name='', buyer_id='888'),                      # 无业务员、无客户
        row(2, order_staff_name='', buyer_id='999'),                      # 下面手工挂客户，业务员仍空
        row(3, order_staff_name='刘倩倩（主管号）'),                        # 有业务员（员工表里没有 → 也空）
    ], 0: []}
    await svc.run_sync(session, reader=reader_factory(pages), now=NOW)
    linked = db.scalar(select(JstShipment).where(JstShipment.io_id == 2))
    linked.customer_id = 55
    linked.attribution_status = ATTR_AUTO
    db.commit()

    from app.modules.shipment.router import router
    app = FastAPI(default_response_class=DecimalJSONResponse)
    app.include_router(router)
    register_exception_handlers(app)
    app.dependency_overrides[get_db] = lambda: session
    app.dependency_overrides[get_current_user] = lambda: make_user(101, permissions=('order:view',), data_scope='all')
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        board = (await client.get('/shipments/daily-board?date=2026-12-08')).json()['data']
        bucket = next(i for i in board['items'] if i['owner_key'] == 'unassigned')
        drill = (await client.get(
            '/shipments/board-details?day=2026-12-08&view=count&entry=unassigned&supply_only=false')).json()['data']
        assert drill['total'] == bucket['shipment_count'] == 2
        assert {row['io_id'] for row in drill['items']} == {1, 2}
        # 按归属状态筛是另一个口径（客户挂了但业务员空的那张不算），别混淆
        by_status = (await client.get(
            '/shipments?date_from=2026-12-08&date_to=2026-12-08&attribution=unattributed&page_size=20')).json()['data']
        assert by_status['total'] == 2


@pytest.mark.anyio
async def test_unknown_distributor_bucket_drill_by_none_key(board_ledger):
    """「未知分销商」桶下钻（2026-12-12）：编号为空的单单独成桶，编码 __none__ 可查。

    历史实现把显示名「未知分销商」当编号回传，后端按等值查恒为 0 行，那颗 chip 点进去是空的。
    """
    db, session = board_ledger
    pages = {2: [
        row(1, order_type='普通订单,供销Plus', drp_co_id_from='1001'),
        row(2, order_type='普通订单,供销Plus', drp_co_id_from=None),
        row(3, order_type='普通订单,供销Plus', drp_co_id_from='   '),
    ], 0: []}
    await svc.run_sync(session, reader=reader_factory(pages), now=NOW)

    current = make_user(101, permissions=('order:view', 'customer:view'), data_scope='all')
    drill = await svc.board_shipments(
        session, user=current, start=datetime(2026, 12, 8), view='customers', entry='unassigned',
        supply_only=True, page=1, drp_co_id=svc.DRP_NONE_KEY,
    )
    groups = {g['drp_co_id']: g for g in drill['distributors']}
    assert set(groups) == {'1001', svc.DRP_NONE_KEY}
    assert groups[svc.DRP_NONE_KEY]['shipment_count'] == drill['total'] == 2
    assert groups[svc.DRP_NONE_KEY]['name'] == '未知分销商'
    assert {i['drp_co_id_from'] for i in drill['items']} == {None}


@pytest.mark.anyio
async def test_customer_filter_and_goods_total(ledger):
    """客户档案「出货」页签（2026-12-10）：按客户取数，货值合计＝该客户已核单的明细金额之和。

    三条口径都要对上：
    ① 合计走"筛选结果 join 明细"的聚合，不能拿当前页 20 张相加；
    ② 作废单既不进列表、也不进合计（与台账同口径）；
    ③ 未核价的单（源单没带金额）照常列出来，但**不算进合计**——否则表里那几行显示
       「— 无价」、合计却把它们算了，数字和明细对不上。
    """
    db, session = ledger
    db.add(Customer(id=55, name='百年羚'))
    db.add(Customer(id=56, name='别家'))
    db.commit()
    pages = {2: [
        row(1, buyer_id='888', pay_amount='120', items=[
            {'ioi_id': 11, 'sku_id': 'SKU-1', 'name': '白色T恤', 'qty': '2', 'sale_price': '50', 'sale_amount': '100'},
            {'ioi_id': 12, 'sku_id': 'SKU-2', 'name': '黑裤', 'qty': '1', 'sale_price': '20', 'sale_amount': '20'},
        ]),
        row(2, buyer_id='888', pay_amount='7.5', items=[
            {'ioi_id': 21, 'sku_id': 'SKU-3', 'name': '帽子', 'qty': '1', 'sale_price': '7.5', 'sale_amount': '7.5'},
        ]),
        row(3, buyer_id='999', pay_amount='999', items=[
            {'ioi_id': 31, 'sku_id': 'SKU-4', 'name': '别人的货', 'qty': '1', 'sale_price': '999', 'sale_amount': '999'},
        ]),
        row(4, buyer_id='888', status='Delete', pay_amount='500', items=[
            {'ioi_id': 41, 'sku_id': 'SKU-5', 'name': '作废的货', 'qty': '1', 'sale_price': '500', 'sale_amount': '500'},
        ]),
        # 源单没带金额（no_price）：要出现在列表里，但不能进合计
        row(5, buyer_id='888', pay_amount='0', items=[
            {'ioi_id': 51, 'sku_id': 'SKU-6', 'name': '没报价的货', 'qty': '1', 'sale_price': None, 'sale_amount': None},
        ]),
    ], 0: []}
    await svc.run_sync(session, reader=reader_factory(pages), now=NOW)
    for io_id in (1, 2, 4, 5):
        linked = db.scalar(select(JstShipment).where(JstShipment.io_id == io_id))
        linked.customer_id = 55
        linked.attribution_status = ATTR_AUTO
    db.commit()

    from app.modules.shipment.router import router
    app = FastAPI(default_response_class=DecimalJSONResponse)
    app.include_router(router)
    register_exception_handlers(app)
    app.dependency_overrides[get_db] = lambda: session
    app.dependency_overrides[get_current_user] = lambda: make_user(101, permissions=('order:view',))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        data = (await client.get('/shipments?customer_id=55&page_size=20')).json()['data']
        assert data['total'] == 3                                   # 作废单不算、别家的单不算
        assert {i['io_id'] for i in data['items']} == {1, 2, 5}
        # 100 + 20 + 7.5；作废那张 500、未核价那张都不进合计
        assert Decimal(str(data['goods_amount_total'])) == Decimal('127.50')
        no_price_row = next(i for i in data['items'] if i['io_id'] == 5)
        assert no_price_row['amount_status'] != 'verified' and no_price_row['goods_amount'] is None
        # 每页 1 张时合计仍是全量，不是当前页
        paged = (await client.get('/shipments?customer_id=55&page=2&page_size=1')).json()['data']
        assert paged['total'] == 3 and Decimal(str(paged['goods_amount_total'])) == Decimal('127.50')


@pytest.mark.anyio
async def test_customer_view_detail_includes_wait_confirm(board_ledger):
    """客户视图明细要跟榜上的客户汇总同口径：待确认（WaitConfirm）也进清单、也能算张数。

    2026-12-11 主人口径：待确认的单允许先挂客户，后面真作废再从客户侧取消；
    此前明细侧滑写死 status='Confirmed'，导致榜上 108 张、点开只有 13 张（线下）。
    """
    db, session = board_ledger
    pages = {2: [
        row(11, status='Confirmed', pay_amount='100'),
        row(12, status='WaitConfirm', pay_amount='50'),
        row(13, status='Delete', pay_amount='20'),
    ], 0: []}
    await svc.run_sync(session, reader=reader_factory(pages), now=NOW)

    from app.modules.shipment.router import router
    app = FastAPI(default_response_class=DecimalJSONResponse)
    app.include_router(router)
    register_exception_handlers(app)
    app.dependency_overrides[get_db] = lambda: session
    app.dependency_overrides[get_current_user] = lambda: make_user(
        101, permissions=('order:view', 'customer:view'), data_scope='all')
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        board = (await client.get(
            '/shipments/daily-board?date=2026-12-08&include_rankings=true')).json()['data']
        bucket = next(i for i in board['rankings']['customers']['offline'] if i['customer_id'] is None)
        assert bucket['shipment_count'] == 2                          # 已确认 + 待确认，作废不算
        drill = (await client.get(
            '/shipments/board-details?day=2026-12-08&view=customers&entry=unassigned&supply_only=false',
        )).json()['data']
        assert drill['total'] == bucket['shipment_count'] == 2
        assert {i['io_id'] for i in drill['items']} == {11, 12}


@pytest.mark.anyio
async def test_claim_supply_links_distributor_first(ledger):
    """供销单按分销商建对照（主人 2026-12-11 口径）：钱是分销商付的，客户就是分销商。

    一张供销单同时有终端买家号（buyer_id）和分销商编号（drp_co_id_from）。
    以前先按买家号建对照，290 张单要认 290 次，同分销商的下一张也不会自动挂。
    """
    db, session = ledger
    db.add(Customer(id=56, name='燕知洲'))
    db.commit()
    pages = {2: [
        row(21, shop_name='淘宝天猫-每时美家', order_type='普通订单,供销Plus',
            drp_co_id_from='DRP-A', buyer_id='B-1', order_staff_name=''),
        row(22, shop_name='抖音小店', order_type='普通订单,供销Plus',
            drp_co_id_from='DRP-A', buyer_id='B-2', order_staff_name=''),
        # 带业务员名字、但客户还空着的同分销商单：状态会被标成自动归属，
        # 回填不能只看「状态=未归属」，否则这类单永远补不上客户
        row(24, shop_name='拼多多-991344087', order_type='普通订单,供销Plus',
            drp_co_id_from='DRP-A', buyer_id='B-4', order_staff_name='李佳雯（佳雯）'),
    ], 0: []}
    await svc.run_sync(session, reader=reader_factory(pages), now=NOW)
    target = db.scalar(select(JstShipment).where(JstShipment.io_id == 21))
    result = await svc.claim_shipment(session, shipment_id=target.id, customer_id=56,
                                      sales_owner_id=None, operator_id=None)
    # 同分销商的另一张（不同终端买家、不同店铺）一起回填
    assert result['backfilled'] == 2
    other = db.scalar(select(JstShipment).where(JstShipment.io_id == 22))
    assert other.customer_id == 56 and other.attribution_basis == 'drp_link'
    staffed = db.scalar(select(JstShipment).where(JstShipment.io_id == 24))
    assert staffed.customer_id == 56 and staffed.attribution_basis == 'drp_link'
    link = db.scalar(select(JstDrpLink).where(JstDrpLink.drp_co_id == 'DRP-A'))
    assert link and link.customer_id == 56
    # 不能把终端买家建成客户对照
    assert db.scalar(select(JstBuyerLink).where(JstBuyerLink.buyer_id == 'B-1')) is None
    # 之后同分销商的新单（又一个新买家）自动挂
    pages[2] = pages[2] + [
        row(23, shop_name='拼多多-505785158', order_type='普通订单,供销Plus',
            drp_co_id_from='DRP-A', buyer_id='B-3', order_staff_name=''),
    ]
    await svc.run_sync(session, reader=reader_factory(pages), now=NOW)
    new = db.scalar(select(JstShipment).where(JstShipment.io_id == 23))
    assert new.customer_id == 56 and new.attribution_basis == 'drp_link'


@pytest.mark.anyio
async def test_drp_partner_sync_is_idempotent(ledger):
    """分销商档案同步：按 drp_co_id 幂等 upsert，重复跑不产生重复行。"""
    db, session = ledger

    async def fake_reader():
        return [
            {'drp_co_id': '14795775', 'name': '每时美家奇门分销', 'salesman': '张晟源（阿福）', 'status': '启用'},
            {'drp_co_id': '16211149', 'name': '创易家-天初', 'salesman': '张晟源（阿福）', 'status': '启用'},
            {'drp_co_id': '', 'name': '缺编号脏数据'},
        ]

    first = await svc.sync_drp_partners(session, reader=fake_reader)
    assert first == {'fetched': 3, 'inserted': 2, 'updated': 0, 'skipped': 1}
    second = await svc.sync_drp_partners(session, reader=fake_reader)
    assert second == {'fetched': 3, 'inserted': 0, 'updated': 2, 'skipped': 1}
    assert len(db.scalars(select(JstDrpPartner)).all()) == 2


@pytest.mark.anyio
async def test_supply_staff_falls_back_to_drp_partner(ledger):
    """供销单面单没业务员时，按分销商档案的负责业务员补；线下单不兜。"""
    db, session = ledger
    db.add(JstDrpPartner(drp_co_id='DRP-X', name='每时美家奇门分销', salesman='张晟源（阿福）'))
    db.commit()

    supply, _ = await svc.upsert_shipment(session, row(
        31, shop_name='天猫-每时美家', order_type='普通订单,供销Plus',
        drp_co_id_from='DRP-X', order_staff_name='',
    ), now=NOW)
    assert supply.sales_staff_name == '张晟源（阿福）'

    offline, _ = await svc.upsert_shipment(session, row(
        32, shop_name='线下批发', order_type='普通订单',
        drp_co_id_from='DRP-X', order_staff_name='',
    ), now=NOW)
    assert offline.sales_staff_name is None

    written, _ = await svc.upsert_shipment(session, row(
        33, shop_name='天猫-每时美家', order_type='普通订单,供销Plus',
        drp_co_id_from='DRP-X', order_staff_name='刘倩倩（倩倩）',
    ), now=NOW)
    assert written.sales_staff_name == '刘倩倩（倩倩）'


@pytest.mark.anyio
async def test_supply_candidates_include_owned_but_customerless(ledger):
    """供销待归属单普遍带着业务员，候选也要列出来。

    2026-12-12 抓到的真 bug：候选按「业务员空」筛，而 12-10 的 274 张、12-11 的 273 张
    供销单全部有业务员，候选恒为空；前端因此传 backfill_ids=[]（一张都不回填），
    批量认领永远只清眼前一张。
    """
    db, session = ledger
    db.add(Customer(id=55, name='每时美家'))
    db.add(User(id=9, username='sally', name='刘帅帅', password_hash='x'))
    db.commit()
    supply = dict(order_type='普通订单,供销Plus', drp_co_id_from='DRP-1',
                  order_staff_name='刘帅帅（sally）')
    pages = {2: [
        row(1, shop_id='2001', shop_name='抖店', buyer_id='101', **supply),
        # 同分销商、不同店铺、不同终端买家：按分销商成批认领要能一起带回来
        row(2, shop_id='2002', shop_name='天猫', buyer_id='202', **supply),
    ], 0: []}
    await svc.run_sync(session, reader=reader_factory(pages), now=NOW)
    first = db.scalar(select(JstShipment).where(JstShipment.io_id == 1))
    assert first.sales_owner_id == 9 and first.customer_id is None

    candidates = await svc.related_unattributed(session, shipment_id=first.id, supply_only=True)
    assert candidates['scope'] == 'drp'
    assert [item['io_id'] for item in candidates['items']] == [2]

    # backfill_ids 不传＝默认全量回填：认一次，另一张跨店铺的单一起挂上
    result = await svc.claim_shipment(session, shipment_id=first.id, customer_id=55,
                                      sales_owner_id=9, operator_id=9)
    assert result['backfilled'] == 1
    second = db.scalar(select(JstShipment).where(JstShipment.io_id == 2))
    assert second.customer_id == 55 and second.attribution_basis == 'drp_link'


@pytest.mark.anyio
async def test_rebind_supply_shipment_moves_drp_link(ledger):
    """改挂供销单必须动分销商对照，不能去改一条不存在的买家对照。

    原来 rebind_customer 先看 buyer_id，供销单都有买家号，于是永远改错本子，
    分销商对照仍指向老客户，下次同步又把这单挂回去（2026-12-12 修）。
    """
    db, session = ledger
    db.add_all([Customer(id=55, name='老客户'), Customer(id=56, name='新客户')])
    db.add(JstDrpLink(drp_co_id='DRP-1', customer_id=55))
    db.commit()
    pages = {2: [row(1, shop_id='2001', shop_name='抖店', order_type='普通订单,供销Plus',
                     drp_co_id_from='DRP-1', buyer_id='101', order_staff_name='')], 0: []}
    await svc.run_sync(session, reader=reader_factory(pages), now=NOW)
    target = db.scalar(select(JstShipment).where(JstShipment.io_id == 1))
    # 同步时已按分销商对照自动挂上老客户
    assert target.customer_id == 55

    user = make_user(5, permissions={'customer:assign'}, roles=('admin',), data_scope='all')
    await svc.rebind_customer(session, shipment_id=target.id, customer_id=56, user=user)
    assert db.scalar(select(JstShipment).where(JstShipment.io_id == 1)).customer_id == 56
    link = db.scalar(select(JstDrpLink).where(JstDrpLink.drp_co_id == 'DRP-1'))
    assert link.customer_id == 56


@pytest.mark.anyio
@pytest.mark.parametrize('mode', ['claim', 'mapping'])
async def test_distributor_is_not_terminal_buyer(ledger, mode):
    db, session = ledger
    db.add_all([Customer(id=55, name='普通客户'), Customer(id=56, name='分销客户')])
    db.commit()
    supply = dict(order_type='普通订单,供销Plus', drp_co_id_from='D1')
    direct, _ = await svc.upsert_shipment(session, row(1), now=NOW)
    old, _ = await svc.upsert_shipment(session, row(2, **supply), now=NOW)
    candidates = await svc.related_unattributed(session, shipment_id=direct.id)
    if mode == 'claim':
        await svc.claim_shipment(session, shipment_id=direct.id, customer_id=55,
                                 sales_owner_id=None, operator_id=None)
    else:
        await svc.upsert_buyer_link(session, shop_id='1001', buyer_id='1346530',
                                    customer_id=55, buyer_name=None, operator_id=None)
    new, _ = await svc.upsert_shipment(session, row(3, **supply), now=NOW)
    assert (old.customer_id, new.customer_id, candidates['total']) == (None, None, 0)
    await svc.claim_shipment(session, shipment_id=old.id, customer_id=56,
                             sales_owner_id=None, operator_id=None)
    assert new.customer_id == 56
    for i, data, expected in [(4, {}, 55), (5, supply, 56), (6, dict(supply, drp_co_id_from='D2'), None)]:
        result, _ = await svc.upsert_shipment(session, row(i, **data), now=NOW)
        assert result.customer_id == expected


@pytest.mark.anyio
async def test_customer_claim_preview_and_confirmation(ledger):
    from app.modules.shipment.router import router
    db, session = ledger
    db.add_all([Customer(id=55, name='本次客户'), Customer(id=56, name='原客户')])
    db.commit()
    async def add(i, **kw):
        return (await svc.upsert_shipment(session, row(i, **kw), now=NOW))[0]
    a = await add(1)
    b = await add(2, shop_id='2002', io_date='2026-01-01 10:00:00')
    old = await add(3)
    old.customer_id = 56
    cancelled = await add(4, status='SentCancelled')
    supply = dict(order_type='供销Plus', drp_co_id_from='D1')
    d = await add(5, **supply)
    e = await add(6, buyer_id='other', **supply)
    unknown = await add(7, buyer_id='')
    other = await add(8, buyer_id='')
    db.commit()
    app = FastAPI(default_response_class=DecimalJSONResponse)
    app.include_router(router)
    register_exception_handlers(app)
    app.dependency_overrides[get_db] = lambda: session
    app.dependency_overrides[get_current_user] = lambda: make_user(101, permissions=['order:view', 'customer:update'])
    ids = [a.id, a.id, d.id, unknown.id]
    base = '/shipments/customer-claim/'
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        async def preview():
            return (await client.post(base+'preview', json={'ids': ids})).json()['data']
        plan = await preview()
        assert (plan['selected'], plan['history'], plan['unkeyed']) == (3, 2, 1)
        late = await add(9)
        body = dict(ids=ids, customer_id=55, version=plan['version'])
        assert (await client.post(base+'confirm', json=body)).status_code == 409
        assert a.customer_id is None
        body['version'] = (await preview())['version']
        assert (await client.post(base+'confirm', json=body)).json()['data'] == {'done': 3, 'backfilled': 3}
        assert (await client.post(base+'confirm', json=body)).status_code == 409
        assert all(r.customer_id == 55 for r in (a, b, d, e, unknown, late))
        assert cancelled.customer_id is None and other.customer_id is None
        assert (await add(3)).customer_id == 56
        assert (await add(10, **supply)).customer_id == 55
        assert (await add(11)).customer_id == 55


@pytest.mark.anyio
@pytest.mark.parametrize("same_name", [True, False])
async def test_partner_archive_by_number(ledger, same_name):
    from app.modules.shipment.drp_archive import archive_partners
    db, session = ledger
    for key in ('A', 'B', 'C'):
        db.add(JstDrpPartner(drp_co_id=key, name='同名商家' if same_name else f'商家{key}'))
    db.add(Customer(id=55, name='原客户'))
    db.add(JstDrpLink(drp_co_id='C', customer_id=55, confirmed_by=None))
    db.commit()
    for i, key in enumerate(('A', 'A', 'C'), 1):
        await svc.upsert_shipment(session, row(i, order_type='供销Plus', drp_co_id_from=key), now=NOW)
    partner_ids = set('ABC')
    first = await archive_partners(session, partner_ids=partner_ids, include_history=True)
    # 同名的第二个编号应留给人工认领，不新建、不合并。
    skipped = int(same_name)
    assert first == dict(created=2-skipped, linked=1, skipped=skipped, archived=2)
    assert await archive_partners(session, partner_ids=partner_ids, include_history=True) == dict(
        created=0, linked=3-skipped, skipped=skipped, archived=0)
    db.expire_all()
    links = {r.drp_co_id: r.customer_id for r in db.scalars(select(JstDrpLink))}
    assert ('B' in links) == (not same_name)
    assert links['C'] == 55 and len(set(links.values())) == 3-skipped
    assert db.get(Customer, links['A']).pool_status == 'public'
    new, _ = await svc.upsert_shipment(session, row(4, order_type='供销Plus', drp_co_id_from='A'), now=NOW)
    assert new.customer_id == links['A']


@pytest.mark.anyio
@pytest.mark.parametrize("same_name", [True, False])
async def test_partner_sync_does_not_assign_salesman_or_merge_by_name(ledger, same_name):
    db, session = ledger
    db.add(Customer(id=55, name='同名客户'))
    db.commit()

    async def reader():
        partner = dict(drp_co_id='A', name='同名客户' if same_name else '新客户', salesman='张三')
        return [partner, partner, dict(drp_co_id='B', name='甲'), dict(drp_co_id='B', name='乙')]

    await svc.sync_drp_partners(session, reader=reader)
    await svc.sync_drp_partners(session, reader=reader)
    if same_name:
        assert db.scalars(select(JstDrpLink)).all() == []
        assert db.scalars(select(Customer.id)).all() == [55]
        assert db.get(Customer, 55).owner_id is None
        return
    link = db.scalars(select(JstDrpLink)).one()
    assert link.drp_co_id == 'A' and link.customer_id != 55
    customer = db.get(Customer, link.customer_id)
    assert customer.owner_id is None and customer.pool_status == 'public'
    assert '张三' in customer.remark
    assert len(db.scalars(select(Customer)).all()) == 2


@pytest.mark.anyio
async def test_daily_partner_archive_customer_orders(ledger):
    from app.modules.order.jst_order_store import JstOrder
    db, session = ledger
    JstOrder.__table__.create(db.get_bind(), checkfirst=True)
    db.add(Customer(id=55, name='保留归属'))
    db.commit()

    async def reader():
        return [dict(drp_co_id='123', name='CYJ2', salesman='张三')]

    for i in (1, 2, 3):
        shipment, _ = await svc.upsert_shipment(session, row(
            i, order_type='供销Plus', drp_co_id_from='123', o_id=i
        ), now=NOW)
    shipment.customer_id = 55
    await svc.sync_drp_partners(session, reader=reader)
    new, _ = await svc.upsert_shipment(session, row(
        4, order_type='供销Plus', drp_co_id_from='123', o_id=4
    ), now=NOW)
    cid = new.customer_id
    assert cid and cid != 55
    await svc.sync_drp_partners(session, reader=reader)
    db.expire_all()
    assert db.scalar(select(JstShipment.customer_id).where(JstShipment.o_id == 3)) == 55
    items, count, _ = await svc.list_shipments(session, customer_id=cid)
    assert count == len(items) == 3


@pytest.mark.anyio
async def test_customer_claim_only_fills_missing_staff(ledger):
    from types import SimpleNamespace
    db, session = ledger
    db.add(Customer(id=55, name='认领客户'))
    db.add(User(id=9, username='owner',name='新业务员',password_hash='x'))
    for oid in (1, 2, 3):
        await svc.upsert_shipment(session,row(oid, buyer_id=str(oid)),now=NOW)
    rows = db.query(JstShipment).order_by(JstShipment.io_id).all()
    rows[0].sales_staff_name='刘倩倩（主管号）'
    rows[1].sales_owner_id=8
    rows[2].sales_staff_name=None
    db.commit()
    ids=[r.id for r in rows]
    plan,_=await svc.customer_claim_plan(session,ids)
    await svc.confirm_customer_claim(session,SimpleNamespace(ids=ids,version=plan['version'],
        customer_id=55,sales_owner_id=9,preserve_sales_owner=False),9)
    assert [r.sales_owner_id for r in rows]==[None,8,9]
    assert rows[0].sales_staff_name=='刘倩倩（主管号）'


@pytest.mark.anyio
async def test_outbound_retries_budget_failure_on_same_page(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    blocked = SimpleNamespace(returncode=1, communicate=AsyncMock(
        return_value=(b'', 'crm_jst_budget.Busy: 聚水潭调用预算已用完\n'.encode()),
    ))
    healthy = SimpleNamespace(returncode=0, communicate=AsyncMock(
        return_value=(b'{"page":2,"has_next":false,"records":[]}', b''),
    ))
    launch = AsyncMock(side_effect=[blocked, healthy])
    pause = AsyncMock()
    monkeypatch.setattr(svc.asyncio, 'create_subprocess_exec', launch)
    monkeypatch.setattr(svc.asyncio, 'sleep', pause)
    result = await svc._read_page_default({'label': 'modified:test', 'page_index': 2})
    assert result['page'] == 2
    assert launch.await_args_list[0] == launch.await_args_list[1]
    pause.assert_awaited_once_with(20)


@pytest.mark.anyio
async def test_invalid_outbound_page_reports_context_without_raw_stderr(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    failed = SimpleNamespace(returncode=1, communicate=AsyncMock(
        return_value=(b'', b'private request details\nValueError: Invalid outbound pagination\n'),
    ))
    launch = AsyncMock(return_value=failed)
    monkeypatch.setattr(svc.asyncio, 'create_subprocess_exec', launch)
    with pytest.raises(ValueError, match='modified:test 第2页.*分页异常') as error:
        await svc._read_page_default({'label': 'modified:test', 'page_index': 2})
    assert 'private request details' not in str(error.value)
    assert launch.await_count == 1


@pytest.mark.parametrize("message,code", [("聚水潭调用预算已用完", 41), ("聚水潭调用排队超时", 42)])
def test_suppressed_stderr_reader(message, code):
    from app.modules.shipment.reader_exit import run

    class Busy(RuntimeError):
        pass

    def blocked():
        raise Busy(message)

    with pytest.raises(SystemExit) as failure:
        run(blocked)
    assert failure.value.code == code
    assert svc._jst_read_failure(b"", code)[1]
    assert not svc._jst_read_failure(b"", 47)[1]


@pytest.mark.anyio
async def test_pending_distributor_reuses_confirmed_customer_without_hiding_shipments(ledger):
    from app.modules.shipment.drp_archive import archive_partners, confirm_partner_link, pending_partner_links

    db, session = ledger
    db.add(Customer(id=55, name="星航商贸有限公司", customer_type="企业", pool_status="public"))
    db.add(JstDrpPartner(drp_co_id="100", name="星航商贸有限公司", status="生效"))
    db.commit()
    ship, _ = await svc.upsert_shipment(session, row(1, order_type="供销Plus", drp_co_id_from="100"), now=NOW)
    ship.customer_id = None
    ship.attribution_status = ATTR_UNATTRIBUTED
    db.commit()
    assert (await archive_partners(session, partner_ids={"100"}, include_history=True))["created"] == 0

    user = make_user(101, permissions={"customer:assign", "customer:view", "order:view"})
    before = await pending_partner_links(session, user, page=1, page_size=20)
    assert before["total"] == 1
    assert before["items"][0]["pending_shipments"] == 1
    assert [c["id"] for c in before["items"][0]["candidates"]] == [55]
    assert await confirm_partner_link(session, drp_co_id="100", customer_id=55, user=user) == {
        "customer_id": 55, "linked_shipments": 1,
    }
    db.commit()
    assert db.query(Customer).count() == 1
    assert db.query(JstDrpLink).one().customer_id == 55
    assert db.get(JstShipment, ship.id).customer_id == 55
    assert (await pending_partner_links(session, user, page=1, page_size=20))["total"] == 0
    assert (await confirm_partner_link(session, drp_co_id="100", customer_id=55, user=user))["linked_shipments"] == 0
    assert db.query(AuditLog).count() == 1


@pytest.mark.anyio
async def test_pending_distributor_keeps_existing_conflicting_attribution(ledger):
    from app.core.errors import AppError
    from app.modules.shipment.drp_archive import confirm_partner_link, pending_partner_links

    db, session = ledger
    db.add_all([Customer(id=55, name="星航商贸", customer_type="企业", pool_status="public"),
                Customer(id=56, name="其他主体", customer_type="企业", pool_status="public"),
                JstDrpPartner(drp_co_id="100", name="星航商贸", status="生效")])
    db.commit()
    ship, _ = await svc.upsert_shipment(session, row(1, order_type="供销Plus", drp_co_id_from="100"), now=NOW)
    ship.customer_id = 56
    ship.attribution_status = ATTR_CLAIMED
    db.commit()
    user = make_user(101, permissions={"customer:assign", "customer:view", "order:view"})
    before = await pending_partner_links(session, user, page=1, page_size=20)
    assert before["items"][0]["candidates"][0]["conflicting_shipments"] == 1
    with pytest.raises(AppError, match="已有出库记录挂在其他客户档案"):
        await confirm_partner_link(session, drp_co_id="100", customer_id=55, user=user)
    assert db.query(JstDrpLink).count() == 0
    assert db.get(JstShipment, ship.id).customer_id == 56


@pytest.mark.anyio
async def test_distributor_pending_api_respects_customer_scope(ledger):
    from app.modules.shipment.router import router

    db, session = ledger
    db.add_all([Customer(id=55, name="星航商贸", customer_type="企业", pool_status="private"),
                JstDrpPartner(drp_co_id="100", name="星航商贸", status="生效")])
    db.commit()
    user = make_user(101, permissions={"customer:assign", "customer:view", "order:view"}, data_scope="self")
    app = FastAPI(default_response_class=DecimalJSONResponse)
    app.include_router(router)
    register_exception_handlers(app)
    app.dependency_overrides[get_db] = lambda: session
    app.dependency_overrides[get_current_user] = lambda: user
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        preview = await client.get("/shipments/links/drp/pending")
        assert preview.json()["data"] == {"items": [], "total": 0}
        response = await client.post("/shipments/links/drp/confirm", json={"drp_co_id": "100", "customer_id": 55})
        assert response.status_code == 403
        assert db.query(JstDrpLink).count() == 0
