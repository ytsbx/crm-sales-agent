from datetime import date
from unittest import TestCase
from test_profit_missing import shipment
from test_supply_profit import example
from profit_independent import evidence


class Independent(TestCase):
    def setUp(self):
        from app.main import app
        self.ship = shipment(123)
        self.ship.order_type = '普通订单'
        self.ship._proof = ('36.50','业务月结',(123,))
        self.target = (self.ship,'线下','YT123',date(2026,11,2))
        self.row = dict(example(),type='普通订单',shippedQty='1',shippedCost='30.70',
            returnedCost='0',salesCost='30.70',gross='5.80',netSales='36.50',
            refund='0',postRefund='0',operatingProfit='-11.97')

    def test_paid_sample_preserves_due_and_matches_only_the_paid_child(self):
        self.ship._proof = ('0', '关联出库', (123,124), '36.50')
        result = evidence(self.row, self.target)
        self.assertEqual((result['jstDue'], result['samplePaid']), ('0','36.50'))
        for allocated in ('0','36.51'):
            self.ship._proof = ('0', '关联出库', (123,124), allocated)
            with self.assertRaises(ValueError):
                evidence(self.row, self.target)

    def test_monthly(self):
        result = evidence(self.row,self.target)
        self.assertTrue(result['sourceOnly'])
        self.assertEqual(result['estimatedFreight'],'17.7684')
        self.assertEqual(result['shipmentDay'],'2026-11-02')

    def test_reject(self):
        for change in (dict(oid='124'),dict(gross='0'),dict(shippedQty='2'),dict(otherCost='3'),
                       dict(classifiedCost='30.70'),dict(netSales='40'),dict(type='普通订单,供销Plus')):
            with self.subTest(change=change), self.assertRaises(ValueError):
                evidence(dict(self.row,**change),self.target)
        self.ship.so_id='different'
        with self.assertRaises(ValueError):
            evidence(self.row,self.target)

    def test_refund(self):
        self.ship._refund_ref='M5'
        self.ship._proof=('47.40','已全退',(123,))
        row=dict(example(),type='普通订单',shippedQty='1')
        self.assertEqual(evidence(row,self.target)['refund'],'47.40')
        with self.assertRaises(ValueError):
            evidence(dict(row,postRefund='45.76'),self.target)

    def test_zero_due_preserves_expenses(self):
        self.ship._proof = ('0','无需付款',(123,))
        row = dict(self.row,netSales='0',gross='-30.70',operatingProfit='-48.47')
        self.assertEqual(evidence(row,self.target)['operatingProfit'],'-48.47')
        with self.assertRaises(ValueError):
            evidence(self.row,self.target)

    def test_shared_receipt_cannot_replace_child_price(self):
        self.ship._proof = ('36.5','关联出库',(123,124))
        row = dict(self.row,netSales='73',gross='42.30',operatingProfit='24.53')
        with self.assertRaises(ValueError):
            evidence(row,self.target)
        self.assertEqual(evidence(self.row,self.target)['peerOrders'],['123','124'])


def test_daily_revisits_old_open_shipments(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock, MagicMock
    import profit_independent as pi
    from app.core import timebase
    monkeypatch.setattr(timebase, 'today_business', lambda: date(2026,12,23))
    factory = MagicMock()
    db = factory.return_value.__aenter__.return_value
    expected = AsyncMock(return_value=({'123':'线下','124':'线下','125':'线下','126':'供销'}, {'123','124'}))
    monkeypatch.setattr(pi.daily.pc,'expected_orders',expected)
    db.scalars.return_value = ['124']
    db.execute.return_value = [(123,123,None,''),(125,None,None,'特殊单')]
    selected = AsyncMock(return_value={'123':(MagicMock(_proof=('36','关联出库',(123,124))),)})
    monkeypatch.setattr(pi,'targets',selected)
    monkeypatch.setattr(pi.daily.pb,'AuditCounts',MagicMock())
    process = AsyncMock(return_value=set())
    monkeypatch.setattr(pi.daily,'process',process)
    asyncio.run(pi.run(factory))
    expected.assert_awaited_once_with(db,date(2026,11,1),date(2026,12,22))
    selected.assert_awaited_once_with(db,[123])
    process.assert_awaited_once_with(factory,{},selected.return_value,archive=pi.store,internal_ids=True)


def test_full_refund_platform_subsidy():
    from decimal import Decimal
    import pytest
    from app.main import app
    ship=shipment(7084708,'261119-615954563363382')
    ship.order_type='普通订单'
    ship._refund_ref=ship.so_id
    ship._proof=('27.36','已全退',(7084708,))
    target=(ship,'线下','YT123',date(2026,11,20))
    row=dict(example(),oid='7084708',ref=ship.so_id,type=ship.order_type,shippedQty='1',
             returnedQty='1',shippedCost='14.50',returnedCost='14.50',refundCost='14.50',
             netSales='0',salesCost='0',gross='0',expenses='18.90',operatingProfit='-18.90',
             refund='27.36',postRefund='25.72',refundSubsidy='1.64',
             preRefundSubsidy='0',postRefundSubsidy='1.64')
    result=evidence(row,target)
    assert result['refund']=='27.36' and result['postRefund']=='25.72'
    assert result['operatingProfit']=='-18.90' and Decimal(result['checks']['refundDelta'])==0
    for change in (dict(postRefund='27.36'),dict(postRefundSubsidy='1.63'),
                   dict(refundSubsidy=None),dict(preRefundSubsidy='-1.64'),dict(postRefund=None)):
        with pytest.raises(ValueError):
            evidence(dict(row,**change),target)
