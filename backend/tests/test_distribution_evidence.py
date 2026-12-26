from decimal import Decimal
from types import SimpleNamespace

import pytest
from openpyxl import Workbook
from app.modules.analytics.customer_orders import customer_orders
from app.modules.order.distribution_evidence import FIELDS, ingest, lookup, verified
from app.modules.order.jst_paid import ingest_export
from app.modules.order.jst_order_store import JstOrder
from app.modules.quote.model import QuoteItem
from test_shipment_ledger import ledger, row, svc, NOW

SAMPLE = dict(zip(FIELDS,[700,'1001','2026-12-08 10:00:00',78.5,42,None,'普通订单,供销+',
                          'SKU-1',1,36.5,36.5,'否',None]))
PROOF = dict(field='_jt_cell _jt_cell_orderProfit',formula='17.2(78.5-30.7-30.6)')


@pytest.mark.anyio
async def test_web_price_and_freight(ledger,tmp_path):
    db,session=ledger
    for m in (JstOrder,QuoteItem):
        m.__table__.create(db.get_bind(),checkfirst=True)
    ship,_=await svc.upsert_shipment(session,row(1,o_id=700,order_type='普通订单,供销Plus',
        items=[dict(ioi_id=11,sku_id='SKU-1',qty=1,sale_price=None,sale_amount=None,cost_price=30.7)]),now=NOW)
    ship.customer_id=31
    db.flush()
    path=tmp_path/'order.xlsx'
    w=Workbook()
    w.active.append(FIELDS+['已付金额'])
    w.active.append([*SAMPLE.values(),78.5])
    w.save(path)
    await ingest_export(session,path)
    assert await ingest(session,path,[700],{'700':PROOF},dry=True)=={700}
    assert not await lookup(session,[700])
    for _ in range(2):
        assert await ingest(session,path,[700],{'700':PROOF})=={700}
    assert db.get(JstOrder,700) is None
    assert (await lookup(session,[700]))[700]['items'][0]['price']=='36.5'
    from app.modules.analytics.customer_orders import order_prices
    *_, times, rates = await order_prices(session,[700],31,None,True)
    assert '700' in times and rates['700']['SKU-1']==[Decimal('36.5')]
    detail=dict(created='2026-12-08',io_id='1',net_sales='78.50',cost='30.70',gross=None,freight=None)
    async def report():
        return (await customer_orders(session,[ship],[detail],31,None,SimpleNamespace(has=lambda k:False)))['distribution_fees']
    fees=await report()
    assert Decimal(fees['extra']['amount'])==42
    assert Decimal(fees['estimated']['amount'])==Decimal('30.6')
    assert Decimal(fees['estimated_gross']['amount'])==Decimal('17.20')
    assert fees['gross']['amount'] is None
    detail.update(freight='32',gross='15.80')
    fees=await report()
    assert fees['gross']['amount']=='15.80' and fees['estimated_gross']['amount']=='17.20'
    from app.modules.order.freight_evidence import store
    ship.raw = dict(ship.raw, l_id='ABC')
    day = NOW.date()
    data = dict(发货时间=str(day),物流单号='ABC',内部订单号='700',出库单号='1',
                店铺ID='1001',系统运费支出='30.5',运费收入='6')
    assert await store(session,[data],{'ABC':1},day,day,NOW) == 1
    fees = await report()
    assert fees['extra']['amount']=='42'
    assert fees['estimated']['amount']=='30.5'
    assert fees['estimated_gross']['amount']=='17.30'
    assert fees['gross']['amount']=='15.80'
    w.active.cell(2,FIELDS.index('币种')+1,'USD')
    w.save(path)
    with pytest.raises(ValueError,match='人民币'):
        await ingest(session,path,[700],{})


def test_blank_customer_charge_and_zero_formula_are_unknown():
    p = verified([dict(SAMPLE,运费=None)], '1001', {'SKU-1':1}, Decimal('78.5'),
                 dict(PROOF,formula='47.8(78.5-30.7-0)'))
    assert p['freight'] is None and p['estimated_freight'] is None


