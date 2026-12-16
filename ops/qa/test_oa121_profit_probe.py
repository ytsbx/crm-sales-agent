import json
from decimal import Decimal
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest
from oa121_profit_probe import compare, sample
from app.modules.analytics.customer_margin import margin_report
from app.modules.order.jst_order_store import JstOrder
from app.modules.order.jst_sales_review import save_report
from app.modules.order.jst_after_sales import import_after_sales
from app.modules.product.model import Sku
from app.modules.pricing.model import ProductCost
from app.modules.shipment.model import JstFreightBill
from test_shipment_board import board, _seed, NOW, DAY8


def test_actual_reader_with_fake_table():
    js = (Path(__file__).parents[1]/'jst_paid/sales_report.cjs').read_text()
    reader = js[:js.index('async function main()')]
    assert 'require(' not in reader
    fake = """
    const cells = a => ({cells:a.map(innerText=>({innerText}))})
    const top=Array(10).fill(''), sub=Array(35).fill('')
    top[2]='线上单号';top[3]='内部单号';top[9]='订单利润'
    sub[0]='订单销售数量(扣退)';sub[1]='订单销售金额(扣退)';sub[7]='销售金额(扣退)'
    sub[9]='其中:手动调整收入';sub[34]='退款金额合计'
    const row=Array.from({length:42},(_,i)=>String(i))
    const document={querySelectorAll:()=>[{rows:[cells(top),cells(sub)]},{rows:[cells(row)]}]}
    console.log(JSON.stringify(readReport()))
    """
    result = subprocess.check_output(['node','-e',reader+fake],text=True)
    assert json.loads(result) == [['2','3','7','8','14','16','41']]


def test_cost_is_separate_and_missing_is_unknown():
    records, report, costs = sample()
    rows = compare(records, report, costs)
    assert rows[7173450] == dict(sales=Decimal('90562.50'), cost=Decimal('84812.50'),
                                 report_gross=Decimal('5750.00'))
    assert rows[2]['sales'] is None and rows[2]['report_gross'] is None
    assert compare(records, report, {})[7173450]['report_gross'] is None
    assert compare(records, report*2, costs)[7173450]['sales'] is None
    report[0][-1] = '7'
    assert compare(records, report, costs)[7173450]['sales'] is None


@pytest.mark.anyio
async def test_adjust_refund_and_bill(board, monkeypatch):
    db, session = board
    for model in (Sku, ProductCost, JstFreightBill):
        model.__table__.create(db.get_bind(), checkfirst=True)
    oid = 7173450
    records, report, _ = sample()
    db.add(Sku(id=5, product_id=1, sku_code='SKU-1'))
    db.add(ProductCost(sku_id=5, factory_cost=Decimal('29.50'), effective_from=DAY8.date()))
    payload = dict(records['demo'][oid], amount='90662.50', sales_review={'ref':'demo','version':'v1'})
    db.add(JstOrder(order_id=oid, ordered_at=DAY8, synced_at=NOW, payload=payload))
    await _seed(db, session, 10, owner=8, o_id=oid, l_id='track', pay_amount='90562.50',
                auto_matched_freight='99', items=[dict(ioi_id=101,sku_id='SKU-1',qty='2875',cost_price='29.50',
                    name='demo',sale_amount='90562.50',sale_price='31.50')])
    async def read():
        result = await margin_report(session, date_from=DAY8.date(),date_to=DAY8.date(),
                                     user=SimpleNamespace(data_scope='self',id=8))
        return result['by_shipment'][0]
    for _ in range(2):
        assert await save_report(session, ['demo'],report,{oid:'v1'}) == 1
        db.commit()
    row = await read()
    assert row['sales'] == 90562.50 and row['cost'] == 84812.50
    assert row['gross'] is None and row['freight'] is None
    from datetime import date
    from contextlib import asynccontextmanager
    from app.core import database, timebase
    from app.core.config import settings
    from app.modules.order.jst_freight import sync_previous_month
    from scripts.jst_freight_report import parse_page

    @asynccontextmanager
    async def begin():
        yield session
        db.commit()

    monkeypatch.setattr(database, 'SessionLocal', SimpleNamespace(begin=begin))
    monkeypatch.setattr(timebase, 'today_business', lambda: date(2027,1,5))
    monkeypatch.setattr(settings, 'jst_freight_start', '2026-12-01')
    async def collect(amount, tracking='track', adopted=True):
        def reader(browser, lower, upper):
            assert (lower, upper) == (date(2026,12,1),date(2026,12,31))
            label = '已采用' if adopted else '未采用'
            values = {'发货时间':'2026-12-08','物流单号':tracking,'内部订单号':str(oid),
                      '出库单号':'10','店铺ID':'1001','币种':'CNY','运费':amount,
                      '账单运费支出':f'{amount} {label} 修改运费','快递费自动匹配':'99'}
            return parse_page([dict(key=k,name=k) for k in values],[values],lower,upper)
        await sync_previous_month(reader=reader)
    await collect('99',adopted=False)
    assert (await read())['gross'] is None
    await collect('5',tracking='other')
    assert (await read())['gross'] is None
    for _ in range(2):
        await collect('5')
        assert (await read())['gross'] == 5745
        assert db.query(JstFreightBill).count() == 1
    for _ in range(2):
        await import_after_sales(session,[dict(case_id='33', order_id=str(oid),type='仅退款',
                                 refund_amount='7',status='Confirmed')],captured_at=NOW)
        db.commit()
    row = await read()
    assert row['gross'] == 5738 and row['refund'] == 7

    await collect('6')
    row = await read()
    assert row['gross'] == 5737 and row['cost'] == 84812.50
    await collect('6',adopted=False)
    assert (await read())['gross'] is None


