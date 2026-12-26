from datetime import UTC, date, datetime
from decimal import Decimal as D
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from profit_compare import compare
from supply_profit import review
from test_supply_profit import example


class CompareTest(TestCase):
    def test_original_precision_and_no_second_refund(self):
        r = dict(example(), netSales='15.1234',salesCost='11.1',refund='3.03',gross='4.0234')
        data = compare(r,D('15.1234'),D('11.1'),D('3.03'))
        self.assertEqual(set(data['report']),{'netSales','salesCost','refund','gross'})
        self.assertEqual(data['crm']['gross'],D('4.0234'))
        self.assertEqual(data['conflicts'],[])
        self.assertEqual(data['missing'],[])

    def test_partial_refund(self):
        data = compare(dict(example(),netSales='13.05',refund='57.95'),D(0),None,D(62))
        self.assertEqual(data['missing'],['salesCost','gross'])
        self.assertEqual(data['delta']['netSales'],'13.05')
        self.assertEqual(data['delta']['refund'],'-4.05')
        self.assertIsNone(data['delta']['gross'])

    def test_replacement(self):
        data = compare(dict(example(),refund='0',salesCost='18.80',netSales='21.40',gross='2.60'),D('21.4'),D('37.60'),D(0))
        self.assertEqual(data['conflicts'],['salesCost','gross'])
        self.assertEqual(data['delta']['gross'],'18.80')

    def test_business_scope(self):
        row = dict(example(),type='普通订单')
        self.assertEqual(review(row,offline=True)['type'],'普通订单')
        with self.assertRaises(ValueError):
            review(example(),offline=True)
        with self.assertRaises(ValueError):
            review(row)

    def test_only_requested_channels(self):
        from profit_compare import business_scope
        self.assertFalse(business_scope(0, 0, False))
        self.assertTrue(business_scope(1, 0, False))
        self.assertTrue(business_scope(0, 1, False))
        self.assertTrue(business_scope(0, 0, True))

    def test_combined_company_cost(self):
        from profit_compare import compare_group
        sale = dict(example(), netSales='21.40', salesCost='18.80', gross='2.60',
                    refund='0', postRefund='0', shippedCost='18.80', returnedCost='0')
        extra = dict(sale, oid='124', type='补发订单,供销Plus', netSales='0', gross='-18.80')
        result = compare_group([sale, extra], D('21.40'), D('37.60'), D(0))
        self.assertEqual(result['report']['gross'], '-16.20')
        self.assertEqual(result['report']['salesCost'], '37.60')
        self.assertEqual(result['conflicts'], [])
        self.assertEqual(result['status'], '补发归集后相符')
        for invalid in ([sale, extra, extra], [sale, dict(extra, netSales='1')],
                        [sale, dict(extra, type='红冲订单,供销Plus')], [sale, sale]):
            with self.assertRaises(ValueError):
                compare_group(invalid, D('21.40'), D('37.60'), D(0))

    def test_adjustments_and_missing_cost(self):
        from profit_compare import compare_group
        sale = dict(example(), netSales='13.05', adjustment='9', refund='57.95',
                    salesCost='2.50', gross='10.55')
        result = compare_group([sale], D(0), None, D(62))
        self.assertEqual(result['evidence'][0]['beforeRefundAndAdjustment'], '62.00')
        self.assertEqual(result['status'], '仍缺凭证')
        self.assertEqual(result['delta']['refund'], '-4.05')
        self.assertIsNone(result['crm']['gross'])
        result = compare_group([dict(example(), adjustment=None)], D(0), None, D('47.40'))
        self.assertIsNone(result['evidence'][0]['beforeRefundAndAdjustment'])
        self.assertEqual(result['evidence'][0]['returnedCost'], '32.00')
        self.assertEqual(result['report']['gross'], '-2.60')
        self.assertIsNone(result['delta']['gross'])

    def test_summary_counts_only_comparable_pairs(self):
        from profit_compare import summary
        row = dict(channel='供销', status='仍缺凭证', delta=dict(netSales='13.05', gross=None))
        totals = summary([row], {'4': '红冲'})
        self.assertEqual(totals['unmatched'], 1)
        mixed = summary([dict(row, conflicts=['netSales'], missing=['gross'])], {})
        self.assertEqual(mixed['withConflicts'], 1)
        self.assertEqual(mixed['conflictsWithMissing'], 1)
        self.assertEqual(totals['byChannel']['供销']['gross'], dict(compared=0, missing=1, delta=None))
        self.assertEqual(totals['byChannel']['供销']['netSales']['delta'], D('13.05'))


class ReconcileTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from app.main import app
        self.session = AsyncMock()
        self.session.scalars.side_effect = lambda stmt: [2] if len(stmt.selected_columns) == 1 else []
        self.parent = SimpleNamespace(id=1, o_id=123, io_id=10, shop_id='a', drp_co_id_from='b',
                                      customer_id=3, sales_owner_id=4, order_type='普通订单,供销Plus',
                                      raw=dict(items=[dict(qty=1)]))
        self.child = SimpleNamespace(id=2, o_id=124, io_id=11, shop_id='a', drp_co_id_from='b',
                                     raw={'l_id': 'YT02', 'items': [dict(qty=1)]}, io_date=datetime(2020, 1, 3, tzinfo=UTC),
                                     status='Confirmed', order_type='补发订单,供销Plus', pay_amount=0, buyer_paid_amount=0)
        self.payload = dict(order_type=self.child.order_type, service_case_id='6', service_parent_id='123',
                            shop_id='a', distributor_id='b', status='Sent', is_split=False, amount='0',
                            ordered_at='2020-01-02', paid_at=None)
        self.links = [(self.child, self.payload)]
        self.sale = dict(example(), netSales='21.40', salesCost='18.80', gross='2.60', shippedQty='1',
                         refund='0', postRefund='0', shippedCost='18.80', returnedCost='0')
        self.extra = dict(self.sale, oid='124', type=self.child.order_type, netSales='0', gross='-18.80')
        self.skipped = {}
        self.items = {'123': (self.parent, '供销', 'YT01', date(2020, 1, 1))}

    async def run_group(self, rows):
        from profit_compare import reconcile

        async def costs(session, ships, *, service_links):
            self.assertEqual(ships, [self.parent])
            service_links[1] = self.links
            return {1: D('37.60')}, {}, {1: (D('18.80'), None)}

        def fetch(batch):
            entry, = batch['orders']
            self.assertEqual(batch['start'], '2020-01-01')
            self.assertEqual(batch['end'], '2020-01-03' if entry['oid'] == '124' else '2020-01-01')
            return [row for row in rows if row['oid'] == entry['oid']]

        with patch('profit_compare.scope', return_value=self.items), \
             patch('app.modules.shipment.service._board_amounts',
                   return_value=({1: D('21.40')}, {123: 1}, {})), \
             patch('app.modules.analytics.customer_margin.shipment_costs', costs):
            return await reconcile(self.session, [123, 124], fetch, skipped=self.skipped)

    async def test_partial_batch_discarded_before_splitting(self):
        from profit_compare import reports
        targets = dict(self.items, **{'125': (self.parent, '供销', 'YT03', date(2020, 1, 1))})
        seen = []
        def fetch(batch):
            keys = [entry['oid'] for entry in batch['orders']]
            seen.append(keys)
            if len(keys) > 1:
                return [dict(self.sale, shippedCost='99')]
            return [dict(self.sale, oid=keys[0])] if keys == ['123'] else []
        checked, sources, invalid = await reports(self.session, targets, fetch)
        self.assertEqual(seen, [['123', '125'], ['123'], ['125']])
        self.assertEqual(checked['123']['shippedCost'], '18.80')
        self.assertEqual(sources, {'123': '实时'})
        self.assertEqual(set(invalid), {'125'})

    async def test_mismatched_shipment_cannot_be_report_evidence(self):
        from profit_compare import reports
        for change in (dict(shippedQty='2'), dict(shippedQty=None), dict(type=self.child.order_type),
                       dict(type='普通订单,供销Plus,红冲订单')):
            checked, _, invalid = await reports(self.session, self.items, lambda _: [dict(self.sale, **change)])
            self.assertFalse(checked)
            self.assertIn('123', invalid)

    async def test_duplicate_rows_are_discarded_and_retries_bounded(self):
        from profit_compare import reports
        targets = {str(i): (self.parent, '供销', f'YT{i}', date(2020, 1, 1)) for i in range(123, 148)}
        calls = []
        def fetch(batch):
            calls.append(batch)
            return [self.sale] * len(batch['orders'])
        checked, _, invalid = await reports(self.session, targets, fetch)
        self.assertFalse(checked)
        self.assertEqual(set(invalid), set(targets))
        self.assertEqual(len(calls), 7)

    async def test_subquery_stops_after_timeout_or_deadline(self):
        from subprocess import TimeoutExpired
        from profit_compare import reports
        targets = dict(self.items, **{'125': (self.parent, '供销', 'YT03', date(2020, 1, 1))})
        for expired in (True, False):
            calls = []
            def fetch(batch):
                calls.append(batch)
                if len(calls) == 1:
                    return []
                raise TimeoutExpired('private-command', 75)
            with patch('profit_compare.monotonic', side_effect=[0, 999 if expired else 1, 999]):
                checked, _, invalid = await reports(self.session, targets, fetch)
            self.assertFalse(checked)
            self.assertEqual(len(calls), 1 if expired else 2)
            self.assertEqual(set(invalid), set(targets))
            self.assertNotIn('private-command', str(invalid))

    async def test_late_web_failure_keeps_previous_month_report(self):
        from profit_compare import reports, REPORT_PAUSED
        targets = dict(self.items, **{'125': (self.parent, '供销', 'YT03', date(2020, 2, 1))})
        def fetch(batch):
            if batch['start'] == '2020-01-01':
                return [self.sale]
            raise RuntimeError('private')
        checked, _, invalid = await reports(self.session, targets, fetch, require_cost=True)
        self.assertEqual(set(checked), {'123'})
        self.assertEqual(invalid, {'125': REPORT_PAUSED + ' 125'})

    async def test_one_group_even_when_both_requested(self):
        result, = await self.run_group([self.sale, self.extra])
        self.assertFalse(self.skipped)
        self.assertEqual(result['crm']['gross'], D('-16.20'))
        self.assertEqual(result['personalCost'], D('18.80'))
        self.assertEqual(result['status'], '补发归集后相符')

    async def test_incomplete_or_duplicate_or_reversal(self):
        for rows in ([self.sale], [self.sale, self.extra, self.extra],
                     [self.sale, dict(self.extra, type='红冲订单,供销Plus')],
                     [self.sale, dict(self.extra, gross=None)]):
            self.skipped.clear()
            self.assertEqual(await self.run_group(rows), [])
            self.assertIn('123', self.skipped)

    async def test_unsafe_links(self):
        for change in (dict(service_parent_id='9'), dict(service_case_id=None), dict(paid_amount='1'),
                       dict(is_split=True), dict(distributor_id='wrong')):
            self.skipped.clear()
            with patch.dict(self.payload, change):
                self.assertEqual(await self.run_group([]), [])
                self.assertIn('123', self.skipped)
        self.payload['currency'] = 'USD'
        with self.assertRaisesRegex(ValueError, '仅支持人民币'):
            await self.run_group([])

    async def test_cost_anchor_includes_replacement_but_not_pending_return(self):
        from app.modules.analytics.return_cost import apply_after_sales
        self.parent.order_type = '普通订单,供销Plus'
        self.parent.raw = {'created': '2020-01-01'}
        self.child.labels = '供应商补发'
        costs, links = {1: D('18.80')}, {}
        pending = dict(status='WaitConfirm', type='拒收退货', case_id='7')
        self.session.execute.side_effect = [
            SimpleNamespace(all=lambda: [(123, None)]), [], [('123', pending)],
            [({k: v for k, v in self.payload.items() if k != 'ordered_at'}, self.child, None,
              datetime(2020, 1, 1, 16, tzinfo=UTC))], [(123, self.parent)]]
        with patch('app.modules.analytics.return_cost.actual_web_totals', return_value={2: D('18.80')}):
            personal = await apply_after_sales(self.session, [self.parent], costs, {1: None},
                                               service_links=links)
        self.assertEqual(costs, {1: D('37.60')})
        self.assertEqual(personal[1][0], D('18.80'))
        self.assertEqual(links, {1: self.links})

    async def test_shared_tracking_and_incomplete_links(self):
        self.session.scalars.side_effect = lambda stmt: []
        self.assertEqual(await self.run_group([]), [])
        self.assertIn('123', self.skipped)
        self.session.scalars.side_effect = lambda stmt: [2] if len(stmt.selected_columns) == 1 else []
        self.links.append(self.links[0])
        self.skipped.clear()
        self.assertEqual(await self.run_group([]), [])
        self.assertIn('123', self.skipped)

    async def test_scope_channels_and_reasons(self):
        from profit_compare import scope
        from sqlalchemy.dialects.postgresql import dialect
        from sqlalchemy.orm import configure_mappers
        configure_mappers()
        p = dict(shop_id='a', distributor_id='b', paid_at='2020-01-01')
        rows = []
        for oid, supply, custom, receipt, changes in [
                (1, 1, True, True, {}), (2, 0, True, True, {}), (3, 0, False, False, {}),
                (4, 1, False, False, dict(is_split=True)), (5, 0, False, False, dict(paid_at=None))]:
            ship = SimpleNamespace(id=oid, o_id=oid, shop_id='a', drp_co_id_from='b', raw={},
                                   io_date=self.child.io_date)
            rows.append((ship, dict(p, **changes), 'YT' + str(oid), supply, custom, receipt))
        self.session.execute.return_value = SimpleNamespace(all=lambda: rows)
        with patch('app.modules.shipment.service.daily_fee_ids', return_value=set()):
            result = await scope(self.session, [1, 2, 3, 4, 5], skipped=self.skipped)
        self.assertEqual([v[1] for v in result.values()], ['供销', '定制', '线下', '线下'])
        self.assertIn('拆合', self.skipped['4'])
        self.assertEqual(result['5'][3], self.child.io_date.date())
        query = self.session.execute.call_args.args[0].compile(dialect=dialect())
        self.assertIn('月结（业务用）', query.params.values())

    def test_snapshot_api_and_report_cannot_change_business_type(self):
        from profit_compare import normal_identity, live_report
        ship = SimpleNamespace(order_type='普通订单', raw={'items': [dict(qty=1)]})
        snapshot = {'order_type':'普通订单'}
        for change in [dict(order_type='红冲订单'), dict(order_type='普通订单, 供销Plus'),
                       dict(order_type='补发订单', service_case_id='9'),
                       dict(replacement_only=True), dict(payment_conflict=True)]:
            self.assertFalse(normal_identity(ship, snapshot, change, False))
        for kind in ('普通订单, 补发订单', '普通订单, 供销Plus', '普通订单， 红冲订单'):
            with self.assertRaises(ValueError):
                live_report(dict(self.sale, type=kind), (ship, '线下', 'YT1', None), False)

    async def test_split_scope_requires_matching_payment_and_live_order(self):
        from profit_compare import scope
        snap = dict(status='Sent', order_type='普通订单,供销Plus', shop_id='a',
                    distributor_id='b', is_split=True, paid_at='2020-01-01', amount='10.00',
                    paid_amount='10', split_tracking='YT01', split_receipt='payment1', source_group='g')
        self.parent.io_date = self.child.io_date
        self.session.execute.return_value = SimpleNamespace(
            all=lambda: [(self.parent, snap, 'YT01', 1, False, False)])
        with (patch('app.modules.shipment.service.daily_fee_ids', return_value=set()),
              patch('profit_split.verified_splits', return_value={'123'}) as eligible):
            for live, ok in [(None, True), ({}, False), ({'123': dict(snap, amount='10')}, True),
                             ({'123': dict(snap, split_receipt='other')}, False),
                             ({'123': dict(snap, is_merge=True)}, False),
                             ({'123': dict(snap, currency='USD')}, False),
                             ({'123': dict(snap, order_type='补发订单,供销Plus')}, False)]:
                result = await scope(self.session, [123], skipped={}, originals=live)
                self.assertEqual('123' in result, ok)
            eligible.return_value = set()
            self.assertFalse(await scope(self.session, [123], skipped={}))

    async def test_cache_uses_same_quantity_and_reversal_checks_as_web(self):
        from profit_compare import reports
        self.session.scalars.side_effect = None
        for change, reason in [(dict(shippedQty='2'), '校验失败'),
                               (dict(type='普通订单,供销Plus,红冲订单'), '红冲')]:
            self.session.scalars.return_value = [SimpleNamespace(
                external_id='123', shop_id='a', last_seen_at='snapshot',
                payload=dict(self.sale, outbound='10', shipmentDay='2020-01-01', **change))]
            checked, _, invalid = await reports(self.session, self.items, None)
            self.assertFalse(checked)
            self.assertIn(reason, invalid['123'])

    async def test_cached_group_rechecks_freshness_and_outbound(self):
        from profit_compare import reconcile
        def record(row, io, day):
            return SimpleNamespace(external_id=row['oid'], shop_id='a', last_seen_at='snapshot',
                                   payload=dict(row, outbound=str(io), shipmentDay=day))
        sale = record(self.sale, 10, '2020-01-01')
        child = record(self.extra, 11, '2020-01-03')
        async def costs(session, ships, *, service_links):
            service_links[1] = self.links
            return {1: D('37.60')}, {}, {}
        with patch('profit_compare.scope', return_value=self.items), \
             patch('app.modules.shipment.service._board_amounts',
                   return_value=({1: D('21.40')}, {123: 1}, {})), \
             patch('app.modules.analytics.customer_margin.shipment_costs', costs):
            for outbound, valid, expected in [('11', [sale, child], 1), ('12', [sale, child], 0),
                                              ('11', [sale], 0), ('11', [child], 0)]:
                self.skipped.clear()
                child.payload['outbound'] = outbound
                self.session.scalars.side_effect = [SimpleNamespace(all=lambda: ['123']), [2], valid]
                result = await reconcile(self.session, [], skipped=self.skipped)
                stmt = self.session.scalars.call_args.args[0]
                sql = str(stmt)
                self.assertIn('last_seen_at >= jst_shipments.updated_at', sql)
                self.assertIn('last_seen_at >= jst_orders.synced_at', sql)
                self.assertIn('order_after_sale', stmt.compile().params.values())
                self.assertIn('last_seen_at >= :last_seen_at_', sql)
                self.assertEqual(len(result), expected)
                self.assertEqual('123' in self.skipped, not expected)

    async def test_failure_does_not_turn_into_zero_sales(self):
        from subprocess import TimeoutExpired
        from profit_compare import reconcile
        def unavailable(batch):
            raise TimeoutExpired('report', 75)
        with patch('profit_compare.scope', return_value=self.items), \
             patch('app.modules.shipment.service._board_amounts',
                   return_value=({1: D('21.40')}, {123: 1}, {})), \
             patch('app.modules.analytics.customer_margin.shipment_costs',
                   return_value=({1: D('18.80')}, {}, {})):
            result = await reconcile(self.session, [123], unavailable, skipped=self.skipped)
            self.assertEqual(result, [])
            self.assertIn('查询失败', self.skipped['123'])

    async def test_original_api_before_independent_report(self):
        from profit_compare import reconcile
        events = []
        async def reader(params):
            events.append('api')
            self.assertEqual(params['o_ids'], [123])
            return dict(has_next=False, items=[dict(order_id='123', amount='21.40')])
        def fetch(batch):
            events.append('web')
            return [self.sale]
        with patch('profit_compare.scope', return_value=self.items), \
             patch('app.modules.shipment.service._board_amounts',
                   return_value=({1: D('21.40')}, {123: 1}, {})), \
             patch('app.modules.analytics.customer_margin.shipment_costs',
                   return_value=({1: D('18.80')}, {}, {})):
            result, = await reconcile(self.session, [123], fetch, reader=reader)
            self.assertEqual(events, ['api', 'web'])
            self.assertEqual(result['originalDue'], '21.40')

    async def test_invalid_api_page_stops_before_web(self):
        from profit_compare import reconcile
        for ids in ([123, 123], [124]):
            reader = AsyncMock(return_value=dict(has_next=False, items=[dict(order_id=i) for i in ids]))
            with self.assertRaisesRegex(ValueError, '原单接口'):
                await reconcile(self.session, [123], lambda _: self.fail('unexpected web'), reader=reader)

    async def test_report_already_available_no_web(self):
        from profit_compare import reconcile
        self.session.scalars.side_effect = None
        self.session.scalars.return_value = [SimpleNamespace(
            shop_id='a', external_id='123', last_seen_at='snapshot',
            payload=dict(self.sale, outbound='10', shipmentDay='2020-01-01'))]
        reader = AsyncMock(return_value=dict(has_next=False, items=[dict(order_id='123', amount='21.40')]))
        with patch('profit_compare.scope', return_value=self.items), \
             patch('app.modules.shipment.service._board_amounts',
                   return_value=({1: D('21.40')}, {123: 1}, {})), \
             patch('app.modules.analytics.customer_margin.shipment_costs',
                   return_value=({1: D('18.80')}, {}, {})):
            result, = await reconcile(self.session, [123], lambda _: self.fail('unexpected web'), reader=reader)
            reader.assert_awaited_once()
            self.assertEqual(result['source'], 'snapshot')

    async def test_live_supply_order_without_local_snapshot(self):
        from profit_compare import scope
        self.parent.io_date = self.child.io_date
        self.parent.raw = {}
        self.session.execute.return_value = SimpleNamespace(
            all=lambda: [(self.parent, None, 'YT01', 1, False, False)])
        original = dict(status='Sent', shop_id='a', distributor_id='b', order_type='普通订单,供销Plus',
                        paid_at='2020-01-01')
        with patch('app.modules.shipment.service.daily_fee_ids', return_value=set()):
            result = await scope(self.session, [123], skipped={}, originals={'123': original})
            self.assertEqual(result['123'][3], date(2020, 1, 3))
            self.assertEqual(await scope(self.session, [123], skipped={}), {})
            original['distributor_id'] = 'wrong'
            self.assertEqual(await scope(self.session, [123], skipped={}, originals={'123': original}), {})


