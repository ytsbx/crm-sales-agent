"""税费闭环：只用内存SQLite；不连接生产/演示库。"""
from datetime import date
from decimal import Decimal as D
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from docx import Document

from test_batch7_cost_lifecycle import case, build, USER, REQUEST, NOW  # noqa: F401
from app.core.errors import AppError
from app.modules.quote import router, service
from app.modules.quote.model import QuoteItem, QuoteVersion, QuoteCharge
from app.modules.quote.schema import QuoteInvoiceInput, QuoteChargeInput, QuoteChargeUpdate
from app.modules.quote.tax import inclusive_price


async def invoice(raw, session, version, kind='special', rate='8', replace=False):
    # 公共同步内存替身缺异步delete；仅给本用例补上真实删除。
    async def delete(obj): raw.delete(obj)
    session.delete=delete
    return await router.set_quote_invoice(version.id,QuoteInvoiceInput(invoice_type=kind,tax_rate=rate,
        replace_manual_tax=replace),REQUEST,USER,session)


async def setup(case):
    raw,session,quote,v=case
    item=await build(raw,session,v,cost='complete')
    item.quantity=D(10)
    await session.flush()
    await service.recalc_version(session,v)
    return raw,session,quote,v,item


@pytest.mark.anyio
async def test_tax_is_automatic_and_recalculates_without_taxing_freight_discount_or_fees(case):
    raw,s,q,v,item=await setup(case)
    raw.add_all([QuoteCharge(quote_version_id=v.id,charge_type='other',amount=D(20)),
        QuoteCharge(quote_version_id=v.id,charge_type='discount',amount=D(-10),is_discount=True)])
    freight=raw.scalar(select(QuoteCharge).where(QuoteCharge.charge_type=='logistics'))
    freight.amount=D(50);await s.flush()
    result=await invoice(raw,s,v)
    assert v.subtotal_amount==1000 and v.invoice_tax_amount==80
    assert v.other_charge_amount==100 and v.total_amount==1140
    summary=service.amount_summary(v)
    assert summary['other_fee_excluding_tax_exact']=='20.00'
    assert result['data']['invoice_tax_rate']=='8'
    assert router._invoice_item_fields(v,item)['tax_inclusive_unit_price_exact']=='108.0000'
    item.quantity=D(20);await s.flush();await service.recalc_version(s,v);await s.flush()
    assert v.invoice_tax_amount==160 and v.total_amount==2220
    assert len(list(raw.scalars(select(QuoteCharge).where(QuoteCharge.charge_type=='tax'))))==1
    assert item.quoted_price==100
    # 改票种/税点替换旧税费，不累加；不开票归零。
    await invoice(raw,s,v,'normal','3')
    assert v.invoice_tax_amount==60 and v.total_amount==2120
    await invoice(raw,s,v,'none','0')
    assert v.invoice_tax_amount==0 and v.total_amount==2060
    assert not list(raw.scalars(select(QuoteCharge).where(QuoteCharge.charge_type=='tax')))


@pytest.mark.anyio
async def test_legacy_manual_tax_is_unchanged_until_explicit_replacement(case):
    raw,s,q,v,item=await setup(case)
    raw.add(QuoteCharge(quote_version_id=v.id,charge_type='tax',amount=D(60)))
    await s.flush();await service.recalc_version(s,v)
    assert v.invoice_type is None and v.total_amount==1060
    with pytest.raises(AppError,match='确认替换'):
        await invoice(raw,s,v)
    assert v.invoice_type is None and v.total_amount==1060
    await invoice(raw,s,v,replace=True)
    assert v.invoice_tax_amount==80 and v.total_amount==1080