def test_profit_columns_and_duplicate_headers():
    from oa121_profit_probe import check_report
    script = (Path(__file__).parents[1]/'jst_paid/sales_report.cjs').read_text()
    reader = script[:script.index('async function main()')]
    fake = """
    const cells = a => ({cells:a.map(innerText=>({innerText,colSpan:1,rowSpan:1}))})
    const top=Array(11).fill(''), sub=Array(35).fill('')
    top[2]='线上单号';top[3]='内部单号';top[9]='订单利润'
    sub[0]='订单销售数量(扣退)';sub[1]='订单销售金额(扣退)';sub[7]='销售金额(扣退)'
    sub[9]='其中:手动调整收入';sub[34]='退款金额合计'
    sub[11]='销售成本(扣退)';sub[13]='毛利额';sub[25]='毛利额'
    const header=cells(top)
    for(let i=0;i<7;i++)header.cells[i].rowSpan=2
    header.cells[7].colSpan=3;header.cells[8].colSpan=4
    header.cells[9].colSpan=12;header.cells[10].colSpan=16
    const row=Array(42).fill('')
    Object.assign(row,{2:'demo',3:'7173450',7:'2875',8:'90662.50',14:'90562.50',
                       16:'-100.00',41:'0',18:'84,812.50',20:'5,750.00',32:'99'})
    const document={querySelectorAll:()=>[{rows:[header,cells(sub)]},{rows:[cells(row)]}]}
    const out=[readReport(),readReport(true)]
    sub[14]='毛利额';out.push(readReport(true))
    sub[14]='';row[18]='—';out.push(readReport(true))
    row[18]='0.00';out.push(readReport(true))
    header.cells[9].colSpan=10;out.push(readReport(true))
    console.log(JSON.stringify(out))
    """
    legacy, rows, ambiguous, missing, zero, bad = json.loads(subprocess.check_output(
        ['node','-e',reader+fake],text=True))
    records, report, _ = sample()
    assert legacy == report
    assert rows == [dict(review=legacy[0],salesCost='84812.50',grossProfit='5750.00')]
    assert ambiguous[0]['grossProfit'] is None and missing[0]['salesCost'] is None
    assert zero[0]['salesCost'] == '0.00'
    assert bad[0]['salesCost'] is None and bad[0]['grossProfit'] is None
    assert check_report(records, rows)[7173450]['report_gross'] == Decimal('5750')
    assert check_report(records, rows)[2] is None
    for invalid in [rows*2,missing,ambiguous,zero,bad]:
        assert check_report(records, invalid)[7173450] is None
    formatted = [dict(rows[0],review=['demo','7173450','2,875','90,662.50','90,562.50','-100.00','0'])]
    assert check_report(records, formatted)[7173450]['report_cost'] == Decimal('84812.50')
    records['demo'][7173450]['currency'] = 'USD'
    assert check_report(records, rows)[7173450] is None