@pytest.mark.anyio
async def test_split_parcel_requires_verified_receipt_and_unique_tracking(ledger):
    from app.modules.order.freight_evidence import store
    from app.modules.analytics.customer_orders import order_prices
    db, session = ledger
    JstOrder.__table__.create(db.get_bind(), checkfirst=True)
    ship, _ = await svc.upsert_shipment(session,row(1,o_id=700,l_id='ABC',order_type='普通订单,供销Plus'),now=NOW)
    ship.customer_id = 31
    p = dict(shop_id='1001', is_split=True, source_group='g', split_receipt='r',
             split_tracking='ABC', amount='30.24',paid_amount='30.24',status='Sent',freight='15')
    order = JstOrder(order_id=700, ordered_at=NOW, synced_at=NOW, payload=p)
    db.add(order)
    db.flush()
    day = NOW.date()
    data = dict(发货时间=str(day),物流单号='ABC',内部订单号='700',出库单号='1',
                店铺ID='1001',系统运费支出='2',运费收入='6')
    assert await store(session,[data],{'ABC':1},day,day,NOW)==1
    async def read():
        db.flush()
        return (await order_prices(session,[700],31,None,False))[5].get(700)
    assert await read() == (None,'2')
    detail=dict(created='2026-12-08',io_id='1',net_sales='30.24',cost='19.50',gross=None,freight=None)
    async def gross():
        data=await customer_orders(session,[ship],[detail],31,None,SimpleNamespace(has=lambda _:False))
        return data['distribution_fees']['estimated_gross']['amount']
    assert await gross() == '8.74'
    detail.update(service_estimate=Decimal('1.25'))
    assert await gross() == '7.49'
    detail.update(service_estimate=None)
    assert await gross() is None
    order.payload = dict(p,paid_amount='29')
    assert await read() is None
    order.payload = p
    db.add(JstOrder(order_id=701,ordered_at=NOW,synced_at=NOW,payload=dict(p,split_tracking='DEF')))
    assert await read() is None
    db.get(JstOrder,701).payload=dict(p,split_receipt='other',split_tracking='DEF')
    assert await read() == (None,'2')
    await svc.upsert_shipment(session,row(2,o_id=701,l_id='ABC',order_type='普通订单,供销Plus'),now=NOW)
    assert await read() is None


