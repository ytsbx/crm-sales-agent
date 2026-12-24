from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from app.modules.analytics.customer_margin import financials
from app.modules.analytics.profit_source import checked, verified
from app.modules.integration.model import ExternalRecord
from app.modules.order.jst_order_store import JstOrder
from app.modules.shipment.model import JstFreightBill
from app.modules.shipment.service import upsert_shipment
from test_outbound_margin import outbound
from test_shipment_board import board, NOW


@pytest.mark.anyio
async def test_verified_profit_bypasses_calculation_and_expires(board, monkeypatch):
    from app.core import timebase
    monkeypatch.setattr(timebase, 'today_business', lambda: NOW.date()+timedelta(days=30))
    db, session = board
    JstFreightBill.__table__.create(db.get_bind(), checkfirst=True)
    ship, _ = await upsert_shipment(session, outbound(1, 30), now=NOW)
    stamp = datetime.now(UTC)
    ship.updated_at = stamp
    order = dict(amount='100', paid_at='2026-12-08 10:00:00', shop_id='1001', channel='线下批发', currency='CNY')
    db.add(JstOrder(order_id=1, ordered_at=NOW, synced_at=stamp, payload=order))
    data = dict(ref='abc', oid='1', outbound='1', source='聚胜算订单利润', type='普通订单',
                shipmentDay=str(timebase.to_business(ship.io_date).date()), reversal=False, shippedQty='2', refund='10',
                preRefund='0', postRefund='10', netSales='90', salesCost='61.0001',
                gross='28.9999', shippedCost='61.0001', returnedQty='0', returnedCost='0',
                estimatedFreight='2.3333', expenses='3', operatingProfit='25.9999')
    e = ExternalRecord(system_type='jushuitan', object_type='shipment_profit_review', shop_id='1001',
                       dedupe_key='1', external_id='1', currency='CNY', raw_digest='test',
                       payload=data, first_seen_at=stamp, last_seen_at=stamp)
    db.add(e)
    db.commit()
    load, costs = AsyncMock(), AsyncMock()
    net, _, refunds, goods, fees, _, _, results = await financials(session, [ship], load, load_costs=costs)
    assert net[ship.id] == 90 and refunds[ship.id] == 10 and goods[ship.id] == Decimal('61.0001')
    assert results[ship.id]['operatingProfit'] == Decimal('25.9999')
    assert fees[ship.id] is None
    load.assert_not_awaited()
    costs.assert_not_awaited()
    for change in [dict(shipmentDay=None, paidDate="2026-12-08"), dict(reversal=True), dict(outbound='2'), dict(shippedQty='1'), dict(gross='0'),
                   dict(freightOnly=True), dict(salesCost=None), dict(returnedQty='1')]:
        assert checked(ship, order, dict(data, **change)) is None
    assert checked(ship, dict(order, currency='USD'), data) is None
    assert checked(ship, dict(order, amount='101'), data) is None
    assert checked(ship, dict(order, is_split=True), data) is None
    assert checked(ship, dict(order, status='Cancelled'), data) is None
    raw = ship.raw
    ship.raw = dict(raw, _web_cost={'cost': '79'})
    assert checked(ship, order, data) is None
    ship.raw = dict(raw, items=[dict(raw['items'][0], cost_price='0', sale_amount='100')])
    assert checked(ship, order, data) is None
    ship.raw = raw
    case = ExternalRecord(system_type='jushuitan', object_type='order_after_sale', shop_id='*',
                          dedupe_key='case', order_key='1', raw_digest='case',
                          payload=dict(type='仅退款', status='Confirmed', refund_amount='10'),
                          first_seen_at=stamp, last_seen_at=stamp)
    db.add(case)
    db.commit()
    assert (await verified(session, [ship]))[ship.id]['net'] == 90
    case.payload = dict(case.payload, return_lines=[dict(sku='SKU-1', received='0', defective=None)])
    db.commit()
    assert (await verified(session, [ship]))[ship.id]['net'] == 90
    case.payload = dict(case.payload, refund_amount='9')
    db.commit()
    assert not await verified(session, [ship])
    case.payload = dict(case.payload, refund_amount='10', type='普通退货')
    db.commit()
    assert not await verified(session, [ship])
    case.payload = dict(case.payload, refund_amount='100', goods_status='SELLER_RECEIVED',
                        return_lines=[dict(sku='OTHER', received='2')])
    whole = dict(data, refund='100', postRefund='100', netSales='0', returnedQty='2',
                 returnedCost='58.4001', refundCost='58.4001', gross='-2.60', salesCost='2.60',
                 adjustment='0', expenses='3', operatingProfit='-5.60')
    e.payload = whole
    db.commit()
    diff = dict(eligible=True, original_cost=Decimal('61.0001'), refund=100, received_qty=2)
    assert not await verified(session, [ship])
    match = await verified(session, [ship], returns={ship.id: diff})
    assert match[ship.id]['product_gross'] == Decimal('-2.60')
    case.payload = dict(case.payload, type='拒收退货')
    db.commit()
    assert not await verified(session, [ship], returns={ship.id: diff})
    kit_diff = dict(diff, company_ok=True, eligible=False)
    assert ship.id in await verified(session, [ship], returns={ship.id: kit_diff})
    adjusted = dict(whole, adjustment='9', netSales='9', gross='10', salesCost='-1',
                    refundCost='62.0001', returnedCost='62.0001')
    assert checked(ship, order, adjusted, returned=diff)['product_gross'] == 10
    assert checked(ship, order, dict(adjusted, refund='95.95'), returned=diff) is None
    kit = dict(diff, eligible=False, company_ok=True, received_qty=3, refund=90)
    part = dict(whole, refund='90', postRefund='90', returnedQty='3', netSales='14.50',
                adjustment='4.50', gross='11.90')
    assert checked(ship, order, part, returned=kit)['product_gross'] == Decimal('11.90')
    for change in (dict(returnedQty='2'), dict(adjustment='5'), dict(shippedCost='61'),
                   dict(refundCost='55'), dict(gross='12'), dict(manualCost='1')):
        assert checked(ship, order, dict(part, **change), returned=kit) is None
    assert checked(ship, order, part, returned=dict(kit, company_ok=False)) is None
    ship.raw = dict(raw, items=[dict(raw['items'][0], qty=1),
                               dict(sku_id='FEE', cost_price=0, sale_amount=6, qty=1)])
    assert checked(ship, order, part, returned=kit) is None
    assert checked(ship, order, part, returned=kit, codes={'FEE'}) is not None
    ship.raw = raw
    for change in (dict(returnedQty='1'), dict(returnedCost='58'), dict(adjustment='9'),
                   dict(gross='0'), dict(manualCost='1'), dict(refund='99')):
        assert checked(ship, order, dict(whole, **change), returned=diff) is None
    for change in (dict(eligible=False), dict(original_cost=60), dict(received_qty=1)):
        assert checked(ship, order, whole, returned=dict(diff, **change)) is None
    e.payload = data
    db.delete(case)
    db.commit()
    second, _ = await upsert_shipment(session, outbound(2, 30), now=NOW)
    db.commit()
    load.return_value = ({second.id: Decimal('100')}, {}, {})
    costs.return_value = ({second.id: Decimal('60')}, {second.id: None}, {})
    mixed = await financials(session, [ship, second], load, load_costs=costs)
    load.assert_awaited_once_with(session, [second])
    costs.assert_awaited_once_with(session, [second], differences={})
    assert mixed[0] == {ship.id: Decimal('90'), second.id: Decimal('100')}
    e.last_seen_at = stamp - timedelta(days=8)
    db.commit()
    assert not await verified(session, [ship])
    e.last_seen_at = stamp
    db.add(JstOrder(order_id=2, ordered_at=NOW, synced_at=stamp, payload=dict(service_parent_id='1')))
    db.commit()
    assert not await verified(session, [ship])


