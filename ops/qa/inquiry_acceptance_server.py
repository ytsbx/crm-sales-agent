"""Serve the real CRM against a fresh in-memory QA database and a local OA substitute.

Never loads a local/production database. Bind only to loopback; no external requests.
Run with backend/.venv/Scripts/python.exe ops/qa/inquiry_acceptance_server.py --dist <built-dist>.
"""
import os
import sys
from pathlib import Path
os.environ['DATABASE_URL'] = 'postgresql+asyncpg://isolated:isolated@127.0.0.1:1/never_used'
os.environ['SCHEDULER_ENABLED'] = '0'
os.environ['DINGTALK_PUSH_OFF'] = '1'
os.environ['WECOM_PUSH_OFF'] = '1'
ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT/'backend'), str(ROOT/'backend/tests')]
import argparse
import tempfile
import uuid
from datetime import UTC, datetime
from fastapi import Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select
from app.core.config import settings
settings.scheduler_enabled = False
settings.scheduler_oa_sync_enabled = False
settings.file_root = tempfile.mkdtemp(prefix='crm-inquiry-qa-files-',dir=ROOT/'ops/local-runtime')
settings.oa_base_url = 'http://127.0.0.1:1'
settings.oa_integration_secret = 'isolated-test-only'
settings.oa_external_ref_namespace = 'isolated-inquiry-qa'
settings.oa_inquiry_template_id = ''
settings.oa_inquiry_template_code = 'key-account-product-inquiry'
settings.oa_inquiry_submission_enabled = True
from app.main import app
from app.core.database import get_db
from app.core.deps import CurrentUser, get_current_user, get_stream_user
from tests.conftest import SyncSessionAsAsync
sys.modules["conftest"] = sys.modules["tests.conftest"]
from test_batch7_cost_lifecycle import case
from app.modules.user.model import Department, User
from app.modules.customer.model import Customer, Contact, CustomerFollower
from app.modules.followup.model import FollowUp
from app.modules.task.model import Task
from app.modules.notification.model import BusinessEvent, Notification
from app.modules.file.model import FileRecord, BusinessFile
from app.modules.sample.model import SampleItem, SampleShipment
from app.modules.dingtalk.model import OaInstance
from app.modules.inquiry.model import CustomInquiry
from app.modules.quote.model import Quote, QuoteItem, QuoteCharge, QuoteVersion
from app.modules.oa import client as oa
from app.modules.oa.inquiry import SALES_TEMPLATE_FIELDS
from app.modules.settings.model import SystemSetting
fixture = case.__wrapped__()
raw, _, _, _ = next(fixture)
# Complete the HTTP/UI fixture with ancillary tables read by the real customer/file pages.
# PostgreSQL-only expression indexes/checks are not executable in SQLite.
from app.core.base import Base
from app.modules.order.jst_order_store import JstOrder
from sqlalchemy import CheckConstraint
for table in Base.metadata.tables.values():
    for index in table.indexes:
        index.ddl_if(dialect='postgresql')
    for constraint in table.constraints:
        if isinstance(constraint,CheckConstraint) and '~' in str(constraint.sqltext):
            constraint.ddl_if(dialect='postgresql')
Base.metadata.create_all(raw.get_bind())

for model in (FollowUp,Task,BusinessEvent,Notification,FileRecord,BusinessFile,OaInstance,SampleItem,SampleShipment):
    model.__table__.create(raw.get_bind(),checkfirst=True)
account=User(id=1,name='隔离验收业务员',username='inquiry-qa',password_hash='not-a-login',department_id=1,dingtalk_userid='qa-ding-user')
raw.add_all([Department(id=1,name='隔离销售部'),account])
c=raw.get(Customer,1);c.name='隔离验收客户';c.pool_status='private'
raw.add_all([Contact(customer_id=1,name='隔离联系人',mobile='13800000000')])
raw.commit()
permissions={'customer:view','quote:view','quote:manage','product:view','price:manage','file:view','file:manage','sample:view','sample:manage','order:manage','task:view','followup:create'}
actor=CurrentUser(account,permissions,['salesperson'],'all')
class SessionAdapter(SyncSessionAsAsync):
    async def delete(self,obj): self._session.delete(obj)
    async def refresh(self,obj,*args,**kwargs): self._session.refresh(obj,*args,**kwargs)
session=SessionAdapter(raw)
async def db():
    try:
        yield session
    except BaseException:
        await session.rollback()
        raise
