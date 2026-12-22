from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from profit_missing import find_originals, inspect
from test_supply_profit import example


def page(items=(), more=False, **extra):
    return dict(items=list(items), has_next=more, **extra)


def shipment(oid, ref=None):
    return SimpleNamespace(o_id=oid, io_id=oid+100, so_id=ref, shop_id='A', drp_co_id_from='D',
        order_type='普通订单,供销Plus', pay_amount=None, io_date=datetime(2021, 1, 30, tzinfo=UTC),
        raw=dict(l_id=f'YT{oid}', items=[dict(ioi_id=12, sku_id='A', qty=1)]))


class MissingTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from app.main import app
        self.session = AsyncMock()
        self.session.scalars.return_value = [shipment(123)]
        self.totals = patch('app.modules.order.jst_paid.exported_supply_totals',
                            return_value={123: (Decimal(7), Decimal(8))})
        self.totals.start()
        self.addCleanup(self.totals.stop)

    async def test_online_siblings_never_substitute_for_target(self):
        ships = {i:shipment(i, 'X') for i in [1, 2, 3]}
        reader = AsyncMock(side_effect=[page([dict(order_id=1)]),
            page([dict(order_id=9, online_order_no='X')], True),
            page([dict(order_id=2, online_order_no='X')]), page(checked_ids=[3])])
        self.assertEqual(set(await find_originals(ships, reader)), {'1','2'})
        self.assertEqual(reader.await_args_list[-1].args[0], {'verify_o_ids':[3]})
        self.assertEqual(reader.await_args_list[2].args[0]['page_index'], 2)

    async def test_incomplete_or_wrong_api_scope_blocks_browser(self):
        fetch = Mock()
        for bad in [page(checked_ids=[]), page([dict(order_id=9)], checked_ids=[123]),
                    page(more=True, checked_ids=[123])]:
            with self.assertRaises(ValueError):
                await inspect(self.session, [123], AsyncMock(side_effect=[page(),bad]), fetch)
        fetch.assert_not_called()

    async def test_report_is_source_only_not_a_payment_or_matched_profit(self):
        reader = AsyncMock(side_effect=[page(), page(checked_ids=[123])])
        fetch = Mock(return_value=[dict(example(), shippedQty='1')])
        result = await inspect(self.session,[123],reader,fetch)
        item, = result['sourceOnly']
        self.assertEqual(item['jstDue'], '8')
        self.assertEqual(item['jstPaid'], '7')
        self.assertEqual(item['profitReport']['netSales'], '0.00')
        self.assertNotIn('matched', result)
        self.assertEqual(fetch.call_args.args[0]['orders'], [dict(oid='123', tracking='YT123')])
        self.session.commit.assert_not_awaited()

    async def test_quantity_currency_and_merged_reports_blocked(self):
        for report in [[], [dict(example(),shippedQty='2')], [example(),example()],
                       [dict(example(),shippedQty='1',type='普通订单,供销Plus,红冲订单')]]:
            reader = AsyncMock(side_effect=[page(),page(checked_ids=[123])])
            result = await inspect(self.session,[123],reader,Mock(return_value=report))
            self.assertFalse(result['sourceOnly'])
        self.session.scalars.return_value[0].raw['currency'] = 'USD'
        reader, fetch = AsyncMock(), Mock()
        result = await inspect(self.session,[123],reader,fetch)
        self.assertEqual(result['unmatched']['123'],'仅支持人民币')
        reader.assert_not_awaited()
        fetch.assert_not_called()

    async def test_source_only_queue_is_separate_and_resumable(self):
        from profit_candidates import candidates
        from datetime import date
        args = (self.session, date(2021,1,1), date(2021,1,31))
        with patch('profit_compare.expected_orders', return_value=({'123':'供销','124':'供销'}, set())), \
             patch('profit_compare.reports', side_effect=AssertionError):
            page1 = await candidates(*args,'供销', limit=1, missing_originals=True)
            self.assertEqual(page1, dict(ids=[123], scanned=1, nextAfter=123))
            self.session.scalars.return_value = [shipment(124)]
            page2 = await candidates(*args,'供销', after=123, missing_originals=True)
            self.assertEqual(page2['ids'], [])
            with self.assertRaises(ValueError):
                await candidates(*args,'线下', missing_originals=True)

    async def test_uncertain_first_page_is_not_proof_of_absence(self):
        for invalid in [dict(items=[]), dict(items=[],has_next=None), dict(items=[{}],has_next=False)]:
            reader = AsyncMock(return_value=invalid)
            fetch = Mock()
            with self.assertRaises(ValueError):
                await inspect(self.session, [123], reader, fetch)
            reader.assert_awaited_once()
            fetch.assert_not_called()
