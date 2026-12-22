from decimal import Decimal as D
from types import SimpleNamespace
from unittest import TestCase
from app.modules.analytics.manual_cost import checked_cost


class ManualTest(TestCase):
    def test_verified_only(self):
        ship = SimpleNamespace(o_id=1, io_id=2, status='Confirmed', raw={'items':[{'qty':2000}]}, order_type='普通订单')
        row = dict(oid='1', outbound='2', type='普通订单', shipmentDay='2026-12-14', goodsCost='41000',
                   shippedCost='41000', shippedQty='2000', salesCost='38000', manualCost='-3000',
                   netSales='38000', gross='0', otherCost='0', classifiedCost='0', refundCost='0',
                   returnedCost='0', returnedQty='0', refund='0')
        def check(p):
            return checked_cost(p,ship,D(41000),D(38000))
        self.assertEqual(check(row),D(38000))
        for k in row:
            self.assertIsNone(check({a:b for a,b in row.items() if a!=k}),k)
        for k in ['manualCost','otherCost','refund','gross','goodsCost','shippedQty','outbound']:
            self.assertIsNone(check(dict(row,**{k:'3'})),k)