@pytest.mark.parametrize('lines', [None, {}, [None], [{}], [{'received': '1'}],
                         [{'received': '0', 'defective': '1'}],
                         [{'received': '0'}, {'received': None}], [{'received': '-1'}]])
def test_uncertain_or_physical_returns_stay_in_review(lines):
    from app.modules.analytics.profit_source import refund_only
    assert not refund_only(dict(type='仅退款', status='Confirmed', return_lines=lines))


def test_company_return_multiple_receipts_and_negative_cost():
    from types import SimpleNamespace
    from app.modules.analytics.profit_source import return_proof
    from app.modules.order.split_web_payment import group_key
    from app.core.timebase import to_business

    ship = SimpleNamespace(status='Confirmed', so_id='online', shop_id='1', io_date=NOW,
                           o_id=1, io_id=2, order_type='普通订单',
                           raw={'items': [dict(sku_id='sku', qty=1, cost_price='113.40')]})
    order = dict(amount='118', shop_id='1', source_group=group_key('1', 'source'))
    data = dict(source='聚胜算订单利润', ref='source', oid='1', outbound='2', type='普通订单',
                shipmentDay=str(to_business(NOW).date()), reversal=False, shippedQty='1',
                shippedCost='113.40', returnedQty='2', returnedCost='218.35', refundCost='218.35',
                salesCost='-104.95', netSales='7', gross='111.95', adjustment='0',
                refund='111', postRefund='111', preRefund='0')
    case = dict(type='普通退货', goods_status='SELLER_RECEIVED', status='Confirmed',
                return_lines=[dict(received=1)], refund_amount='111')
    second = dict(case, type='拒收退货', refund_amount='0')
    proof = return_proof(ship, order, data, [case, second], Decimal('111'))
    assert checked(ship, order, data, returned=proof)['product_gross'] == Decimal('111.95')
    assert checked(ship, order, dict(data, returnedQty='1'), returned=proof) is None
    assert not return_proof(ship, order, dict(data, ref='wrong'), [case, second], 111)
    for change in (dict(currency='USD'), dict(refund_amount='1'), dict(status='Pending'),
                   dict(goods_status=None), dict(return_lines=[])):
        assert not return_proof(ship, order, data, [case, dict(second, **change)], 111)