@pytest.mark.anyio
async def test_privacy_zero_is_an_estimate_only(ledger):
    from app.modules.order import freight_evidence as fe, jst_freight
    from app.modules.shipment.model import JstFreightBill
    from datetime import timedelta
    db, session = ledger
    for model in (JstOrder, JstFreightBill):
        model.__table__.create(db.get_bind(), checkfirst=True)
    ship, _ = await svc.upsert_shipment(session,row(1,o_id=700,l_id='ABC',order_type='普通订单,供销Plus',
        logistics_company='中通-天猫-隐私面单'),now=NOW)
    ship.customer_id=31
    payload=dict(shop_id='1001',status='Sent',amount='36.5',freight='0',channel='供销分销')
    order=JstOrder(order_id=700,ordered_at=NOW,synced_at=NOW,payload=payload)
    db.add(order)
    db.flush()
    detail=dict(created='2026-12-08',io_id='1',net_sales='36.5',cost='30.7',gross=None,freight=None)
    day=NOW.date()
    data=dict(发货时间=str(day),物流单号='ABC',内部订单号='700',出库单号='1',
              店铺ID='1001',系统运费支出='-',运费收入='0')
    async def check(value, profit, count):
        db.flush()
        res=await customer_orders(session,[ship],[detail],31,None,SimpleNamespace(has=lambda _:False))
        fees=res['distribution_fees']
        assert res['provisional_freight_count']==count
        assert fees['estimated']['amount']==value and fees['estimated_gross']['amount']==profit
        assert fees['gross']['amount']==detail['gross']
    await check(None,None,0)
    await fe.store(session,[data],{'ABC':1},day,day,NOW)
    await check('0','5.8',1)
    detail['service_estimate'] = Decimal('2.86')
    await check('2.86','2.94',1)
    await check('2.86','2.94',1)
    detail['main_billed'] = True
    await check(None,None,0)
    del detail['main_billed']
    detail['service_estimate'] = None
    await check(None,None,0)
    del detail['service_estimate']
    assert (await fe.lookup(session,[ship]))[1]['estimated'] is None
    async def summary():
        return await jst_freight.summary(session,order,[ship],[],has_service=False)
    assert (await summary())['estimate_source']=='隐私面单暂按0元'
    for patch in [dict(freight=None),dict(freight='1'),dict(is_split=True),dict(unsupported_currency=True)]:
        order.payload=dict(payload,**patch)
        await check(None,None,0)
    order.payload=payload
    ship.raw=dict(ship.raw,logistics_company='中通速递-山东')
    await check(None,None,0)
    ship.raw=dict(ship.raw,logistics_company='中通-天猫-隐私面单')
    await jst_freight.ingest(session,[(1,700,'ABC','1001',day,Decimal('3'))],captured_at=NOW,currency='CNY')
    detail.update(freight='3',gross='2.8')
    await check(None,None,0)
    assert 'estimated' not in await summary() and (await summary())['expense']=='3.00'
    await fe.store(session,[dict(data,系统运费支出='2')],{'ABC':1},day,day,NOW+timedelta(minutes=1))
    await check('2','3.8',0)


def test_multiple_skus_repeat_fee_once():
    lines=[{**SAMPLE,'商品单价':20,'商品金额':20},{**SAMPLE,'商品编码':'B','商品单价':16.5,'商品金额':16.5}]
    def verify():
        return verified(lines,'1001',{'SKU-1':1,'B':1},Decimal('78.5'),PROOF)
    assert verify()['freight']=='42'
    assert [i['price'] for i in verify()['items']]==['20','16.5']
    lines[1]['运费']=0
    assert verify() is None
    lines[1]['运费']=42
    lines[1]['商品单价']=10
    assert verify() is None


def test_kit_quantity_once_per_original_line():
    from app.modules.order.distribution_evidence import sale_quantities
    raw = dict(items=[dict(sku_id=k, qty=q, combine_sku_id='KIT', combine_sku_qty=1, oi_id=13)
                      for k,q in [('BAG',2),('TUB',1)]])
    physical = dict(BAG=2,TUB=1)
    assert sale_quantities(raw,physical)==dict(KIT=1)
    assert sale_quantities(raw,dict(TUB=1)) is None
    raw['items'][1]['combine_sku_qty']=2
    assert sale_quantities(raw,physical) is None


def test_component_with_parent_code_cannot_become_a_standalone_price():
    line = {**SAMPLE, '商品编码':'B2242CZ', '应付金额':'30.24', '运费':0,
            '商品单价':'30.24', '商品金额':'30.24', '原组合装商品编码':'XSJYS26121501'}
    proof = dict(field='_jt_cell _jt_cell_orderProfit', formula='7.17(30.24-19.5-3.57)')
    assert verified([line], '1001', {'B2242CZ':1}, Decimal('30.24'), proof) is None
    standalone = {**line, '原组合装商品编码':None}
    result = verified([standalone], '1001', {'B2242CZ':1}, Decimal('30.24'), proof)
    assert result['items'][0]['price'] == '30.24'
    assert result['estimated_freight'] == '3.57'