class CoverageTest(IsolatedAsyncioTestCase):
    async def test_period_scope_and_duplicate_shipments(self):
        from app.main import app
        from sqlalchemy.dialects.postgresql import dialect
        from profit_compare import expected_orders
        session = AsyncMock()
        session.execute.return_value = [(11, 1, True, True, False), (12, 0, True, True, False),
                                        (13, 0, False, False, True), (13, 0, False, False, True)]
        from datetime import datetime, UTC
        with patch('app.core.timebase.today_business', return_value=date(2026,12,21)):
            channels, shared = await expected_orders(session, date(2026, 11, 1), date(2026, 12, 20))
            with self.assertRaises(ValueError):
                await expected_orders(session, date(2026,11,1), date(2026,12,21))
        self.assertEqual(channels, {'11': '供销', '12': '定制', '13': '线下'})
        self.assertEqual(shared, {'13'})
        stmt = session.execute.call_args.args[0].compile(dialect=dialect())
        self.assertIn(datetime(2026,12,20,16,tzinfo=UTC), stmt.params.values())
        self.assertIn(datetime(2026,10,31,16,tzinfo=UTC), stmt.params.values())
        self.assertIn('jst_shipments.io_date >=', str(stmt))
        self.assertIn('jst_shipments.io_date <', str(stmt))
        self.assertNotIn('q_created', str(stmt))
        self.assertNotIn('LIMIT', str(stmt))

    async def test_period_includes_missing_without_web_or_2000_limit(self):
        from profit_compare import coverage
        channels = {str(i): '供销' for i in range(1, 2003)}
        async def check(session, ids, *, skipped):
            self.assertLessEqual(len(ids), 500)
            skipped.update({str(i): '缺有效已存凭证 ' + str(i) for i in ids})
            return []
        with patch('profit_compare.expected_orders', return_value=(channels, {'1'})), \
             patch('profit_compare.reconcile', check):
            result = await coverage(AsyncMock(), date(2026, 1, 1), date(2026, 2, 1))
        self.assertEqual(result['expected'], 2002)
        group = result['byChannel']['供销']
        self.assertEqual(group['reasons'], {'多批出库或共用运单': 1, '缺有效已存凭证': 2001})
        self.assertEqual(group['fields']['gross']['missing'], 2002)
        self.assertIsNone(group['fields']['gross']['reportTotal'])

    async def test_original_gaps_do_not_substitute_payments_for_profits(self):
        from profit_compare import coverage
        channels = {'1': '供销', '2': '供销', '3': '供销', '4': '线下'}
        async def check(session, ids, *, skipped):
            skipped.update({str(i): '缺少可核实的原单' for i in ids})
            return []
        session = AsyncMock()
        with (patch('profit_compare.expected_orders', return_value=(channels, set())),
              patch('profit_compare.reconcile', check),
              patch('app.modules.order.jst_paid.exported_supply_totals',
                    return_value={1:(D(0), D(0)), 2:(D(12), None)}) as totals):
            result = await coverage(session, date(2026,1,1), date(2026,1,2))
        totals.assert_awaited_once_with(session, {1,2,3})
        self.assertEqual(result['supplyOriginalGaps'], {
            '已有应付及实付，仍缺原单': 1, '已有实付，缺应付及原单': 1, '缺原单及有效付款导出凭证': 1})
        self.assertEqual(result['matched'], 0)
        self.assertIsNone(result['byChannel']['供销']['fields']['netSales']['reportTotal'])

    def test_source_coverage_separate_from_crm_and_partial_freight(self):
        from profit_compare import compare_group, coverage_stats
        sale = dict(example(), expenses=None, operatingProfit=None)
        child = dict(sale, oid='124', type='补发订单,供销Plus', refund='0',
                     estimatedFreight=None, shippedCost='18.80', returnedCost='0',
                     salesCost='18.80', gross='-18.80')
        row = dict(oid='123', channel='供销', **compare_group([sale, child], D(0), None, D('47.4')))
        channels = {'123': '供销', '125': '供销', '126': '定制'}
        report = coverage_stats(channels, [row], {'125': '缺支付日期', '126': '缺凭证'})
        metrics = report['byChannel']['供销']['fields']
        self.assertEqual(metrics['salesCost']['crmMissing'], 1)
        self.assertEqual(metrics['salesCost']['reportTotal'], D('21.40'))
        self.assertEqual(metrics['netSales']['reportTotal'], D('0'))
        self.assertEqual(metrics['netSales']['available'], 1)
        self.assertEqual(metrics['estimatedFreight']['missing'], 2)
        self.assertIsNone(metrics['estimatedFreight']['reportTotal'])
        self.assertEqual(report['byChannel']['定制']['matched'], 0)
        with self.assertRaises(ValueError):
            coverage_stats(channels, [row, row], {})


class CostProbeTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from app.main import app
        self.ship = SimpleNamespace(o_id=123, io_id=11, shop_id='a', drp_co_id_from='b',
            io_date=datetime(2020, 1, 3, tzinfo=UTC), order_type='补发订单,供销Plus',
            raw=dict(l_id='YT11', items=[dict(ioi_id=1, sku_id='sku', qty='2')]))
        self.order = dict(order_id='123', order_type=self.ship.order_type, status='Sent',
                          service_case_id='6', service_parent_id='100', shop_id='a', distributor_id='b')
        self.session = AsyncMock()
        self.session.execute.return_value = [(self.ship, self.order, datetime(2020, 1, 1, 17, tzinfo=UTC), False)]
        self.session.scalars.return_value = []
        self.row = dict(io_id=11, o_id=123, status='Confirmed', shop_id='a',
                        items=[dict(ioi_id=1, sku_id='sku', qty=2, cost_price='15.35')])
        self.outbound = AsyncMock(return_value=dict(records=[self.row], has_next=False, page=1))
        self.reader = AsyncMock(return_value=dict(items=[self.order], has_next=False))
        self.proof = dict(example(), type=self.ship.order_type, shippedQty='2', shippedCost='30.70',
                          salesCost='30.70', gross='-30.70', returnedCost='0', refund='0')

    async def probe(self, fetch=None):
        from profit_compare import cost_probe
        return await cost_probe(self.session, [123], self.outbound, self.reader,
                                fetch or (lambda _: self.fail('unexpected browser')))

    async def test_api_first_without_tracking_or_payment(self):
        self.ship.raw.pop('l_id')
        result = await self.probe()
        self.assertEqual(result['matched'][0]['shippedCost'], '30.70')
        self.reader.assert_not_awaited()
        self.session.commit.assert_not_awaited()

    async def test_free_replacement_checks_quantity_and_source_day(self):
        self.row['items'][0]['cost_price'] = None
        def fetch(batch):
            self.assertEqual(batch['start'], '2020-01-03')
            return [self.proof]
        result = await self.probe(fetch)
        self.assertEqual(result['sources'], {'聚胜算': 1})
        self.assertEqual(result['matched'][0]['shippedCost'], '30.70')
        for change in [dict(shippedQty='1'), dict(shippedQty=None), dict(shippedCost='0'),
                       dict(type='补发订单,供销Plus,红冲订单')]:
            with patch.dict(self.proof, change):
                self.assertIn('123', (await self.probe(fetch))['unmatched'])

    async def test_no_web_on_conflicting_api(self):
        self.row['items'][0]['sku_id'] = 'wrong'
        self.assertIn('123', (await self.probe())['unmatched'])
        self.row['currency'] = 'USD'
        with self.assertRaisesRegex(ValueError, '仅支持人民币'):
            await self.probe()
        self.outbound.return_value['records'].append(self.row)
        with self.assertRaisesRegex(ValueError, '重复'):
            await self.probe()

    async def test_same_batch_keeps_cost_from_api_when_report_times_out(self):
        from profit_compare import cost_probe
        from subprocess import TimeoutExpired
        other = SimpleNamespace(**{**vars(self.ship), 'o_id':124, 'io_id':12})
        self.session.execute.return_value.append((other, None, None, False))
        self.outbound.return_value['records'].append(dict(self.row, io_id=12, o_id=124,
                items=[dict(self.row['items'][0], cost_price=None)]))
        self.reader.return_value = dict(items=[], has_next=False)
        def timeout(ids):
            raise TimeoutExpired('private-command', 75)
        with patch('app.modules.order.jst_paid.exported_supply_totals', return_value={124:(D(0), D(0))}):
            result = await cost_probe(self.session, [123,124], self.outbound, self.reader, None, timeout)
        self.assertEqual(result['matched'][0]['shippedCost'], '30.70')
        self.assertTrue(result['paused'])
        self.assertEqual(set(result['unmatched']), {'124'})
        self.assertNotIn('private-command', str(result))

    async def test_currency_conflict_blocks_only_that_order(self):
        from profit_compare import cost_probe
        other = SimpleNamespace(**{**vars(self.ship), 'o_id':124, 'io_id':12})
        self.session.execute.return_value.append((other, None, None, False))
        self.outbound.return_value['records'].append(dict(self.row, io_id=12, o_id=124, currency='USD'))
        result = await cost_probe(self.session, [123,124], self.outbound, self.reader, None)
        self.assertEqual(result['matched'][0]['oid'], '123')
        self.assertEqual(result['unmatched'], {'124': '仅支持人民币'})
        self.reader.assert_not_awaited()

    async def test_subsequent_erp_lookup_cannot_replace_conflicting_api_identity(self):
        self.row.update(order_type='换货订单,供销Plus', drp_co_id_from='another')
        result = await self.probe()
        self.assertFalse(result['matched'])
        self.assertIn('123', result['unmatched'])
        self.reader.assert_not_awaited()

    async def test_existing_proof_or_missing_cost(self):
        self.row['items'][0]['cost_price'] = None
        payload = dict(self.proof, outbound='11', shipmentDay='2020-01-03')
        self.session.scalars.return_value = [SimpleNamespace(
            shop_id='a', external_id='123', last_seen_at='snapshot', payload=payload)]
        self.assertEqual((await self.probe())['matched'][0]['captured'], 'snapshot')
        payload['shippedCost'] = None
        result = await self.probe(lambda _: [self.proof])
        self.assertEqual(result['matched'][0]['captured'], '实时')

    async def test_cost_only_does_not_require_sales(self):
        self.row['items'][0]['cost_price'] = None
        partial = dict(self.proof, gross=None, netSales=None, refund=None, salesCost=None)
        result = await self.probe(lambda _: [partial])
        self.assertEqual(result['matched'][0]['shippedCost'], '30.70')
        self.assertIsNone(result['matched'][0]['salesCost'])
        with self.assertRaises(ValueError):
            review(partial)


    async def test_missing_parts_web_zero_is_evidence_only(self):
        from profit_compare import cost_probe, PARTS_PENDING
        self.ship.raw.update(labels='供应商补发,奇门,山东仓漏发', order_type=self.ship.order_type)
        self.ship.raw['items'][0]['sku_id'] = 'BFPJ'
        self.row.update(labels=self.ship.raw['labels'], order_type=self.ship.order_type)
        self.row['items'][0].update(sku_id='BFPJ', cost_price=None)
        self.session.execute.return_value = [(self.ship, None, None, False)]
        self.reader.return_value = dict(has_next=False, items=[])
        with patch('app.modules.order.jst_paid.exported_supply_totals',
                   return_value={123: (D(0), D(0))}):
            for formula, expected in [('-2.04(0-0-2.04)', True), ('-1(1-0-2)', False)]:
                result = await cost_probe(self.session, [123], self.outbound, self.reader,
                                          None, lambda ids: [['123', formula]])
                self.assertFalse(result['matched'])
                self.assertEqual(bool(result['pendingEvidence']), expected)
                if expected:
                    self.assertEqual(result['unmatched']['123'], PARTS_PENDING)
                    proof = result['pendingEvidence'][0]
                    self.assertEqual(proof['reportedCost'], '0')
                    self.assertIsNone(proof['shippedCost'])
                    self.assertFalse(proof['cached'])
            self.row['items'][0]['cost_price'] = '2'
            self.assertEqual((await self.probe())['matched'][0]['shippedCost'], '4')
        self.session.commit.assert_not_awaited()

    async def test_missing_original_uses_independent_due_and_erp_formula(self):
        from profit_compare import cost_probe
        self.row['items'][0]['cost_price'] = None
        self.session.execute.return_value = [(self.ship, None, None, False)]
        self.reader.return_value = dict(has_next=False, items=[])
        for formula, accepted in [('-20.80(0-18.80-2)', True), ('-2(0-0-2)', False),
                                  ('-19.80(1-18.80-2)', False)]:
            with patch('app.modules.order.jst_paid.exported_supply_totals',
                       return_value={123: (D(0), D(0))}):
                result = await cost_probe(self.session, [123], self.outbound, self.reader,
                                          lambda _: self.fail('unexpected profit report'),
                                          lambda ids: [[str(ids[0]), formula]])
            self.assertEqual(bool(result['matched']), accepted)
            if accepted:
                self.assertEqual(result['matched'][0]['shippedCost'], '18.80')
            else:
                self.assertIn('123', result['unmatched'])


class CostGapsTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from app.main import app
        self.session = AsyncMock()
        self.dates = (date(2026, 11, 1), date(2026, 12, 20))

    async def test_cached_missing_parts_zero_stays_pending_without_lookup(self):
        from profit_compare import cost_gaps, PARTS_PENDING
        raw = dict(order_type='补发订单,供销Plus', labels='供应商补发,金华仓漏发',
                   items=[dict(sku_id='BFPJ', qty=1, cost_price=None)])
        self.session.scalars.return_value = [SimpleNamespace(
            id=1, o_id=2, io_id=3, raw=raw, order_type=raw['order_type'])]
        with (patch('app.modules.shipment.outbound_cost.fee_codes', return_value=set()),
              patch('app.modules.shipment.outbound_cost.web_totals', return_value={1: D(0)}),
              patch('profit_compare.cost_probe') as probe):
            result = await cost_gaps(self.session, *self.dates)
        probe.assert_not_awaited()
        self.assertEqual(result['unmatched'], {'2': PARTS_PENDING})
        self.assertTrue(result['pendingEvidence'][0]['cached'])
        self.assertIsNone(result['byType']['补发']['shippedCost'])

    async def test_only_missing_costs_are_queried_in_batches(self):
        from profit_compare import cost_gaps
        ships = [SimpleNamespace(id=i, io_id=i+100, o_id=i, order_type='普通订单,供销Plus',
                    raw={'items': [dict(sku_id='SKU', qty='1', cost_price=None)]}) for i in range(1, 65)]
        ships[0].raw['items'][0]['cost_price'] = '12.5'
        ships[2].order_type = '补发订单,供销Plus'
        self.session.scalars.return_value = ships
        batches = []
        async def probe(session, ids, *args):
            batches.append(ids)
            return dict(matched=[dict(oid=str(i), outbound=str(i+100), source='聚水潭出库接口',
                                      shippedCost='1.2345') for i in ids if i != 3],
                        unmatched={'3': '数量不一致'} if 3 in ids else {})
        with patch('app.modules.shipment.outbound_cost.fee_codes', return_value=set()), \
             patch('app.modules.shipment.outbound_cost.web_totals', return_value={2: D(0)}), \
             patch('profit_compare.cost_probe', probe):
            result = await cost_gaps(self.session, *self.dates)
        self.assertEqual([len(batch) for batch in batches], [25, 25, 12])
        self.assertEqual(result['missingOrders'], 62)
        self.assertEqual(result['matchedOrders'], 61)
        self.assertEqual(result['unmatched'], {'3': '数量不一致'})
        self.assertEqual(result['byType']['补发']['missing'], 1)
        self.assertEqual(result['byType']['普通']['matched'], 61)
        self.assertEqual(result['byType']['普通']['shippedCost'], D('75.3045'))
        self.session.commit.assert_not_awaited()

    async def test_ambiguous_and_non_cny_not_sent_to_lookup(self):
        from profit_compare import cost_gaps
        ships = [SimpleNamespace(id=i, io_id=i+100, o_id=1 if i < 3 else i, order_type='普通订单,供销Plus',
                    raw={'items': [dict(sku_id='SKU', qty='1', cost_price=None)]}) for i in range(1, 4)]
        ships[2].raw['currency'] = 'USD'
        self.session.scalars.return_value = ships
        with patch('app.modules.shipment.outbound_cost.fee_codes', return_value=set()), \
             patch('app.modules.shipment.outbound_cost.web_totals', return_value={}), \
             patch('profit_compare.cost_probe') as probe:
            result = await cost_gaps(self.session, *self.dates)
        probe.assert_not_awaited()
        self.assertEqual(result['missingOrders'], 1)
        self.assertIn('多批', result['unmatched']['1'])
        self.assertEqual(result['excluded']['仅支持人民币'], 1)

    async def test_real_sqlite_scan_uses_business_days_and_crosses_page_boundary(self):
        from sqlalchemy import create_engine, Column, MetaData, Table
        from sqlalchemy.orm import Session
        from app.modules.shipment.model import JstShipment
        from app.modules.order.jst_order_store import JstOrder
        from profit_compare import cost_gaps

        # 只建本测试的内存表，计算列由夹具显式提供，避免依赖 PostgreSQL 生成表达式。
        engine = create_engine('sqlite:///:memory:')
        self.addCleanup(engine.dispose)
        metadata = MetaData()
        def table(model):
            return Table(model.__tablename__, metadata, *(
                Column(c.name, c.type, primary_key=c.primary_key) for c in model.__table__.columns))
        shipments, orders = table(JstShipment), table(JstOrder)
        metadata.create_all(engine)
        before = datetime(2026, 10, 31, 15, 59, 59)
        first = datetime(2026, 10, 31, 16)
        after = datetime(2026, 12, 20, 16)
        def ship(i, stamp=first, kind='供销Plus', status='Confirmed'):
            return dict(id=i, io_id=1000+i, o_id=i, io_date=stamp, order_type=kind,
                        status=status, raw=dict(items=[dict(qty=1, sku_id='X', cost_price='1')]))
        rows = [ship(i) for i in range(1, 501)]
        rows.extend([ship(501, before), ship(502, after), ship(503, kind='普通订单'),
                     ship(504, status='Delete'), ship(505, kind='普通订单')])
        rows[-1]['raw']['items'][0]['cost_price'] = None
        with engine.begin() as conn:
            conn.execute(shipments.insert(), rows)
            conn.execute(orders.insert(), dict(order_id=505, q_channel='供销分销'))
        with Session(engine) as local:
            async def scalars(stmt):
                return local.scalars(stmt)
            self.session.scalars.side_effect = scalars
            with patch('app.modules.shipment.outbound_cost.fee_codes', return_value=set()), \
                 patch('profit_compare.cost_probe', return_value=dict(matched=[], unmatched={'505': '缺凭证'})) as probe:
                report = await cost_gaps(self.session, *self.dates)
            self.assertEqual(report['scannedShipments'], 501)
            self.assertEqual(report['missingOrders'], 1)
            probe.assert_awaited_once_with(self.session, [505], None, None, None, None)

    async def test_batch_failure_does_not_send_failed_ids_to_browser(self):
        from profit_compare import cost_gaps
        self.session.scalars.return_value = [SimpleNamespace(
            id=k, io_id=k, o_id=k, order_type='供销Plus',
            raw=dict(items=[dict(qty=1, sku_id='sku', cost_price=None)])) for k in range(1, 27)]
        success = dict(oid='26', outbound='26', shippedCost='49.50', source='聚水潭出库接口')
        with patch('app.modules.shipment.outbound_cost.fee_codes', return_value=set()), \
             patch('profit_compare.cost_probe', side_effect=[TimeoutError(),
                 dict(matched=[success], unmatched={})]):
            report = await cost_gaps(self.session, *self.dates)
        self.assertEqual(report['matchedOrders'], 1)
        self.assertEqual(len(report['unmatched']), 25)
        self.assertEqual(report['byType']['普通']['shippedCost'], D('49.50'))

    async def test_local_scan_no_network_or_write(self):
        from profit_compare import cost_gaps
        ship = SimpleNamespace(id=1, o_id=1, io_id=1, shop_id='a', drp_co_id_from='b',
            io_date=datetime(2020, 1, 1, tzinfo=UTC), order_type='普通订单,供销Plus',
            raw=dict(l_id='YT11', items=[dict(ioi_id=1, sku_id='sku', qty='1')]))
        snapshot = dict(status='Sent', shop_id='a', distributor_id='b',
                        order_type=ship.order_type, paid_at='2020-01-01')
        self.session.execute.return_value = [(ship, snapshot, None, False)]
        self.session.scalars.side_effect = [[ship], []]
        with patch('app.modules.shipment.outbound_cost.fee_codes', return_value=set()), \
             patch('profit_compare.web') as web, \
             patch('app.modules.shipment.service._read_page_default') as outbound, \
             patch('app.modules.order.jst_order_store.read_page') as reader:
            report = await cost_gaps(self.session, *self.dates)
        web.assert_not_called()
        reader.assert_not_awaited()
        outbound.assert_not_awaited()
        self.session.commit.assert_not_awaited()
        self.assertEqual(report['unmatched'], {'1': '缺有效已存聚胜算凭证'})

    async def test_stop_retains_preceding_batches(self):
        import subprocess
        from profit_compare import cost_gaps
        self.session.scalars.return_value = [SimpleNamespace(
            id=k, io_id=k, o_id=k, order_type='供销Plus',
            raw=dict(items=[dict(qty=1, sku_id='sku', cost_price=None)])) for k in range(1, 52)]
        first = [dict(oid=str(k), outbound=str(k), shippedCost='1', source='接口') for k in range(1, 26)]
        for error in (RuntimeError('暂停'), subprocess.TimeoutExpired(['private-command'], 210),
                      subprocess.CalledProcessError(1, ['private-command'])):
            with self.subTest(error=type(error).__name__), \
                 patch('app.modules.shipment.outbound_cost.fee_codes', return_value=set()), \
                 patch('profit_compare.cost_probe', side_effect=[
                     dict(matched=first, unmatched={}), error]) as probe:
                result = await cost_gaps(self.session, *self.dates)
                self.assertEqual(probe.await_count, 2)
                self.assertEqual(result['matchedOrders'], 25)
                self.assertEqual(result['reasons'], {'核查暂停，待重查': 26})
                self.assertNotIn('private-command', str(result))