def test_manual_and_other_income_are_counted_once_on_a_full_return():
    from types import SimpleNamespace
    from app.core.timebase import to_business

    ship = SimpleNamespace(status='Confirmed', shop_id='1', io_date=NOW, o_id=1, io_id=2,
                           order_type='普通订单', raw={'items': [dict(qty=1, cost_price='40.20')]})
    order = dict(shop_id='1', amount='63.18')
    data = dict(source='聚胜算订单利润', ref='ref', oid='1', outbound='2', type='普通订单',
                shipmentDay=str(to_business(NOW).date()), reversal=False, shippedQty='1',
                shippedCost='40.20', returnedQty='1', returnedCost='40.20', refundCost='40.20',
                salesCost='0', netSales='38', gross='38', adjustment='19', otherIncome='19',
                refund='63.18', postRefund='63.18', preRefund='0')
    proof = dict(company_ok=True, received_qty=1, original_cost=Decimal('40.20'), refund=Decimal('63.18'))
    result = checked(ship, order, data, returned=proof)
    assert result['net'] == result['adjustment'] == result['product_gross'] == 38
    assert checked(ship, order, dict(data, otherIncome='0'), returned=proof) is None


@pytest.mark.anyio
async def test_monthly_full_return_without_api_order_requires_matching_proofs(board, monkeypatch):
    from app.core import timebase
    from app.modules.payment.jst_exceptions import save, refund_evidence
    from app.modules.analytics.profit_source import monthly_return_reports

    monkeypatch.setattr(timebase, 'today_business', lambda: NOW.date()+timedelta(days=30))
    db, session = board
    raw = dict(outbound(81, None), shop_name='拼多多测试', labels='月结（业务用）',
               order_type='普通订单', pay_amount=None, so_id=None)
    ship, _ = await upsert_shipment(session, raw, now=NOW)
    grid = dict(id='81', ref='123-456', amount='46', paid='46', monthly=True, sent=True, refunded=True)
    proof = refund_evidence(grid, ['123-456', '81', '0', '0', '0', '0', '46'])
    assert await save(session, 81, ship.shop_id, proof)
    db.flush()
    assert not await save(session, 81, ship.shop_id, proof)
    case = dict(case_id='case81', type='普通退货', status='Confirmed', goods_status='SELLER_RECEIVED',
                refund_amount='46', return_lines=[dict(sku='X', received='2')])
    data = dict(source='聚胜算订单利润', proofKind='已全退', sourceOnly=True, byInternalId=True,
                channel='线下', jstDue='46', peerOrders=['81'], ref='123-456', oid='81', outbound='81',
                type='普通订单', shipmentDay=str(timebase.to_business(ship.io_date).date()), reversal=False,
                shippedQty='2', returnedQty='2', shippedCost='26', returnedCost='26', refundCost='26',
                netSales='0', salesCost='0', gross='0', adjustment='0', refund='46', postRefund='46', preRefund='0')
    for kind, payload in [('order_after_sale', case), ('source_only_profit_review', data)]:
        evidence = ExternalRecord(system_type='jushuitan', object_type=kind, order_key='81',
                                  shop_id='*' if kind == 'order_after_sale' else ship.shop_id,
                                  dedupe_key='81', external_id='81', currency='CNY', raw_digest='test',
                                  payload=payload, first_seen_at=NOW, last_seen_at=NOW)
        db.add(evidence)
    db.flush()
    assert (await monthly_return_reports(session, [ship]))[ship.id]['product_gross'] == 0
    for change in (dict(refund='45'), dict(ref='other'), dict(returnedQty='1'), dict(returnedCost='25')):
        evidence.payload = dict(data, **change)
        db.flush()
        assert not await monthly_return_reports(session, [ship])