async def current(): return actor
app.dependency_overrides[get_db]=db
app.dependency_overrides[get_current_user]=current
app.dependency_overrides[get_stream_user]=current
qa={'approvals':{},'create_calls':0,'upload_calls':0,'fail_upload_once':False,'fail_create':False,'requests':[]}
quoter=str(uuid.UUID(int=11))
identity={'id':str(uuid.UUID(int=12)),'department_id':str(uuid.UUID(int=13)),'name':account.name,'department_name':'隔离销售部'}
fields=[dict(f,**({'user_scope':[quoter]} if f['id']=='quoter' else {})) for f in SALES_TEMPLATE_FIELDS]
async def templates(_):
    return [{'code':'key-account-product-inquiry','version':1,'fields':fields,'people':[{'id':quoter,'name':'隔离报价员'}],'applicant':identity}]
async def create(payload):
    qa['create_calls']+=1
    if qa['fail_create']:
        raise oa.OaError('隔离模拟 OA 暂不可用',code='qa_unavailable')
    key=str(uuid.uuid4())
    summary={'id':key,'status':'pending','external_ref':payload['external_ref'],'title':payload['title'],
        'fields':payload['fields'],'business_stages':{'quotation':{'status':'pending'}},'history':[]}
    qa['approvals'][key]=summary
    return summary.copy()
async def get(key): return qa['approvals'][str(key)].copy()
async def upload(*args,**kwargs):
    qa['upload_calls']+=1
    return {'id':str(uuid.uuid4())}
async def withdraw(key,note):
    qa['approvals'][str(key)]['status']='withdrawn'
    return qa['approvals'][str(key)].copy()
async def forbidden(*args,**kwargs): raise AssertionError('External network must never be used by this harness')
from app.modules.notification import service as notification_service
async def no_external_delivery(*args,**kwargs): return None
notification_service.dispatch_after_commit=no_external_delivery
oa.list_templates=templates;oa.create_approval=create;oa.get_approval=get;oa.upload_file=upload;oa.withdraw_approval=withdraw;oa._request=forbidden
@app.middleware('http')
async def record(request:Request,call_next):
    if request.url.path.startswith('/api/'):
        qa['requests'].append({'method':request.method,'path':request.url.path})
    if request.url.path=='/api/v1/files/upload' and qa['fail_upload_once']:
        qa['fail_upload_once']=False
        return JSONResponse({'code':50201,'message':'隔离模拟附件上传失败','data':None},status_code=502)
    return await call_next(request)
@app.get('/__test__/state')
async def test_state():
    return {'fail_upload_once':qa['fail_upload_once'],'create_calls':qa['create_calls'],'upload_calls':qa['upload_calls'],'approvals':qa['approvals'],
        'inquiries':[{'id':i.id,'title':i.title,'version':i.version,'status':i.status,'customer_id':i.customer_id,'opportunity_id':i.opportunity_id,
            'quantity':str(i.quantity),'deleted':i.deleted_at is not None} for i in raw.scalars(select(CustomInquiry))],
        'quotes':[{'id':q.id,'opportunity_id':q.opportunity_id,'status':q.status} for q in raw.scalars(select(Quote))],
        'files':raw.query(FileRecord).count(),'requests':qa['requests']}
@app.post('/__test__/control')
async def control(request:Request):
    data=await request.json()
    for key in ['fail_upload_once','fail_create']:
        if key in data: qa[key]=bool(data[key])
    if 'oa_status' in data:
        for key,v in qa['approvals'].items():
            if data.get('oa_instance_id') and key!=data['oa_instance_id']: continue
            v['status']=data['oa_status'];v['business_stages']={'quotation':{'status':data.get('quotation_status',data['oa_status'])}}
    if 'oa_enabled' in data: settings.oa_inquiry_submission_enabled=bool(data['oa_enabled'])
    if 'stale_inquiry' in data:
        row=raw.get(CustomInquiry,int(data['stale_inquiry']));row.remark='隔离模拟同事改动';row.updated_at=datetime.now(UTC);raw.commit()
    return {'ok':True}
parser=argparse.ArgumentParser();parser.add_argument('--dist',required=True);parser.add_argument('--port',type=int,default=8018)
args=parser.parse_args();dist=Path(args.dist).resolve()
app.mount('/assets',StaticFiles(directory=dist/'assets'),name='qa-assets')
@app.get('/{path:path}')
async def frontend(path:str):
    if path.startswith('api/'): return JSONResponse({'code':40401,'message':'QA route not found'},404)
    return FileResponse(dist/'index.html')
if __name__=='__main__':
    import uvicorn
    uvicorn.run(app,host='127.0.0.1',port=args.port,lifespan='off',log_level='warning')