class DiagnosticTest(IsolatedAsyncioTestCase):
    async def test_splits_count_each_order_once_and_keep_other_channels_out(self):
        from app.main import app
        from profit_compare import split_case_counts
        session = AsyncMock()
        returned = dict(type='拒收退货', status='WaitConfirm')
        replaced = dict(type='补发', status='Confirmed')
        session.execute.return_value = [('1', returned), ('1', returned), ('1', replaced),
                                        ('2', replaced), ('3', returned), ('5', None)]
        channels = dict.fromkeys('123456', '供销')
        channels['6'] = '线下'
        skipped = dict.fromkeys('123456', '拆合单缺独立收款或唯一出库凭证')
        self.assertEqual(await split_case_counts(session, channels, skipped),
                         {'退货待确认且有已确认补发': 1, '已确认补发': 1, '退货待确认': 1,
                          '需核对收款、运单或母子单': 1, '其他售后记录': 1})

    def test_missing_detail_is_not_quantity_conflict(self):
        from profit_compare import live_report
        for items, name in [([], '缺出库商品明细'), ([{}], '缺有效实发数量'),
                            ([dict(qty=2)], '实发数量不一致')]:
            ship = SimpleNamespace(raw={'items':items})
            with self.assertRaisesRegex(ValueError, name):
                live_report(dict(example(), shippedQty='1'), (ship, '供销', '', None), False)

    def test_source_cost_gap_is_not_a_refund(self):
        from profit_compare import compare_group, summary
        sale = dict(example(), shippedCost='41000', returnedCost='0', salesCost='38000',
                    netSales='38000', refund='0', gross='0')
        def group(item):
            return dict(channel='线下', **compare_group([item], D(38000), D(41000), D(0)))
        row = group(sale)
        unknown = group(dict(sale, returnedCost=None))
        self.assertEqual(row['evidence'][0]['costDelta'], '3000')
        self.assertIsNone(unknown['evidence'][0]['costDelta'])
        self.assertEqual(row['crm']['gross'], D(-3000))
        self.assertEqual(row['report']['refund'], '0')
        self.assertEqual(summary([row, unknown], {})['reportCostGapGroups'], 1)