@pytest.mark.anyio
async def test_generic_charge_endpoints_cannot_override_automatic_tax(case):
    raw,s,q,v,item=await setup(case)
    await invoice(raw,s,v)
    tax=raw.scalar(select(QuoteCharge).where(QuoteCharge.charge_type=='tax'))
    with pytest.raises(AppError,match='开票设置'):
        await router.add_charge(v.id,QuoteChargeInput(charge_type='tax',amount=999),REQUEST,USER,s)
    with pytest.raises(AppError,match='自动计算'):
        await router.update_charge(tax.id,QuoteChargeUpdate(amount=999),REQUEST,USER,s)
    with pytest.raises(AppError,match='开票设置'):
        await router.delete_charge(tax.id,REQUEST,USER,s)
    assert tax.amount==80 and v.total_amount==1080


@pytest.mark.anyio
@pytest.mark.parametrize('status,sent,currency',[('approved',None,'CNY'),('pending',None,'CNY'),('not_submitted',NOW,'CNY'),('not_submitted',None,'USD')])
async def test_invoice_obeys_locks_and_cny_only(case,status,sent,currency):
    raw,s,q,v,item=await setup(case)
    v.approval_status=status;v.sent_at=sent;v.currency=currency;raw.flush()
    with pytest.raises(AppError): await invoice(raw,s,v)
    assert v.invoice_type is None


@pytest.mark.anyio
async def test_copy_preserves_tax_rule_then_recomputes_and_no_double_tax(case):
    raw,s,q,v,item=await setup(case);await invoice(raw,s,v)
    target=QuoteVersion(quote_id=q.id,version_no=2,created_at=NOW,currency='CNY')
    raw.add(target);raw.flush()
    raw.add(QuoteItem(quote_version_id=target.id,sku_id=1,quantity=D(2),quoted_price=D(100)))
    await service.copy_version_charges(s,source_id=v.id,target_version=target)
    raw.flush();await service.recalc_version(s,target);raw.flush()
    assert target.invoice_type=='special' and target.invoice_tax_rate==8
    assert target.subtotal_amount==200 and target.invoice_tax_amount==16 and target.total_amount==216
    assert v.total_amount==1080


@pytest.mark.parametrize('value',['-1','100.01','1.234','NaN','Infinity'])
def test_rate_rejects_invalid_precision_or_range(value):
    with pytest.raises(ValidationError): QuoteInvoiceInput(invoice_type='special',tax_rate=value)


@pytest.mark.anyio
async def test_none_with_nonzero_rate_rejected_and_fractional_rate_rounds_once(case):
    raw,s,q,v,item=await setup(case)
    with pytest.raises(AppError,match='必须为0'): await invoice(raw,s,v,'none','8')
    item.quantity=D(3);item.quoted_price=D('33.3333');raw.flush()
    await invoice(raw,s,v,'normal','6.35')
    assert v.subtotal_amount==D('100.00') and v.invoice_tax_amount==D('6.35') and v.total_amount==D('106.35')
    assert inclusive_price(item.quoted_price,v.invoice_tax_rate)==D('35.4500')


@pytest.mark.anyio
async def test_customer_excel_fee_rows_and_contract_reuse_original_prices_once(case):
    from app.modules.bizdoc.service import build_quote_doc
    from app.modules.contract import router as contracts
    from app.modules.contract.schema import ContractDocxDraft
    from app.modules.company.model import CompanySubject
    raw,s,q,v,item=await setup(case)
    item.quantity=D(3);item.quoted_price=D('33.3333');raw.flush()
    await invoice(raw,s,v)
    doc=await build_quote_doc(s,v.id)
    assert sum((c['amount'] for c in doc['charges']),D(0))+doc['subtotal_amount']==v.total_amount==108
    assert len([c for c in doc['charges'] if c['label'].startswith('税费')])==1
    assert '不含税' in doc['unit_price_note']
    assert '36.0000' in doc['items'][0]['remark']
    CompanySubject.__table__.create(raw.get_bind(),checkfirst=True)
    raw.add(CompanySubject(id=1,name='隔离主体'));raw.flush()
    context,rows,_,_=await contracts._prepare_docx(ContractDocxDraft(customer_id=1,subject_id=1,
        quote_version_id=v.id,fields={'税点':'99'}),USER,s)
    assert context['税费金额']=='8.00' and context['合同总价']=='108.00'
    assert context['开票类型']=='专票' and rows[0]['不含税单价']=='33.3333'