@pytest.mark.anyio
async def test_company_supply_requires_unique_current_shipment_and_matching_web_totals(board, monkeypatch):
    from app.core import timebase
    from app.modules.analytics.profit_source import verified_supply_sales
    from app.modules.order.jst_paid import EXPORT_KIND
    monkeypatch.setattr(timebase, 'today_business', lambda: NOW.date()+timedelta(days=30))
    db, session = board
    raw = dict(outbound(72, None), so_id=None, order_type='普通订单,供销Plus',
               drp_co_id_from='123', pay_amount=None, l_id='YT123')
    ship, _ = await upsert_shipment(session, raw, now=NOW)
    stamp = datetime.now(UTC)
    ship.jst_modified = stamp - timedelta(hours=2)
    ship.updated_at = stamp + timedelta(hours=1)
    data = dict(source='聚胜算订单利润', sourceOnly=True, originalPending=True, channel='供销',
                jstDue='46', jstPaid='46', ref='orig', oid='72', outbound='72', type=raw['order_type'],
                shipmentDay=str(timebase.to_business(ship.io_date).date()), reversal=False,
                shippedQty='2', returnedQty='0', shippedCost='26', returnedCost='0', refundCost='0',
                netSales='46', salesCost='26', gross='20', adjustment='0', refund='0', postRefund='0',
                preRefund='0', manualCost='0', otherCost='0', classifiedCost='0')
    for kind, shop, payload in [(EXPORT_KIND, '*', {'amount': '46'}),
                                ('source_only_profit_review', ship.shop_id, data)]:
        e = ExternalRecord(system_type='jushuitan', object_type=kind, shop_id=shop, amount=Decimal('46'),
                           dedupe_key='72', external_id='72', currency='CNY', raw_digest='test',
                           payload=payload, first_seen_at=stamp, last_seen_at=stamp)
        db.add(e)
    db.flush()
    assert (await verified_supply_sales(session, [ship]))[ship.id]['product_gross'] == 20
    for change in (dict(jstPaid='40'), dict(shippedQty='3'), dict(outbound='80'), dict(gross='18'),
                   dict(refund='1'), dict(otherIncome='2'), dict(originalPending=False)):
        e.payload = dict(data, **change)
        db.flush()
        assert not await verified_supply_sales(session, [ship])
    e.payload = data
    ship.jst_modified = stamp + timedelta(seconds=1)
    db.flush()
    assert not await verified_supply_sales(session, [ship])
    ship.jst_modified = stamp
    other, _ = await upsert_shipment(session, dict(outbound(73, 20), l_id='YT123'), now=NOW)
    db.flush()
    assert not await verified_supply_sales(session, [ship])
    other.status = 'Cancelled'
    db.flush()
    assert await verified_supply_sales(session, [ship])
    db.add(ExternalRecord(system_type='jushuitan', object_type='order_after_sale', order_key='72',
                          shop_id='*', external_id='case72', dedupe_key='case72', currency='CNY',
                          raw_digest='test', payload={}, first_seen_at=stamp, last_seen_at=stamp))
    db.flush()
    assert not await verified_supply_sales(session, [ship])
