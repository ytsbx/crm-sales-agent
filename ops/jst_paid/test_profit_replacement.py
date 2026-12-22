from decimal import Decimal
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from profit_replacement import classify_replacement, diagnose_replacements


def shipment(key, kind, cost):
    return SimpleNamespace(id=key, o_id=key, io_id=key+100, status='Confirmed', labels='山东仓漏发',
                           order_type=kind+',供销Plus', shop_id='1', drp_co_id_from='5',
                           pay_amount=0, buyer_paid_amount=None, raw=dict(l_id=f'YT{key}',
                           items=[dict(sku_id='SKU', qty=1, cost_price=cost)]))


class ReplacementTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from app.main import app
        self.child = shipment(2, '补发订单', '0')
        self.original = shipment(1, '普通订单', '12.50')
        self.order = dict(order_type=self.child.order_type, status='Sent', service_parent_id='1',
                          service_case_id='31', is_split=False, amount='0', paid_amount='0',
                          shop_id='1', distributor_id='5')
        self.case = dict(case_id='31', order_id='1', type='补发', status='Confirmed',
                         refund_amount='0', return_lines=[])
        self.row = dict(oid='2', outbound='102', source='聚水潭订单网页',
                        reportedCost='0', shippedCost=None, cached=True)
        self.args = dict(child=self.child, order=self.order, original=self.original, cases=[self.case],
                         siblings=[self.child], company_cost=Decimal('12.50'))

    def classify(self, **changes):
        return classify_replacement(self.row, **dict(self.args, **changes))

    async def test_requires_complete_link_no_reversal_and_same_material(self):
        self.assertTrue(self.classify()['freightOnly'])
        for changes in (dict(company_cost=0), dict(company_cost=None), dict(siblings=[self.child]*2),
                        dict(original=None), dict(cases=[]), dict(cases=[dict(self.case, status='WaitConfirm')]),
                        dict(cases=[dict(self.case, refund_amount='1')]), dict(cases=[self.case]*2),
                        dict(order=dict(self.order, service_parent_id='8')),
                        dict(order=dict(self.order, paid_amount='1')), dict(order=dict(self.order, is_split=True))):
            self.assertFalse(self.classify(**changes)['freightOnly'])
        for changes in (dict(qty=2), dict(cost_price=None), dict(sku_id='DIFFERENT'), dict(sale_amount=2)):
            with patch.dict(self.child.raw['items'][0], changes):
                self.assertFalse(self.classify()['freightOnly'])
        self.child.labels = '非漏发'
        self.assertFalse(self.classify()['freightOnly'])

    async def test_missing_sku_or_padded_placeholder_cannot_prove_same_material(self):
        for sku in ('   ', ' BFPJ '):
            with self.subTest(sku=sku):
                for ship in (self.child, self.original):
                    ship.raw['items'][0]['sku_id'] = sku
                self.assertFalse(self.classify()['freightOnly'])

    async def test_snapshot_with_wrong_order_number_rejected_before_cost_lookup(self):
        session = AsyncMock()
        session.execute.side_effect = [[(2, dict(self.order, order_id='3'))], [('1', self.case)]]
        session.scalars.return_value = [self.original, self.child]
        with patch('app.modules.analytics.customer_margin.shipment_costs') as costs:
            costs.return_value = ({}, {}, {})
            row, = await diagnose_replacements(session, [self.row], originals={'2':dict(self.order, order_id='2')})
            costs.assert_not_awaited()
        self.assertFalse(row['replacement']['freightOnly'])
        self.assertIn('快照', row['replacement']['status'])

    async def test_raw_identity_conflicts_prevent_freight_only(self):
        for ship in (self.original, self.child):
            for fields in (dict(o_id=99), dict(io_id=77), dict(order_type='红冲订单,供销Plus'),
                           dict(shop_id='7'), dict(drp_co_id_from=8), dict(status='Cancelled')):
                with self.subTest(fields=fields), patch.dict(ship.raw, fields):
                    with self.assertRaisesRegex(ValueError, '出库原文'):
                        self.classify()

    async def test_bfpj_never_confirms_physical_cost(self):
        for ship in (self.child, self.original):
            ship.raw['items'][0]['sku_id'] = 'BFPJ'
        result = self.classify()
        self.assertTrue(result['linked'])
        self.assertFalse(result['freightOnly'])
        self.assertIn('BFPJ', str(result['missing']))
        self.child.raw['items'][0]['cost_price'] = '0.22'
        self.assertIn('正成本', self.classify()['status'])
        with self.assertRaisesRegex(ValueError, '人民币'):
            self.classify(order=dict(self.order, currency='USD'))

    async def test_pending_evidence_without_order_does_not_infer_link(self):
        self.child.raw['items'] = [dict(sku_id='BFPJ', qty=1, cost_price=None)]
        session = AsyncMock()
        session.execute.return_value = []
        session.scalars.return_value = [self.child]
        result, = await diagnose_replacements(session, [self.row])
        self.assertFalse(result['replacement']['linked'])
        self.assertFalse(result['replacement']['freightOnly'])
        self.assertIsNone(result['shippedCost'])
        self.assertIn('BFPJ', str(result['replacement']['missing']))
        session.commit.assert_not_awaited()

    async def test_mixed_batch_rejects_only_bad_rows_before_cost_lookup(self):
        session = AsyncMock()
        originals, children, orders, cases, rows = [], [], [], [], []
        for key in range(1, 8):
            original = shipment(key, '普通订单', '12.50')
            child = shipment(key+10, '补发订单', '0')
            originals.append(original)
            children.append(child)
            orders.append((child.o_id, dict(self.order, service_parent_id=str(key))))
            cases.append((str(key), dict(self.case, order_id=str(key))))
            rows.append(dict(self.row, oid=str(child.o_id), outbound=str(child.io_id)))
        orders[0][1]['unsupported_currency'] = True
        cases[1][1]['unsupported_currency'] = True
        originals[2].raw['currency'] = 'EUR'
        children[3].raw['currency'] = 'USD'
        children[4].raw['items'] = [None]
        rows[5]['shippedCost'] = 'invalid'
        rows.extend([{}, dict(oid='18'), dict(oid='19', outbound='119')])
        session.execute.side_effect = [orders, cases]
        session.scalars.return_value = originals + children
        async def costs(session, ships, *, service_links):
            for ship in ships:
                self.assertGreater(ship.id, 5)
                service_links[ship.id] = [(children[ship.id - 1], orders[ship.id - 1][1])]
            return {s.id: Decimal('12.50') for s in ships}, {}, {}
        with patch('app.modules.analytics.customer_margin.shipment_costs', costs):
            await diagnose_replacements(session, rows)
        for row in rows[:4]:
            self.assertTrue(row['replacement']['rejected'])
            self.assertEqual(row['replacement']['status'], '仅支持人民币')
        self.assertEqual([i for i, row in enumerate(rows) if row['replacement']['freightOnly']], [6])
        self.assertNotIn('shippedCost', rows[-1])
        self.assertEqual(rows[5]['shippedCost'], 'invalid')
        session.commit.assert_not_awaited()

    async def test_live_child_finds_parent_and_case_without_overwriting_snapshot(self):
        for saved, live, linked, reason in (
            ([], dict(self.order, order_id='2'), True, '缺补发订单快照'),
            ([], dict(self.order, order_id='2', service_case_id='32'), False, '已确认补发售后单'),
            ([(2, self.order)], dict(self.order, order_id='2', service_parent_id='9'), True, '原单号'),
            ([(2, self.order)], dict(self.order, order_id='2', service_case_id='32'), True, '售后单号'),
            ([(2, self.order)], dict(self.order, order_id='2', paid_amount='3'), True, '零收入'),
        ):
            session = AsyncMock()
            session.execute.side_effect = [saved, [('1', self.case)]]
            session.scalars.return_value = [self.original, self.child]
            async def costs(session, ships, *, service_links):
                self.assertEqual(ships, [self.original])
                service_links[1] = [(self.child, self.order)]
                return {1: Decimal('12.50')}, {}, {}
            with patch('app.modules.analytics.customer_margin.shipment_costs', costs):
                row, = await diagnose_replacements(session, [dict(self.row)], originals={'2': live})
            info = row['replacement']
            self.assertEqual(info['linked'], linked)
            self.assertEqual(info['originalId'], '1')
            self.assertEqual(info['caseId'], '31' if saved else live['service_case_id'])
            self.assertFalse(info['freightOnly'])
            self.assertIn(reason, str(info['missing']))
            self.assertEqual(self.order['service_parent_id'], '1')
            self.assertEqual(self.order['service_case_id'], '31')
            session.commit.assert_not_awaited()

    async def test_live_child_wrong_identity_or_currency_is_not_a_link(self):
        for changes in [dict(order_id='3'), dict(unsupported_currency=True)]:
            session = AsyncMock()
            session.execute.return_value = []
            session.scalars.return_value = [self.original, self.child]
            live = dict(self.order, order_id='2')
            live.update(changes)
            with patch('app.modules.analytics.customer_margin.shipment_costs') as costs:
                row, = await diagnose_replacements(session, [dict(self.row)], originals={'2': live})
                costs.assert_not_awaited()
            self.assertFalse(row['replacement']['linked'])
            self.assertFalse(row['replacement']['freightOnly'])
            self.assertEqual(row['replacement']['rejected'], 'unsupported_currency' in changes)

    async def test_diagnosis_uses_actual_company_cost_and_detects_duplicate(self):
        async def costs(session, ships, *, service_links):
            self.assertEqual(ships, [self.original])
            service_links[1] = [(self.child, self.order)]
            return {1: Decimal('12.50')}, {}, {}
        for count in (1, 2):
            session = AsyncMock()
            session.execute.side_effect = [[(2, self.order)], [('1', self.case)]]
            session.scalars.return_value = [self.original, self.child]
            rows = [dict(self.row) for _ in range(count)]
            with patch('app.modules.analytics.customer_margin.shipment_costs', costs):
                self.assertIs(await diagnose_replacements(session, rows), rows)
            self.assertTrue(all(row['replacement']['freightOnly'] == (count == 1) for row in rows))
            session.commit.assert_not_awaited()


