from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import profit_archive as archive
from supply_profit import FIELDS, KIND


class ArchiveTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from app.main import app
        self.captured = datetime.now(UTC)
        self.session = AsyncMock()
        self.ship = SimpleNamespace(id=1, io_id=11, o_id=123, shop_id='a',
            drp_co_id_from='b', order_type='普通订单,供销Plus', raw_digest='abc',
            raw={'items': [{'qty': 2}], 'currency': 'CNY'})
        self.targets = {'123': (self.ship, '供销', 'YT01', date(2026, 11, 1))}
        self.row = dict(dict.fromkeys(FIELDS, '0'), oid='123', ref='M5',
                        type=self.ship.order_type, shippedQty='2')
        self.session.scalars.return_value = [self.ship]
        self.session.scalar.side_effect = [None, 42]

    async def save(self, rows=None, current=None, channel='供销', when=None):
        with patch.object(archive.pc, 'scope', return_value=self.targets if current is None else current):
            return await archive.save_evidence(self.session, channel, self.targets,
                                               [self.row] if rows is None else rows, when or self.captured)

    async def test_only_archive_with_freshness_guards(self):
        for channel in ('供销', '线下', '定制'):
            self.session.scalar.side_effect = [None, 42]
            self.ship.order_type = self.row['type'] = '普通订单,供销Plus' if channel == '供销' else '普通订单'
            self.targets['123'] = (self.ship, channel, 'YT01', date(2026, 11, 1))
            self.assertEqual(await self.save(channel=channel), ['123'])
            sql = self.session.scalar.call_args.args[0].compile()
            self.assertIn('INSERT INTO external_records', str(sql))
            self.assertIn('external_records.last_seen_at <', str(sql))
            self.assertEqual(sql.params['object_type'], KIND)
            self.assertEqual(sql.params['payload']['outbound'], '11')
            self.assertEqual(sql.params['payload']['shipmentDay'], '2026-11-01')
        from sqlalchemy.dialects.postgresql import dialect
        check = str(self.session.scalars.call_args.args[0].compile(dialect=dialect()))
        for guard in ('FOR SHARE OF', 'jst_orders.synced_at <=', 'jst_shipments.updated_at <='):
            self.assertIn(guard, check)
        self.session.commit.assert_not_awaited()

    async def test_no_overwrite(self):
        self.session.scalar.side_effect = [None, None]
        self.assertEqual(await self.save(), [])

    async def test_invalid_batch_or_currency(self):
        for kwargs in (dict(rows=[]), dict(rows=[self.row]*2), dict(channel='定制'),
                       dict(when=datetime.now()), dict(when=self.captured - timedelta(days=8)),
                       dict(when=self.captured + timedelta(days=1))):
            with self.assertRaises(ValueError):
                await self.save(**kwargs)
        self.ship.raw['currency'] = 'USD'
        with self.assertRaisesRegex(ValueError, '人民币'):
            await self.save()
        self.session.scalar.assert_not_awaited()

    async def test_changed_state(self):
        self.session.scalars.return_value = []
        with self.assertRaisesRegex(ValueError, '出库已变化'):
            await self.save()
        self.session.scalars.return_value = [self.ship]
        self.session.scalar.side_effect = [42, None, None]
        with self.assertRaisesRegex(ValueError, '售后'):
            await self.save()
        with self.assertRaisesRegex(ValueError, '范围'):
            await self.save(current={})
        with self.assertRaisesRegex(ValueError, '身份'):
            await self.save(current={'123': (self.ship, '供销', 'OTHER', date(2026, 11, 1))})
        self.assertEqual(self.session.scalar.await_count, 3)

    async def test_bad_last_order_cannot_partially_write(self):
        child = SimpleNamespace(**{**vars(self.ship), 'id': 2, 'io_id': 22, 'o_id': 124})
        self.targets['124'] = (child, '供销', 'YT02', date(2026, 11, 1))
        self.session.scalars.return_value = [self.ship, child]
        for change in (dict(shippedQty='1'), dict(gross=None), dict(type='红冲订单,供销Plus')):
            self.session.scalar.side_effect = [None]
            with self.assertRaises(ValueError):
                await self.save(rows=[self.row, dict(self.row, oid='124', **change)])
        self.assertEqual(self.session.scalar.await_count, 3)

    async def test_same_quantity_different_goods_without_digest(self):
        self.ship.raw_digest = None
        self.ship.raw['items'][0]['sku_id'] = 'A'
        new = SimpleNamespace(**{**vars(self.ship), 'raw': {'items': [{'qty': 2, 'sku_id': 'B'}]}})
        self.session.scalars.return_value = [new]
        with self.assertRaisesRegex(ValueError, '身份'):
            await self.save(current={'123': (new, *self.targets['123'][1:])})
        self.assertEqual(self.session.scalar.await_count, 1)

    async def test_conflicting_outbound_snapshot_never_written(self):
        for field, value in (('o_id', 999), ('io_id', 99), ('shop_id', 'x'),
                             ('drp_co_id_from', 'x'), ('l_id', 'OTHER'), ('status', 'Delete'),
                             ('order_type', '红冲订单,供销Plus')):
            with self.subTest(field=field), patch.dict(self.ship.raw, {field: value}):
                self.session.scalar.side_effect = [None, 42]
                with self.assertRaisesRegex(ValueError, '身份'):
                    await self.save()
        self.session.scalar.assert_not_awaited()

    async def test_in_place_refresh_can_change_sku_without_changing_total(self):
        self.ship.raw.update(o_id=123, io_id='11', shop_id='a', l_id='YT01',
                             drp_co_id_from='b', status='Confirmed', order_type=self.ship.order_type)
        self.ship.raw['items'][0]['sku_id'] = 'A'
        async def refresh(stmt):
            self.ship.raw['items'][0]['sku_id'] = 'B'
            return [self.ship]
        self.session.scalars.side_effect = refresh
        with self.assertRaisesRegex(ValueError, '身份'):
            await self.save()
        self.assertEqual(self.session.scalar.await_count, 1)