@pytest.mark.anyio
@pytest.mark.parametrize('has_api',[True,False,'missing_price'])
async def test_complete_catalog_kit_retains_kit_price_only(ledger,tmp_path,has_api):
    from app.modules.product.model import Sku, SkuBundleComponent as Part
    from app.modules.order.distribution_evidence import matches_kit
    from app.modules.order.distribution_alerts import _low_prices
    db,session=ledger
    for m in (JstOrder,QuoteItem,Sku,Part):
        m.__table__.create(db.get_bind(),checkfirst=True)
    kit=Sku(id=89,product_id=3,sku_code='KIT',jst_bundle_code='KIT',jst_enabled=1)
    bag=Part(bundle_sku_id=89,component_code='BAG',quantity=2)
    db.add_all([kit,bag,Part(bundle_sku_id=89,component_code='TUB',quantity=1)])
    ship,_=await svc.upsert_shipment(session,row(1,o_id=700,order_type='普通订单,供销Plus',
        items=[dict(ioi_id=11,sku_id='TUB',qty=1),dict(ioi_id=12,sku_id='BAG',qty=2)]),now=NOW)
    ship.customer_id=31
    path=tmp_path/'kit.xlsx'
    w=Workbook()
    w.active.append(FIELDS+['已付金额'])
    missing = has_api == 'missing_price'
    kit_line = dict(SAMPLE, 商品编码='KIT')
    if missing:
        kit_line.update(运费=0, 应付金额=36.5)
    w.active.append([*kit_line.values(),kit_line['应付金额']])
    w.save(path)
    if has_api:
        p=dict(shop_id='1001',amount='78.5',status='Sent',channel='供销分销',
               items=[dict(sku='KIT',price='36.50',quantity=1)])
        if missing:
            p.update(amount='36.5',freight=0,items=[dict(sku='KIT',price=None,quantity=1)])
        order=JstOrder(order_id=700,ordered_at=NOW,synced_at=NOW,payload=p)
        db.add(order)
        db.flush()
        for change in (dict(is_split=True),dict(shop_id='X'),dict(items=[dict(sku='KIT',price='36',quantity=1)])):
            order.payload=dict(p,**change)
            db.flush()
            assert not await ingest(session,path,[700],{})
        order.payload=p
    else:
        db.flush()
        await ingest_export(session,path)
    for qty in (1,3):
        bag.quantity=qty
        db.flush()
        assert not await ingest(session,path,[700],{})
    bag.quantity=2
    db.flush()
    assert await ingest(session,path,[700],{})=={700}
    from app.modules.order.distribution_evidence import CHECK, KIND
    proof=(await lookup(session,[700],kind=CHECK if missing else KIND))[700]
    assert [(i['sku'],i['price']) for i in proof['items']]==[('KIT','36.5')]
    assert matches_kit(proof['catalog_kit'],1,ship.raw)
    assert not matches_kit(proof['catalog_kit'],2,ship.raw)
    assert not matches_kit(proof['catalog_kit'],1,dict(items=ship.raw['items'][:1]))
    from datetime import timedelta
    index={code:[(NOW-timedelta(days=90),None,code,Decimal('40'))] for code in ('KIT','BAG','TUB')}
    found=await _low_prices(session,31,index,None)
    assert dict(found)=={'KIT':[(700,'KIT',Decimal('40'),Decimal('36.5'))]}


def test_direct_supply_line_matches_sale_and_physical_line():
    from app.modules.order.distribution_evidence import direct_supply_line
    raw = dict(oi_id=123, sku_id='A', qty=1, sale_price='36.5', sale_amount='36.5')
    ship = SimpleNamespace(shop_id='9', order_type='供销Plus', raw={'items':[raw]})
    item = dict(sku='A', quantity=1, price='36.5', gift=False, bundle='old')
    api = dict(shop_id='9', amount='36.5', freight=0, status='Sent', items=[item],
               fulfillment_lines=[dict(oi_id=123, sku='A', quantity=1, type='normal')])
    assert direct_supply_line(ship, api)
    for patch in [dict(amount=40), dict(currency='USD'), dict(status='Cancelled'),
                  dict(items=[item,item]), dict(items=[dict(item,gift=True)])]:
        assert not direct_supply_line(ship, {**api,**patch})
    for patch in [dict(oi_id=124), dict(combine_sku_id='old'), dict(sale_price=10), dict(qty=2)]:
        ship.raw = {'items':[dict(raw,**patch)]}
        assert not direct_supply_line(ship,api)