@pytest.mark.parametrize('kind,phrase',[('none','无需开具发票'),('normal','增值税普通发票'),('special','增值税专用发票')])
def test_contract_marks_only_selected_invoice_kind(kind,phrase):
    from app.modules.contract.docx_service import build_context
    from app.modules.contract.docx_render import render_contract
    context,rows,_,_=build_context(doc_no='TEST',sign_date=date(2026,12,11),customer={'name':'客户'},
        subject={'name':'主体'},raw_items=[{'产品名称':'商品','不含税单价':'100','数量':'1'}],
        fields={'税点':'0' if kind=='none' else '8','开票类型':kind})
    data,_,_=render_contract(context,rows)
    doc=Document(BytesIO(data))
    lines=[p.text for p in doc.paragraphs if '本合同价格为' in p.text]
    assert len(lines)==1 and phrase in lines[0] and '☑' in lines[0]
    assert '【必填：8】' not in lines[0] and '【必填：__】' not in lines[0]


@pytest.mark.anyio
async def test_order_copies_tax_in_total_and_other_charges_exactly_once(case,monkeypatch):
    from app.modules.order import service as orders
    from app.modules.order.model import SalesOrderItem, OrderStatusHistory
    from app.modules.opportunity.model import OpportunityItem
    raw,s,q,v,item=await setup(case);await invoice(raw,s,v)
    for model in (OpportunityItem,SalesOrderItem,OrderStatusHistory):
        model.__table__.create(raw.get_bind(),checkfirst=True)
    monkeypatch.setattr(orders,'generate_order_no',AsyncMock(return_value='INVOICE-TEST'))
    monkeypatch.setattr('app.modules.followup.service.record_and_notify',AsyncMock())
    q.status='accepted';v.approval_status='approved';v.sent_at=v.accepted_at=NOW
    raw.flush()
    order=await orders.create_order_from_quote(s,version=v,user_id=1)
    assert order.total_amount==D('1080.00')
    assert order.goods_amount==D('1000.00') and order.other_charge_amount==D('80.00')
    assert order.goods_amount+order.logistics_amount+order.other_charge_amount+order.discount_amount==order.total_amount


@pytest.mark.anyio
async def test_pdf_and_excel_display_tax_once_and_are_consistent_with_quote(case,monkeypatch):
    from app.modules.quote import pdf
    from app.modules.bizdoc.service import build_quote_doc
    from app.modules.bizdoc.xlsx import render_quote_xlsx
    from openpyxl import load_workbook
    raw,s,q,v,item=await setup(case);await invoice(raw,s,v)
    doc=await build_quote_doc(s,v.id)
    book=load_workbook(BytesIO(render_quote_xlsx(doc)))
    cells=[str(c.value) for row in book.active for c in row if c.value is not None]
    assert sum('税费（专票' in c for c in cells)==1
    assert '1,080.00' in cells and '80.00' in cells
    tables=[]; original=pdf.Table
    def capture(*args,**kwargs):
        tables.append(args[0]);return original(*args,**kwargs)
    monkeypatch.setattr(pdf,'Table',capture)
    v.approval_status='approved';raw.flush()
    response=await router.download_pdf(v.id,USER,s)
    assert response.body.startswith(b'%PDF')
    total=next(t for t in tables if t and t[0][0]=='商品货款')
    assert len([r for r in total if '税费' in str(r[0])])==1
    assert not any(r[0]=='其他费用' for r in total)
    assert '1,080.00' in str(total[-1])