class DualSourceTest(IsolatedAsyncioTestCase):
    async def test_freight_and_report_are_separate(self):
        from app.main import app
        from datetime import datetime, UTC
        from profit_compare import service_evidence
        from test_supply_profit import example
        ship = shipment(2, '补发订单', '0')
        ship.io_date = datetime(2020, 1, 15, tzinfo=UTC)
        order = dict(service_parent_id='1', service_case_id='3', shop_id='1', distributor_id='5',
                     order_type=ship.order_type, amount='0', paid_amount='0', status='Sent')
        bill = SimpleNamespace(amount=Decimal('3.20'), shop_id='1', o_id=2, tracking='YT2')
        session = AsyncMock()
        session.execute.return_value = [(ship, bill)]
        raw = dict(example(), oid='2', type=ship.order_type, shippedQty='1', shippedCost='0',
                   returnedCost='0', salesCost='0', refund='0', gross='0', estimatedFreight='9')
        def fetch(batch):
            self.assertEqual(batch['orders'], [dict(oid='2', tracking='YT2')])
            return [raw]
        for qty, track, allowed, settled in [('1', 'YT2', True, '3.20'), ('0', 'YT2', False, '3.20'),
                                               ('1', 'OTHER', True, None)]:
            raw['shippedQty'] = qty
            bill.tracking = track
            diagnosis = dict(originalId='1', caseId='3', missing=[], freightOnly=True)
            evidence = [dict(oid='2', outbound='102', replacement=diagnosis)]
            with patch('profit_replacement.diagnose_replacements', return_value=evidence):
                await service_evidence(session, evidence, fetch, {'2':order})
            self.assertEqual(diagnosis['freightOnly'], allowed)
            self.assertEqual(evidence[0]['settledFreight'], settled)
            self.assertEqual(evidence[0]['profitReport']['estimatedFreight'], '9')
        session.commit.assert_not_awaited()

    async def test_web_timeout_preserves_checked_and_never_assumes_freight_only(self):
        from app.main import app
        from datetime import datetime, UTC
        from subprocess import TimeoutExpired
        from profit_compare import service_evidence
        from test_supply_profit import example
        from unittest.mock import Mock
        ships = [shipment(k, '补发订单', '0') for k in (2,3,4)]
        for ship in ships:
            ship.io_date = datetime(2020, 1, 15, tzinfo=UTC)
        orders = {str(ship.o_id): dict(service_parent_id='1', service_case_id='3', shop_id='1',
                  distributor_id='5', order_type=ship.order_type, amount='0', paid_amount='0',
                  status='Sent') for ship in ships}
        session = AsyncMock()
        session.execute.return_value = [(ship, None) for ship in ships]
        raw = dict(example(), oid='2', type=ships[0].order_type, shippedQty='1', shippedCost='0',
                   returnedCost='0', salesCost='0', refund='0', gross='0')
        fetch = Mock(side_effect=[[raw], TimeoutExpired('private', 30)])
        evidence = [dict(oid=str(ship.o_id), outbound=str(ship.io_id),
                         replacement=dict(originalId='1', caseId='3', missing=[], freightOnly=True))
                    for ship in ships]
        with patch('profit_replacement.diagnose_replacements', return_value=evidence):
            await service_evidence(session, evidence, fetch, orders)
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual([r['replacement']['freightOnly'] for r in evidence], [True, False, False])
        self.assertEqual(evidence[0]['profitReport']['shippedCost'], '0')
        self.assertNotIn('private', str(evidence))
        self.assertTrue(all(r['settledFreight'] is None for r in evidence))
