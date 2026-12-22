from datetime import datetime
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from profit_split import verified_splits


class SplitTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from app.main import app
        from app.modules.integration.model import ExternalRecord
        from app.modules.order.jst_order_store import JstOrder
        from app.modules.shipment.model import JstShipment, JstShipmentItem
        from sqlalchemy import create_engine, Column, MetaData, Table
        from sqlalchemy.orm import Session
        engine = create_engine('sqlite:///:memory:')
        self.addCleanup(engine.dispose)
        metadata = MetaData()

        def table(model, fields=None):
            return Table(model.__tablename__, metadata, *(
                Column(c.name, c.type, primary_key=c.primary_key) for c in model.__table__.columns
                if not fields or c.name in fields))

        self.ships = table(JstShipment)
        table(JstShipmentItem)
        self.orders = table(JstOrder)
        self.service = table(ExternalRecord, {'id', 'system_type', 'object_type', 'order_key'})
        metadata.create_all(engine)
        self.db = Session(engine)
        self.addCleanup(self.db.close)
        self.session = AsyncMock()
        self.session.execute.side_effect = self.db.execute
        self.session.scalars.side_effect = self.db.scalars
        self.data = dict(status='Sent', order_type='普通订单,供销Plus', shop_id='a',
                         distributor_id='b', amount='20', paid_amount='20', is_split=True,
                         paid_at='2020-01-01', source_group='x', split_receipt='p', split_tracking='YT1')
        self.insert(1, self.data)
        self.outbound(1, 1, 'YT1')

    def insert(self, oid, data):
        self.db.execute(self.orders.insert(), dict(order_id=oid, payload=data,
            q_split_receipt=data.get('split_receipt'), q_source_group=data.get('source_group'),
            q_original_order_id=data.get('original_order_id'), q_service_parent_id=data.get('service_parent_id')))

    def outbound(self, pk, oid, tracking):
        self.db.execute(self.ships.insert(), dict(id=pk, io_id=pk+100, o_id=oid,
            shop_id='a', drp_co_id_from='b', order_type='普通订单,供销Plus', status='Confirmed',
            io_date=datetime(2020, 1, 2), raw={'l_id': tracking}, q_l_id=tracking))

    async def test_independent_receipts_and_duplicate_outside_selection(self):
        self.insert(2, dict(self.data, split_receipt='p2', split_tracking='YT2'))
        self.outbound(2, 2, 'YT2')
        self.assertEqual(await verified_splits(self.session, [1, '2', 1]), {'1', '2'})
        self.insert(3, dict(self.data, source_group='other', split_tracking='YT3'))
        self.assertEqual(await verified_splits(self.session, [1, 2]), {'2'})
        self.session.commit.assert_not_awaited()

    async def test_mixed_or_unverified(self):
        for change in (dict(merged_split=True), dict(is_merge=True), dict(original_order_id=999),
                       dict(service_case_id='c'), dict(service_parent_id='9'), dict(replacement_only=True),
                       dict(unsupported_currency=True), dict(currency='USD'), dict(order_id=7), dict(paid_amount='999'), dict(amount='0', paid_amount='0'),
                       dict(distributor_id='other'), dict(split_tracking='YT0'), dict(split_receipt=None),
                       dict(order_type='红冲订单,供销Plus'), dict(payment_conflict=True), dict(paid_at=None)):
            self.db.execute(self.orders.update().values(payload=dict(self.data, **change)))
            self.assertFalse(await verified_splits(self.session, [1]), change)

    async def test_nonunique_or_after_sale(self):
        for action in (lambda: self.outbound(2, 1, 'YT2'), lambda: self.outbound(2, 2, 'YT1'),
                       lambda: self.insert(2, {'original_order_id': 1}),
                       lambda: self.insert(2, {'service_parent_id': '1'}),
                       lambda: self.db.execute(self.service.insert(), dict(id=1, system_type='jushuitan',
                           object_type='order_after_sale', order_key='1'))):
            with self.db.begin_nested() as tx:
                action()
                self.assertFalse(await verified_splits(self.session, [1]))
                tx.rollback()

    async def test_conflicting_outbound_raw_must_not_certify_split(self):
        self.insert(2, dict(self.data, split_receipt='p2', split_tracking='YT2'))
        self.outbound(2, 2, 'YT2')
        for change in (dict(order_type='红冲订单,供销Plus'), dict(o_id=2), dict(io_id=102)):
            with self.subTest(change=change):
                self.db.execute(self.ships.update().where(self.ships.c.id == 1).values(
                    raw=dict(l_id='YT1', **change)))
                self.assertEqual(await verified_splits(self.session, [1, 2]), {'2'})

    async def test_malformed_order_type_isolated(self):
        self.db.execute(self.orders.update().values(payload=dict(self.data, order_type=['普通订单'])))
        self.assertFalse(await verified_splits(self.session, [1]))