@pytest.mark.anyio
async def test_direct_export_retains_source_and_rechecks_line(ledger,tmp_path):
    from app.modules.analytics.customer_orders import order_prices
    db,session=ledger
    for m in (JstOrder,QuoteItem):
        m.__table__.create(db.get_bind(),checkfirst=True)
    ship,_=await svc.upsert_shipment(session,row(1,o_id=700,order_type='普通订单,供销Plus',
        items=[dict(ioi_id=11,oi_id=123,sku_id='SKU-1',qty=1,sale_price=None,sale_amount=None,cost_price=19.5)]),now=NOW)
    ship.customer_id=31
    db.flush()
    path=tmp_path/'order.xlsx'
    w=Workbook()
    w.active.append(FIELDS+['已付金额'])
    line=dict(SAMPLE,应付金额='30.24',运费=0,商品单价='30.24',商品金额='30.24',原组合装商品编码='old')
    w.active.append([*line.values(),30.24])
    w.save(path)
    await ingest_export(session,path)
    assert await ingest(session,path,[700],{}) == {700}
    assert (await lookup(session,[700]))[700]['items'][0]['bundle']=='old'
    async def rates():
        return (await order_prices(session,[700],31,None,True))[-1]['700']
    assert await rates()=={'SKU-1':[Decimal('30.24')]}
    ship.raw = dict(ship.raw,items=[dict(ship.raw['items'][0],oi_id=999)])
    assert await rates()=={}


@pytest.mark.anyio
@pytest.mark.parametrize('api_price',[None,'36.5'])
async def test_old_supply_checked_price_is_not_payment(ledger,tmp_path,api_price):
    from app.modules.analytics.customer_orders import order_prices
    from app.modules.order.distribution_evidence import CHECK, checked_item
    db,session=ledger
    for m in (JstOrder,QuoteItem):
        m.__table__.create(db.get_bind(),checkfirst=True)
    ship,_=await svc.upsert_shipment(session,row(1,o_id=700,order_type='普通订单,供销Plus',
        items=[dict(ioi_id=11,sku_id='SKU-1',qty=1,sale_price=36.5,sale_amount=36.5)]),now=NOW)
    ship.customer_id=31
    item=dict(sku='SKU-1',quantity=1,price=api_price,bundle='old')
    api=dict(status='Sent',shop_id='1001',amount='36.5',freight=0,items=[item],
             is_split=True,split_receipt={'paid':999},channel='供销分销')
    db.add(JstOrder(order_id=700,ordered_at=NOW,synced_at=NOW,payload=api))
    db.flush()
    path=tmp_path/'price.xlsx'
    w=Workbook()
    w.active.append(FIELDS)
    w.active.append(list(dict(SAMPLE,应付金额=36.5,运费=0,原组合装商品编码='old').values()))
    w.save(path)
    for _ in range(2):
        assert await ingest(session,path,[700],{})=={700}
    assert not await lookup(session,[700])
    proof=(await lookup(session,[700],kind=CHECK))[700]
    assert (await order_prices(session,[700],31,None,True))[-1]['700']=={'SKU-1':[Decimal('36.5')]}
    assert not (await order_prices(session,[700],32,None,True))[-1]
    for patch in [dict(currency='USD'),dict(is_merge=True),dict(status='Cancelled'),dict(amount='999'),
                  dict(items=[dict(item,gift=True)]),dict(items=[dict(item,price=37)])]:
        assert not checked_item(ship,dict(api,**patch),proof)
    original=ship.raw['items'][0]
    for patch in [dict(qty=2),dict(sku_id='other'),dict(sale_price=10),dict(oi_id=123),dict(combine_sku_id='A')]:
        ship.raw=dict(items=[dict(original,**patch)])
        assert not checked_item(ship,api,proof)
