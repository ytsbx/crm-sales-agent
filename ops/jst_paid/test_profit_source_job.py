from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock,patch
from datetime import date
import profit_source as src
from test_profit_missing import shipment
from test_supply_profit import example


class Source(IsolatedAsyncioTestCase):
    def setUp(self):
        from app.main import app
        self.ship=shipment(123)
        self.ship._source_totals=('10','10')
        self.target=(self.ship,'供销','YT123',date(2026,11,2))
        self.row=dict(example(),shippedQty='1')

    def test_valid(self):
        r=src.evidence(self.row,self.target)
        self.assertTrue(r['originalPending'] and r['sourceOnly'])
        self.assertEqual(r['estimatedFreight'],'17.7684')
        self.assertNotEqual(src.KIND,'shipment_profit_review')

    def test_rejections(self):
        for change in [dict(oid='124'),dict(type='普通订单,供销Plus,红冲订单'),
                       dict(shippedQty='2'),dict(gross='10'),dict(type='普通订单')]:
            with self.assertRaises(ValueError):
                src.evidence(dict(self.row,**change),self.target)
        self.ship.so_id='OTHER'
        with self.assertRaises(ValueError):
            src.evidence(self.row,self.target)

    async def test_gap(self):
        with self.assertRaises(ValueError):
            await src.archive(None,{},False,{'orders':[{'oid':'123'}]},[],None)

    async def test_due(self):
        self.ship.pay_amount=20
        with patch.object(src.pm,'eligible_shipments',AsyncMock(return_value=({123:self.ship},{}))),patch(
                'app.modules.order.jst_paid.exported_supply_totals',AsyncMock(return_value={123:(10,10)})):
            self.assertEqual(await src.candidates(None,[123],False),{})

    async def test_empty_batch_retry_once(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        reader=AsyncMock(return_value=[])
        targets={i:(1,'供销','YT'+i,date(2026,11,1)) for i in ['1','2']}
        with TemporaryDirectory() as d, patch.object(src.daily,'RETRY_DIR',Path(d)), \
                patch.object(src.daily,'check_capacity'), patch.object(src.daily.asyncio,'create_subprocess_exec'), \
                patch.object(src.daily.pb,'close'),patch.object(src.daily.pb,'read',reader):
            remaining=await src.daily.process(None,targets,{},archive=src.archive)
        self.assertEqual(remaining,{'1','2'})
        self.assertEqual(reader.await_count,2)

    async def test_isolate_failed_original(self):
        async def read(ships,reader):
            if 3 in ships:
                raise ValueError('failed')
            return {'4':{}} if 4 in ships else {}
        with patch.object(src.pm,'find_originals',read),patch.object(src.asyncio,'sleep',AsyncMock()):
            self.assertEqual(await src.read_groups(dict.fromkeys(range(1,10)),None),({'4':{}},['3']))

    async def test_separate_orders_same_tracking(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        targets={i:(self.ship,'线下','YT12',date(2026,11,1)) for i in ['1','2']}
        reader=AsyncMock(side_effect=[[{'oid':'1'}],[{'oid':'2'}]])
        save=AsyncMock(side_effect=[{'1'},{'2'}])
        with TemporaryDirectory() as d, patch.object(src.daily,'RETRY_DIR',Path(d)), \
                patch.object(src.daily,'check_capacity'),patch.object(src.daily.asyncio,'create_subprocess_exec'), \
                patch.object(src.daily.pb,'close'),patch.object(src.daily.pb,'read',reader):
            self.assertFalse(await src.daily.process(None,{},targets,archive=save,internal_ids=True))
        for index,call in enumerate(reader.await_args_list,1):
            self.assertTrue(call.args[1]['byOid'])
            self.assertEqual(call.args[1]['orders'],[dict(oid=str(index),offline=True)])
