import unittest
from datetime import date, datetime, UTC
from unittest.mock import AsyncMock, patch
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

    def test_scope(self):
        items={str(i):(i,'X',str(i),date(2026,11 if i<26 else 12,1)) for i in range(28)}
        groups=list(sp.batches(items))
        self.assertEqual([len(b['orders']) for b in groups],[25,2,1])
        self.assertTrue(all(b['start']==b['end'] for b in groups))

    async def test_filter(self):
        s=AsyncMock()
        s.execute.return_value=[(123,1,'a','YT123','2026-11-01 01:00:00',None,'CNY','false')]
        self.assertEqual(list(await sp.targets(s,[123])),['123'])
        self.assertIn('{2,100}',str(s.execute.call_args.args[0]))
        s.execute.return_value=[(123,1,'a','YT123','2026-11-01 01:00:00','USD','CNY','false')]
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
