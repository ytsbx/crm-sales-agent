"""One isolated transaction chain, no real OA, storage or messages."""
import hashlib
from decimal import Decimal as D
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from app.core.config import settings
from app.core.errors import AppError
from app.modules.customer import service as customers
from app.modules.customer.model import CustomerFollower, Contact
from app.modules.quote import service as quotes, lifecycle
from app.modules.quote.model import Quote, QuoteVersion, QuoteCharge, QuoteSendLog
from app.modules.quote.schema import SendRequest
from app.modules.pricing.model import ProductCost
from app.modules.contract import service as contracts
from app.modules.contract.model import ContractDocument, ContractTemplate
from app.modules.contract.schema import DocumentCreate
from app.modules.dingtalk.model import OaInstance
from app.modules.file.model import FileRecord, BusinessFile
from app.modules.oa import client, service as oa
from app.modules.notification.model import BusinessEvent
from app.modules.followup.model import FollowUp
from app.modules.task.model import Task
from app.modules.user.model import User
from test_batch7_cost_lifecycle import case, USER, NOW


@pytest.mark.anyio
async def test_new_customer_to_archived_signature(case, tmp_path, monkeypatch):
    db, session, _, _ = case
    assert db.get_bind().url.database == ':memory:'
    for model in (CustomerFollower, Contact, QuoteSendLog, ContractDocument, ContractTemplate,
                  OaInstance, FileRecord, BusinessFile, Task, User, BusinessEvent, FollowUp):
        model.__table__.create(db.get_bind(),checkfirst=True)
    monkeypatch.setattr(settings,'file_root',str(tmp_path))
    monkeypatch.setattr(settings,'oa_contract_template_id',str(uuid4()))
    monkeypatch.setattr(settings,'oa_contract_template_code','')
    monkeypatch.setattr(client,'configured',lambda:True)
    monkeypatch.setattr('app.modules.notification.service.notify',AsyncMock())
    monkeypatch.setattr(client,'upload_file',AsyncMock(return_value={
        'id':str(uuid4()),'name':'original.pdf','size':len(b'%PDF-original.pdf')}))
    async def approve_later(payload):
        assert payload['attachment_ids'] and payload['applicant_dingtalk_user_id']=='fixture'
        return dict(id=str(uuid4()),external_ref=payload['external_ref'],status='pending',stage='initial')
    monkeypatch.setattr(client,'create_approval',approve_later)
    db.add(User(id=1,name='销售',username='fixture',password_hash='unused',dingtalk_userid='fixture',status='active'))
    db.add(ProductCost(sku_id=1,effective_from=NOW.date(),purchase_cost=D(10),production_cost=D(0),
                       package_cost=D(0),processing_cost=D(0)))
    db.commit()
    customer = await customers.create_customer(session, USER, dict(name='模拟合同公司',customer_type='企业'))
    result = await quotes.create_quote(session,user=USER,customer_id=customer.id)
    quote = db.get(Quote,result['quote_id'])
    version = db.get(QuoteVersion,result['version_id'])
    assert quote.customer_id == customer.id != 1
    db.add(QuoteCharge(quote_version_id=version.id,charge_type='logistics',description='免运费',
                       amount=D(0),logistics_confirmed_at=NOW))
    item = await quotes.build_item_snapshot(session,version=version,sku_id=1,quantity=D(100),
        customer_id=customer.id,quoted_price=D(20),logistics_cost=D(0),opportunity_item_id=None,
        spec_snapshot=None,remark=None,role_codes=USER.roles)
    db.add(item)
    db.flush()
    await quotes.recalc_version(session,version)
    await quotes.submit_for_approval(session,quote=quote,version=version,applicant_id=1,user_roles=USER.roles)
    assert version.approval_status == 'approved'
    await lifecycle.mark_version_sent(session,quote=quote,version=version,operator_id=1,
        payload=SendRequest(channel='企微',receiver='测试收件人',request_key=uuid4()),ip=None)
    await lifecycle.accept_version(session,quote=quote,version=version,operator_id=1,ip=None)
    db.commit()
    assert version.accepted_at and quote.status == 'accepted'
    for key,name in [(88,'original.pdf'),(99,'signed.pdf')]:
        content = b'%PDF-'+name.encode()
        (tmp_path/name).write_bytes(content)
        db.add(FileRecord(id=key,storage_provider='local',object_key=name,file_name=name,
             size=len(content),checksum=hashlib.sha256(content).hexdigest(),uploaded_by=1))
    db.commit()
    form = DocumentCreate(customer_id=customer.id,quote_id=quote.id,quote_version_id=version.id,
        source_type='customer_drafted',original_file_id=88,contract_origin='company',title='模拟销售合同')
    doc,replayed = await contracts.generate_document(session,payload=form,user_id=1)
    assert not replayed and doc.quote_version_id == version.id
    from app.modules.contract.amounts import AMOUNT_KEY
    assert doc.customer_id == customer.id and doc.quote_id == quote.id
    assert D(doc.filled_data[AMOUNT_KEY]) == version.total_amount == D('2000')
    assert doc.filled_data['_original_file_id'] == 88
    db.add(BusinessFile(business_type='contract',business_id=doc.id,file_id=99,category='pending_signature'))
    db.commit()
    row,_ = await oa.start_contract_approval(session,USER,doc,our_company='模拟供方',counterparty_name=customer.name)
    assert row.status=='pending'
    def tasks():
        return db.query(Task).filter_by(source_business_id=doc.id,task_type='contract_signed_upload').all()
    assert not tasks()
    with pytest.raises(AppError, match="OA 合同审批通过后"):
        await contracts.sign_document(session,doc,file_id=99,note=None)
    for _ in range(2):
        await oa.apply_contract_summary(session,row,dict(status='approved',id=row.instance_id))
    task, = tasks()
    assert task.status=='pending' and task.owner_id==USER.id
    await contracts.sign_document(session,doc,file_id=99,note=None)
    db.commit()
    await oa.apply_contract_summary(session,row,dict(status='approved',id=row.instance_id))
    db.commit()
    db.expire_all()
    assert doc.status=='signed' and task.status=='done' and len(tasks())==1
    assert [f['file_id'] for f in await contracts.list_signed_files(session,doc.id)]==[99]

    # 同一客户、同一成交版本继续履约，不创建 CRM 销售订单
    from datetime import UTC, timedelta
    from app.modules.order.jst_order_store import JstOrder, import_shipped_orders
    from app.modules.order.jst_quotes import match_pending
    from app.modules.shipment import model as shipments
    from app.modules.shipment.service import upsert_shipment, claim_shipment
    from app.modules.payment.jst_receivables import list_order_receivables
    from app.modules.integration.model import ExternalRecord
    from test_shipment_ledger import row as batch

    for model in (JstOrder, shipments.JstShipment, shipments.JstShipmentItem,
                  shipments.JstBuyerLink, shipments.JstDrpLink, shipments.JstDrpPartner,
                  shipments.JstSalesLink, ExternalRecord):
        model.__table__.create(db.get_bind(), checkfirst=True)
    now = version.accepted_at.replace(tzinfo=UTC) + timedelta(minutes=1)
    for i in (1, 2):
        shipment, _ = await upsert_shipment(session, batch(i, o_id=930000, pay_amount='1000',
            io_date=now.strftime('%Y-%m-%d %H:%M:%S'),
            items=[dict(ioi_id=i, sku_id='COST', name='回归SKU', qty='50',
                        sale_price='20', sale_amount='1000')]), now=now)
        if i == 1:
            await claim_shipment(session, shipment_id=shipment.id, customer_id=customer.id,
                                 operator_id=1, sales_owner_id=1, backfill_ids=[], now=now)
        assert shipment.customer_id == customer.id
    db.commit()
    for paid, due in [('800', '1200.00'), ('2000', '0.00'), ('2000', '0.00')]:
        order = dict(order_id='930000', shop_id='1001', shop='线下批发', status='Sent',
                     ordered_at=now.isoformat(), amount='2000', freight='0', paid_amount=paid,
                     items=[dict(sku='COST', quantity='100', price='20')])
        now += timedelta(minutes=1)
        await import_shipped_orders(session, [order], captured_at=now, offline_shop_ids={'1001'})
        await match_pending(session)
        db.commit()
        assert db.get(JstOrder, 930000).quote_version_id == doc.quote_version_id
        bill, = (await list_order_receivables(session, USER, order_no=None, page=1, page_size=20))['items']
        assert bill['confirmed_batches'] == 2 and D(bill['amount']) == version.total_amount
        assert bill['outstanding_amount'] == due
