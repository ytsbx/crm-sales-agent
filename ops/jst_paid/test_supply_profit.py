import unittest
from datetime import date, datetime, UTC
from unittest.mock import AsyncMock, MagicMock, patch
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import json
import subprocess
import supply_profit as sp


def example():
    return dict(dict.fromkeys(sp.FIELDS,'0.00'), oid='123',ref='M5',type='普通订单,供销Plus',
                shippedCost='34.60',returnedCost='32.00',salesCost='2.60',gross='-2.60',
                estimatedFreight='17.7684',expenses='17.77',operatingProfit='-20.37',
                refund='47.40',postRefund='47.40')


class Tests(unittest.IsolatedAsyncioTestCase):
    def test_report(self):
        r=sp.review(example())
        self.assertEqual(r['estimatedFreight'],'17.7684')
        self.assertTrue(all(float(x)==0 for x in r['checks'].values()))
        self.assertEqual(sp.review(dict(example(),salesCost='0'))['checks']['costDelta'],'2.60')
        self.assertTrue(sp.review(dict(example(),type='普通订单,供销Plus,红冲订单'))['reversal'])
        for change in [dict(netSales=None),dict(gross='NaN'),dict(oid='[多]123'),dict(type='普通订单')]:
            with self.assertRaises(ValueError):
                sp.review(dict(example(),**change))

    def test_optional_fees_do_not_block_product_margin(self):
        for missing in ('expenses', 'operatingProfit', 'estimatedFreight'):
            checked = sp.review(dict(example(), **{missing: None}))
            self.assertIsNone(checked[missing])
            self.assertEqual(checked['gross'], '-2.60')
            if missing != 'estimatedFreight':
                self.assertNotIn('operatingDelta', checked['checks'])
        for field in ('netSales', 'refund', 'salesCost', 'gross'):
            with self.assertRaises(ValueError):
                sp.review(dict(example(), **{field: None}))
        with self.assertRaises(ValueError):
            sp.review(dict(example(), expenses='invalid'))

    def test_scope(self):
        items={str(i):(i,'X',str(i),date(2026,11 if i<26 else 12,1)) for i in range(28)}
        groups=list(sp.batches(items))
        self.assertEqual([len(b['orders']) for b in groups],[25,2,1])
        self.assertTrue(all(b['start']==b['end'] for b in groups))

    async def test_filter(self):
        s=AsyncMock()
        s.execute.return_value=[(123,1,'a','YT123','2026-11-01 01:00:00',None,'CNY','false',date(2026,11,1))]
        self.assertEqual(list(await sp.targets(s,[123])),['123'])
        self.assertIn('{2,100}',str(s.execute.call_args.args[0]))
        s.execute.return_value=[(123,1,'a','YT123',None,None,'CNY','false',date(2026,11,1))]
        items = await sp.targets(s)
        self.assertEqual(items["123"][-1], "ordered")
        self.assertEqual(next(sp.batches(items))["start"], "2026-10-02")
        sql = str(s.execute.call_args.args[0])
        for updated in ('o.synced_at', 's.updated_at', 'a.changed'):
            self.assertIn(updated+' > e.last_seen_at', sql)
        self.assertIn("interval '7 days'", sql)
        s.execute.return_value=[(123,1,'a','YT123','2026-11-01 01:00:00','USD','CNY','false',date(2026,11,1))]
        with self.assertRaises(ValueError):
            await sp.targets(s,[123])

    async def test_save(self):
        from app.main import app
        s=AsyncMock()
        ids={'123':(1,'shop','YT00',date(2026,11,1))}
        with patch.object(sp,'targets',AsyncMock(return_value=ids)):
            for rows,n in [([example()],1),([example()]*2,0),([dict(example(),oid='5')],0)]:
                self.assertEqual(await sp.save(s,ids,rows,datetime.now(UTC)),n)
            self.assertEqual(s.scalar.await_count,1)
            self.assertIn('ON CONFLICT',str(s.scalar.call_args.args[0]))
            self.assertEqual(await sp.save(s,{'123':(2,'shop','YT01',date.today())},[example()],datetime.now(UTC)),0)

    async def test_only_saved_replacements_queue_roots(self):
        from app.main import app
        s = AsyncMock()
        ids = {"123": (1, "shop", "YT00", date(2026,11,1), "ordered")}
        rows = [dict(example(), type="补发订单,供销Plus")]
        with patch.object(sp, "targets", AsyncMock(return_value=ids)):
            s.scalar.side_effect = [None, 5]
            self.assertEqual(await sp.save(s, ids, rows, datetime.now(UTC)), 0)
            s.execute.assert_not_awaited()
            self.assertEqual(await sp.save(s, ids, rows, datetime.now(UTC)), 1)
            self.assertEqual(s.execute.await_args.args[1], {"ids":[123]})

    def test_invalid_report_does_not_discard_valid_siblings(self):
        expected = {str(k): (k, 'shop', f'YT{k}', date(2026, 11, 1)) for k in (123, 124)}
        rows = [dict(example(), oid='124', salesCost=None), dict(example(), expenses=None)]
        valid, rejected = sp.validated_reports(rows, expected, expected)
        self.assertEqual(list(valid), ['123'])
        self.assertEqual(rejected, ['124'])
        self.assertIsNone(valid['123']['expenses'])
        self.assertEqual(sp.validated_reports(rows * 2, expected, expected), ({}, []))
        self.assertEqual(sp.validated_reports([example()], expected, expected), ({}, []))

    async def run_scheduled(self, responses, save_result=1, clock=None):
        from app.main import app
        from app.core import database
        items = {str(k): (k, 'shop', f'YT{k}', date(2026, 11, 1)) for k in (123, 124)}
        browser = [r if isinstance(r, Exception) else SimpleNamespace(stdout=json.dumps(r))
                   for r in responses]
        self.saved = AsyncMock(return_value=save_result)
        with TemporaryDirectory() as root, patch('run.RETRY_DIR', sp.Path(root)), \
             patch.object(database, 'SessionLocal', MagicMock()), \
             patch.object(database, 'engine', AsyncMock()), \
             patch.object(sp, 'targets', AsyncMock(return_value=items)), \
             patch.object(sp, 'time') as timer, patch.object(sp, 'save', self.saved), \
             patch('resource_guard.check_capacity') as capacity, \
             patch.object(sp.subprocess, 'run', side_effect=browser) as query:
            timer.monotonic.side_effect = clock or [0]*5
            self.capacity, self.query = capacity, query
            await sp.main([])

    async def test_incomplete_batch_rechecks_every_order(self):
        combined = dict(example(), shippedCost='49.50')
        first = dict(example(), shippedCost='18.80')
        second = dict(example(), oid='124', shippedCost='30.70')
        await self.run_scheduled([[combined], [first], [second]])
        self.assertEqual(self.capacity.call_count, 3)
        self.assertEqual([call.args[2] for call in self.saved.await_args_list], [[first], [second]])
        self.assertEqual([[o['oid'] for o in json.loads(c.kwargs['input'])['orders']]
                          for c in self.query.call_args_list], [['123', '124'], ['123'], ['124']])

    async def test_scheduler_never_claims_partial_success(self):
        for responses, clock, writes in [
            ([[], [], [dict(example(), oid='124')]], None, 1),
            ([[example(), dict(example(), oid='124')]], None, 1),
            ([[]], [0, 1, 725], 0),
            ([subprocess.TimeoutExpired('report', 75)], None, 0),
        ]:
            with self.assertRaisesRegex(RuntimeError, '未完成'):
                await self.run_scheduled(responses, clock=clock)
            self.assertEqual(self.saved.await_count, writes)
            self.assertEqual(self.capacity.call_count, len(responses))

    def test_browser(self):
        subprocess.run(['node','-e',"""
        const assert=require('node:assert/strict')
        const {readEvidence,validate,matched}=require('./supply_profit.cjs')
        const top=(innerText,rowSpan=2,colSpan=1)=>({innerText,rowSpan,colSpan})
        const header=[top('内部单号'),top('线上单号'),top('订单类型'),top('发货前退款',1),top('发货后退款',1),top('订单费用',1)]
        const leaves=['退回成本','退回成本','快递费(自动匹配)'].map(x=>top(x,1))
        const row=['123','M5','普通订单,供销Plus','1','2','17.7684'].map(x=>top(x,1))
        global.document={querySelectorAll:()=>[{rows:[{cells:header},{cells:leaves}]},{rows:[{cells:row}]}]}
        const r=readEvidence()[0], orders=[{oid:'123',tracking:'YT123'}]
        assert.equal(r.returnedCost,'2')
        assert.equal(r.estimatedFreight,'17.7684')
        assert.equal(r.netSales,null)
        assert.equal(matched(orders,[r]).length,1)
        for(const rows of [[r,r],[{...r,oid:'[多]123'}],[{...r,oid:'124'}]])assert.deepEqual(matched(orders,rows),[])
        assert.throws(()=>validate({start:'2026-11-01',end:'2026-11-20',orders:orders.concat(orders)}))
        const offline=[{...orders[0],offline:true}]
        const ordinary={...r,type:'普通订单'}
        assert.deepEqual(matched(orders,[ordinary]),[])
        assert.deepEqual(matched(offline,[r]),[])
        assert.deepEqual(matched(offline,[ordinary]),[ordinary])
        assert.deepEqual(matched(offline,[ordinary,ordinary]),[])
        row.pop();assert.throws(()=>readEvidence())
        """],check=True,cwd=sp.Path(sp.__file__).parent)
