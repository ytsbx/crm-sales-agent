from datetime import UTC,datetime,timedelta
from decimal import Decimal as D
import pytest
from conftest import make_user,SyncSessionAsAsync,follow_customer
from test_batch7_cost_lifecycle import case,build
from app.core.errors import AppError
from app.modules.agent import tools,runtime
from app.modules.agent.model import AgentAction,AgentSession,AgentMessage,AgentExecution
from app.modules.customer.model import Customer,Contact
from app.modules.lead.model import Lead
from app.modules.task.model import Task
from app.modules.followup.model import FollowUp
from app.modules.opportunity.model import Opportunity,OpportunityStage,OpportunityItem,OpportunityStageHistory
from app.modules.user.model import User
from app.modules.wecom.model import WeComExternalContact
from app.modules.notification.model import BusinessEvent,Notification
class AcceptanceSession(SyncSessionAsAsync):
 async def refresh(self,obj,**kwargs):self._session.refresh(obj,**kwargs)
@pytest.fixture
def full_data(case):
 raw,session,q,v=case
 for cls in (BusinessEvent,WeComExternalContact,Task,FollowUp,OpportunityItem,OpportunityStageHistory,AgentAction,AgentSession,AgentMessage,AgentExecution,Notification):cls.__table__.create(raw.get_bind(),checkfirst=True)
 raw.add_all([User(id=1,name='甲',username='acceptance1',password_hash='isolated'),User(id=2,name='乙',username='acceptance2',password_hash='isolated'),OpportunityStage(id=1,code='new',name='新询盘'),Customer(id=2,name='范围外客户',owner_id=2),Opportunity(id=2,title='范围外商机',customer_id=2,owner_id=2,stage_id=1),Contact(id=1,customer_id=1,name='甲联系人',mobile='13812345678'),Contact(id=2,customer_id=2,name='乙联系人',mobile='13912345678'),Lead(id=1,name='甲线索',owner_id=1,status='following'),Lead(id=2,name='乙线索',owner_id=2,status='following'),Task(id=1,title='我的过期待办',owner_id=1,status='pending',due_at=datetime.now(UTC)-timedelta(days=1)),Task(id=2,title='别人的待办',owner_id=2,status='pending'),AgentSession(id=1,user_id=1,title='隔离验收')]);raw.commit();follow_customer(raw,1,1);follow_customer(raw,2,2);raw.commit()
 permissions={p for s in tools.TOOLS.values() for p in (*s.permissions,*s.any_permissions)}
 user=make_user(1,permissions=permissions,roles=('admin',),data_scope='all');session=AcceptanceSession(raw)
 return raw,session,tools.ToolContext(session,user,1),q,v
@pytest.mark.anyio
async def test_remaining_reads(full_data):
 raw,session,ctx,q,v=full_data
 assert (await tools.list_opportunities(ctx))['count']==2
 tasks=(await tools.list_my_tasks(ctx))['tasks'];assert len(tasks)==1 and tasks[0]['overdue'] is True
 assert (await tools.list_sku_options(ctx,keyword='COST'))['count']==1
 assert (await tools.search_skus(ctx,keyword='回归产品'))['count']==1
 assert (await tools.search_leads(ctx,keyword='甲线索'))['count']==1
 assert (await tools.get_contact(ctx,1))['name']=='甲联系人'
 await build(raw,session,v,cost='complete')
 result=await tools.calculate_price(ctx,sku_id=1,quantity=1,customer_id=1,quoted_price=100)
 assert result['base_cost']==D(10) and result['quoted_price']==D(100)
 with pytest.raises(AppError):await tools.calculate_price(ctx,sku_id=1,quantity=0)
@pytest.mark.anyio
async def test_read_scopes(full_data):
 raw,session,ctx,q,v=full_data
 ctx=tools.ToolContext(session,make_user(1,permissions={'customer:view','opportunity:view','lead:view'},data_scope='self'),1)
 assert [x['id'] for x in (await tools.list_opportunities(ctx))['opportunities']]==[1]
 assert [x['id'] for x in (await tools.search_leads(ctx))['leads']]==[1]
 with pytest.raises(AppError):await tools.get_contact(ctx,2)
 assert (await tools.get_contact(ctx,1))['name']=='甲联系人'