def test_invoice_migration_preserves_existing_rows_and_null_legacy_values():
    import runpy
    from pathlib import Path
    from sqlalchemy import create_engine, text
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    engine=create_engine('sqlite+pysqlite:///:memory:')
    migration=runpy.run_path(str(Path(__file__).parents[1]/'alembic/versions/f3a4b5c6d7e8_quote_invoice.py'))
    with engine.begin() as conn:
        conn.execute(text('CREATE TABLE quote_versions (id INTEGER PRIMARY KEY, total_amount NUMERIC(16,2))'))
        conn.execute(text('INSERT INTO quote_versions (id,total_amount) VALUES (1,1060)'))
        with Operations.context(MigrationContext.configure(conn)):
            migration['upgrade']()
            row=conn.execute(text('SELECT total_amount,invoice_type,invoice_tax_rate,invoice_tax_amount FROM quote_versions')).one()
            assert tuple(row)==(1060,None,None,None)
            flag = runpy.run_path(str(Path(__file__).parents[1]/'alembic/versions/121dec18a001_quote_price_includes_tax.py'))
            flag['upgrade']()
            assert tuple(conn.execute(text('SELECT total_amount,price_includes_tax FROM quote_versions')).one()) == (1060, 0)
            flag['downgrade']()
            migration['downgrade']()
            assert conn.execute(text('SELECT total_amount FROM quote_versions')).scalar()==1060
    engine.dispose()


@pytest.mark.anyio
async def test_tax_included_keeps_entered_price_and_reverses(case):
    raw, session, _, v, item = await setup(case)
    item.quoted_price = D('110')
    freight = raw.scalar(select(QuoteCharge).where(QuoteCharge.charge_type == 'logistics'))
    freight.amount = D('20')
    await session.flush()
    async def delete(obj):
        raw.delete(obj)
    session.delete = delete
    for included, total, tax in [(True, 1120, 100), (False, 1230, 110), (True, 1120, 100)]:
        response = await router.set_quote_invoice(v.id, QuoteInvoiceInput(
            invoice_type='normal', tax_rate=10, price_includes_tax=included), REQUEST, USER, session)
        assert response['data']['price_includes_tax'] is included
        assert v.total_amount == total and v.invoice_tax_amount == tax
        assert item.quoted_price == 110
        assert D(service.amount_summary(v)['other_fee_excluding_tax_exact']) == 0


@pytest.mark.anyio
async def test_included_contract_and_excel(case):
    from app.modules.bizdoc.service import build_quote_doc
    from app.modules.contract import router as contracts
    from app.modules.contract.schema import ContractDocxDraft
    from app.modules.company.model import CompanySubject
    raw, s, q, v, item = await setup(case)
    item.quoted_price = D(110)
    await s.flush()
    await router.set_quote_invoice(v.id, QuoteInvoiceInput(
        invoice_type='special', tax_rate=10, price_includes_tax=True), REQUEST, USER, s)
    doc = await build_quote_doc(s, v.id)
    assert '已含税' in doc['unit_price_note']
    assert '含税参考' not in doc['items'][0]['remark']
    assert not any(c['label'].startswith('税费') for c in doc['charges'])
    CompanySubject.__table__.create(raw.get_bind(), checkfirst=True)
    raw.add(CompanySubject(id=1, name='隔离主体'))
    raw.flush()
    context, rows, _, _ = await contracts._prepare_docx(ContractDocxDraft(
        customer_id=1, subject_id=1, quote_version_id=v.id), USER, s)
    assert D(rows[0]['不含税单价']) == 100
    assert context['合同总价'].replace(',', '') == '1100.00'


@pytest.mark.anyio
async def test_included_tax_is_not_profit_or_price_floor_allowance(case):
    from test_batch7_cost_lifecycle import submit
    raw, s, q, v, item = await setup(case)
    item.quoted_price = D('11')
    item.minimum_price_snapshot = D('10.50')
    await s.flush()
    await router.set_quote_invoice(v.id, QuoteInvoiceInput(
        invoice_type='normal', tax_rate=10, price_includes_tax=True), REQUEST, USER, s)
    assert item.profit_snapshot == 0
    _, needs = await submit(s, q, v)
    assert needs
