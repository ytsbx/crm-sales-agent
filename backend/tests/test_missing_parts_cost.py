from decimal import Decimal
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from app.modules.shipment import outbound_cost as cost


def shipment(key, total="0", **changes):
    raw = dict(order_type="补发订单,供销Plus", labels="供应商补发,奇门,山东仓漏发",
               items=[dict(sku_id="BFPJ", cost_price=None)],
               _web_cost=dict(cost=total, due="0"))
    return SimpleNamespace(id=key, o_id=key + 10, io_id=key + 20, raw={**raw, **changes})


class MissingPartsTest(IsolatedAsyncioTestCase):
    def test_explicit_tag_replacement_and_all_parts_required(self):
        for label in ("漏发", "奇门， 金华仓漏发 ，供应商补发", "山东仓漏发"):
            self.assertTrue(cost.missing_parts_only(shipment(1, labels=label).raw))
        for change in (dict(labels="未漏发"), dict(labels="山东仓漏发已撤销"),
                       dict(order_type="普通订单"), dict(order_type="非补发订单"),
                       dict(items=[]), dict(items=[dict(sku_id="BFPJ"), dict(sku_id="SKU")])):
            with self.subTest(change=change):
                self.assertFalse(cost.missing_parts_only(shipment(1, **change).raw))

    async def test_source_zero_retained_but_not_an_actual_cost(self):
        ships = [shipment(1), shipment(2, "2.75"), shipment(3, labels="供应商补发"),
                 shipment(4, items=[dict(sku_id="BFPJ", cost_price=0, sale_amount=1)]),
                 shipment(5, items=[dict(sku_id="BFPJ", cost_price=0), dict(sku_id="BFPJ")]),
                 shipment(6, items=[dict(sku_id="BFPJ"), dict(sku_id="SKU")]),
                 shipment(7, _web_cost=dict(cost="0", due="1"))]
        dues = {s.o_id: (s.io_id, Decimal(0)) for s in ships}
        with patch.object(cost, "single_batch_dues", return_value=dues):
            actual = await cost.actual_web_totals(None, iter(ships))
            source = await cost.web_totals(None, ships)
        self.assertEqual(actual, {2: Decimal("2.75"), 3: 0, 4: 0, 6: 0})
        self.assertEqual(source, {**actual, 1: 0, 5: 0})