WRITES=[('create_task',{'title':'验收任务','customer_id':1}),('update_opportunity_next_action',{'opportunity_id':1,'next_action':'验收下一步'}),('create_followup',{'customer_id':1,'content':'验收已沟通','exemption_reason':'business_closed'}),('create_quote_draft',{'opportunity_id':1}),('create_quote_version',{'quote_id':1}),('request_quote_approval',{'quote_version_id':1})]
@pytest.mark.anyio
@pytest.mark.parametrize('name,payload',WRITES)
async def test_write_confirm_replay(full_data,name,payload):
 raw,session,ctx,q,v=full_data
 await build(raw,session,v,cost='complete');raw.commit()
 if name=='create_quote_draft':raw.add(OpportunityItem(opportunity_id=1,sku_id=1,quantity=D(2)));raw.commit()
 action=AgentAction(session_id=1,action_type=name,tool_name=name,risk_level=tools.TOOLS[name].risk,title='验收动作',status='awaiting_confirmation',proposed_payload=payload);raw.add(action);raw.commit()
 before=(raw.query(Task).count(),raw.query(FollowUp).count())
 result=await runtime.execute_action(session,action=action,user=ctx.user)
 assert action.status=='executed' and result
 if name in ('create_quote_draft','create_quote_version'):
  raw.expire(action);assert D(action.result['total_amount'])==D(result['total_amount'])
 with pytest.raises(AppError):await runtime.execute_action(session,action=action,user=ctx.user)
 assert raw.query(AgentExecution).filter_by(action_id=action.id,status='success').count()==1
 if name=='create_task':assert raw.query(Task).count()==before[0]+1
 if name=='create_followup':assert raw.query(FollowUp).count()==before[1]+1
 if name=='update_opportunity_next_action':assert raw.get(Opportunity,1).next_action=='验收下一步'

@pytest.mark.parametrize('name',sorted(tools.TOOLS))
def test_all_tools_permission_gate(name):
 user=make_user(1,permissions=set(),roles=('salesperson',))
 with pytest.raises(AppError):tools.ensure_tool_permission(tools.TOOLS[name],user)

@pytest.mark.anyio
async def test_contact_runtime_date_roundtrip(full_data,monkeypatch):
 from types import SimpleNamespace as N
 from unittest.mock import AsyncMock
 from app.core.config import settings
 raw,session,ctx,q,v=full_data
 count=0
 async def create(**kwargs):
  nonlocal count
  count+=1
  async def stream():
   if count==1:
    tc=N(index=0,id='isolated-call',function=N(name='get_contact',arguments='{"contact_id":1}'))
    yield N(choices=[N(delta=N(content=None,tool_calls=[tc]),finish_reason=None)])
   else:yield N(choices=[N(delta=N(content='甲联系人已找到。',tool_calls=[]),finish_reason=None)])
  return stream()
 client=N(chat=N(completions=N(create=create)),close=AsyncMock())
 monkeypatch.setattr(runtime,'_client',lambda:client);monkeypatch.setattr(settings,'deepseek_api_key','isolated')
 result=await runtime.run_turn(session,agent_session=raw.get(AgentSession,1),user=ctx.user,text='查看编号1联系人')
 assert result['tool_calls'][0]['output']['name']=='甲联系人'
 assert not any('error' in t['output'] for t in result['tool_calls'])
 assert result['reply']=='甲联系人已找到。'
 assert raw.query(AgentExecution).filter_by(status='failed').count()==0

@pytest.mark.anyio
@pytest.mark.parametrize('name,payload',WRITES)
async def test_write_proposal_never_mutates_business_before_confirmation(full_data,monkeypatch,name,payload):
 import json
 from types import SimpleNamespace as N
 from unittest.mock import AsyncMock
 from app.core.config import settings
 from app.modules.quote.model import Quote,QuoteVersion
 from app.modules.approval.model import ApprovalInstance
 raw,session,ctx,q,v=full_data
 models=(Task,FollowUp,Quote,QuoteVersion,ApprovalInstance)
 before=[raw.query(m).count() for m in models];previous_action=raw.get(Opportunity,1).next_action
 count=0
 async def create(**kwargs):
  nonlocal count
  count+=1
  async def stream():
   if count==1:
    tc=N(index=0,id='proposal',function=N(name=name,arguments=json.dumps(payload)))
    yield N(choices=[N(delta=N(content=None,tool_calls=[tc]),finish_reason=None)])
   else:yield N(choices=[N(delta=N(content='已准备，请确认。',tool_calls=[]),finish_reason=None)])
  return stream()
 client=N(chat=N(completions=N(create=create)),close=AsyncMock())
 monkeypatch.setattr(runtime,'_client',lambda:client);monkeypatch.setattr(settings,'deepseek_api_key','isolated')
 result=await runtime.run_turn(session,agent_session=raw.get(AgentSession,1),user=ctx.user,text='请准备业务动作让我确认')
 assert len(result['actions'])==1
 assert result['actions'][0]['status'] in ('awaiting_confirmation','approval_required')
 assert [raw.query(m).count() for m in models]==before
 assert raw.get(Opportunity,1).next_action==previous_action
