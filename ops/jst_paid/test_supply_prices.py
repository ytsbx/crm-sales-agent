import unittest
from decimal import Decimal

from supply_prices import compare


class SupplyPrices(unittest.TestCase):
    def setUp(self):
        self.batch = dict(id='123', codes=['A'])
        self.refs = {'A': ('Q1', Decimal('40'))}
        self.row = dict(sku='A', available=True, price='36.50')

    def test_price_before_order(self):
        self.assertEqual(compare(self.batch,dict(id='123',items=[self.row]),self.refs),
                         [('Q1','A',Decimal('40'),Decimal('36.50'),Decimal('3.50'))])
        for change in [dict(price='40'),dict(price='41'),dict(available=False)]:
            self.assertEqual(compare(self.batch,dict(id='123',items=[dict(self.row,**change)]),self.refs),[])

    def test_reject_mismatch(self):
        for reply in [dict(id='321',items=[self.row]),dict(id='123',items=[]),
                      dict(id='123',items=[self.row,self.row]),
                      dict(id='123',items=[dict(self.row,price='USD 10')]),
                      dict(id='123',items=[dict(self.row,sku='B')])]:
            with self.assertRaises(ValueError):
                compare(self.batch,reply,self.refs)


class SupplyAlert(unittest.IsolatedAsyncioTestCase):
    async def test_recipients_precision_and_repeat(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from app.main import app
        from app.modules.order import distribution_alerts
        from app.modules.notification import service
        from supply_prices import alert
        session = AsyncMock()
        session.scalars.return_value = [5]
        quote = SimpleNamespace(id=10,owner_id=4)
        key = ('123', '测试分销商', 3)
        rows = [('Q1','A',Decimal('40'),Decimal('36.5001'),Decimal('3.4999'))]
        with patch.object(service, 'channel_settings', AsyncMock(return_value={'inapp_enabled':True})), \
             patch.object(service, 'notify', AsyncMock()) as notify, \
             patch.object(distribution_alerts, '_owner_scope', AsyncMock(return_value=[4])) as scope:
            session.scalar.side_effect = [quote,None,None]
            self.assertEqual(await alert(session,key,rows),2)
            self.assertEqual({c.kwargs['user_id'] for c in notify.await_args_list},{4,5})
            kw = notify.await_args.kwargs
            self.assertIn('3.4999',kw['content'])
            self.assertEqual(kw['channel_settings_override'],{'inapp_enabled':True})
            session.scalar.side_effect = [quote,kw['content'],kw['content']]
            self.assertEqual(await alert(session,key,rows),0)
            scope.return_value = []
            session.scalar.side_effect = [quote,None]
            self.assertEqual(await alert(session,key,rows),1)
            self.assertEqual(notify.await_args.kwargs['user_id'],5)
