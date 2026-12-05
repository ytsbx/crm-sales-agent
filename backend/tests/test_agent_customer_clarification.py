from types import SimpleNamespace as N
from unittest.mock import AsyncMock
import pytest
from app.core.config import settings
from app.core.errors import AppError
from app.modules.agent import runtime
from app.modules.agent.customer_scope import CLARIFICATION,is_ambiguous_customer_list,previous_customer_scope
from app.modules.agent.model import AgentSession,AgentMessage,AgentExecution
from test_agent_customer_scopes import customer_scopes
from conftest import make_user

@pytest.mark.parametrize('query',['要跟进的客户有哪些？','需要跟进的客户','哪些客户需要跟进','请帮我查一下要跟进的客户名单','我有哪些客户要跟进？','目前需要跟进的客户有多少家？'])
def test_short_ambiguous_queries(query):assert is_ambiguous_customer_list(query)

@pytest.mark.parametrize('query',['我名下所有客户有哪些','我负责跟进的全部客户','我哪些客户太久没联系了','我的待跟进客户有哪些','我有哪些客户需要尽快跟进','记录客户跟进','哪些客户不需要跟进','哪些客户要跟进，以及有哪些订单','要跟进的客户怎么安排','上个月销售部需要跟进的客户有哪些','查客户张三的跟进记录'])
def test_explicit_or_complex_queries_are_not_intercepted(query):assert not is_ambiguous_customer_list(query)

@pytest.mark.parametrize('previous,expected',[('我名下所有客户有哪些','directory'),('我哪些客户太久没联系了','stale'),('查订单进度',None),('不要查全部客户',None),('我负责的客户中哪些太久没联系',None)])
def test_only_immediate_explicit_user_scope_is_inherited(previous,expected):
 history=[{'role':'user','content':'我负责的全部客户'},{'role':'assistant','content':'冷落名单'},{'role':'user','content':previous},{'role':'assistant','content':'所有客户'},{'role':'user','content':'需要跟进的客户有哪些'}]
 assert previous_customer_scope(history)==expected

@pytest.mark.anyio
@pytest.mark.parametrize('prior',['','查订单进度'])
async def test_clarification_is_saved_without_model_or_business_query(customer_scopes,monkeypatch,prior):
 raw,s,user=customer_scopes
 chat=AgentSession(user_id=user.id,title='澄清');raw.add(chat);raw.flush()
 if prior:raw.add(AgentMessage(session_id=chat.id,role='user',content=prior))
 raw.commit();client=AsyncMock(side_effect=AssertionError('must not call model'));monkeypatch.setattr(runtime,'_client',client)
 r=await runtime.run_turn(s,agent_session=chat,user=user,text='要跟进的客户有哪些？')
 assert r['reply']==CLARIFICATION and r['actions']==r['tool_calls']==[]
 client.assert_not_called();assert raw.query(AgentExecution).count()==0
 assert raw.query(AgentMessage).filter_by(session_id=chat.id,role='assistant').one().content==CLARIFICATION

@pytest.mark.anyio
@pytest.mark.parametrize('prior,tool,args,total',[('我名下所有客户有哪些','search_customers','{"mine":false}',13),('太久没联系的客户有哪些','list_my_followup_customers','{}',2)])
async def test_explicit_context_reaches_model_and_actual_query(customer_scopes,monkeypatch,prior,tool,args,total):
 raw,s,user=customer_scopes
 chat=AgentSession(user_id=user.id,title='上下文');raw.add(chat);raw.flush();raw.add(AgentMessage(session_id=chat.id,role='user',content=prior));raw.add(AgentMessage(session_id=chat.id,role='assistant',content='上一轮已查询'));raw.commit()
 async def stream(calls=(),content=None):yield N(choices=[N(delta=N(content=content,tool_calls=calls),finish_reason=None)])
 tc=N(index=0,id='scope',function=N(name=tool,arguments=args))
 create=AsyncMock(side_effect=[stream([tc]),stream(content='已查询。')]);client=N(chat=N(completions=N(create=create)),close=AsyncMock())
 monkeypatch.setattr(runtime,'_client',lambda:client);monkeypatch.setattr(settings,'deepseek_api_key','isolated')
 r=await runtime.run_turn(s,agent_session=chat,user=user,text='需要跟进的客户有哪些？')
 assert r['reply']!=CLARIFICATION and r['tool_calls'][0]['output']['total']==total
 assert '紧邻上一轮用户已明确客户查询范围' in create.call_args_list[0].kwargs['messages'][0]['content']
 assert [t['function']['name'] for t in create.call_args_list[0].kwargs['tools']]==[tool]
 assert create.call_args_list[0].kwargs['tool_choice']=={'type':'function','function':{'name':tool}}
 assert 'tools' not in create.call_args_list[1].kwargs
 if tool=='search_customers':assert r['tool_calls'][0]['input']['mine'] is True

@pytest.mark.anyio
async def test_clarification_does_not_bypass_customer_permission(customer_scopes):
 raw,s,user=customer_scopes;chat=AgentSession(user_id=user.id,title='无权');raw.add(chat);raw.commit()
 with pytest.raises(AppError):await runtime.run_turn(s,agent_session=chat,user=make_user(user.id,permissions=set()),text='需要跟进的客户有哪些')

@pytest.mark.parametrize('choice,expected',[('1','directory'),('2','stale'),('第一种','directory'),('第二种','stale')])
def test_inherits_choice_only_after_actual_clarification(choice,expected):
 history=[{'role':'assistant','content':CLARIFICATION},{'role':'user','content':choice},{'role':'assistant','content':'已查询'},{'role':'user','content':'要跟进的客户有哪些'}]
 assert previous_customer_scope(history)==expected
 history[0]['content']='别的业务选项'
 assert previous_customer_scope(history) is None

@pytest.mark.parametrize('choice,expected',[('1','directory'),('2','stale'),('第一种','directory'),('第二种','stale')])
def test_choice_resolution_is_specific_to_this_question(choice,expected):
 from app.modules.agent.customer_scope import current_customer_scope_choice
 history=[{'role':'assistant','content':CLARIFICATION},{'role':'user','content':choice}]
 assert current_customer_scope_choice(history)==expected
 history[0]['content']='请确认报价选项'
 assert current_customer_scope_choice(history) is None

@pytest.mark.parametrize('prior',['查公司全部客户','帮我查公司所有客户','销售部门太久没联系的客户','同事负责的全部客户'])
def test_does_not_replace_other_business_scope_with_mine(prior):
 history=[{'role':'user','content':prior},{'role':'assistant','content':'已查询'},{'role':'user','content':'要跟进的客户有哪些'}]
 assert previous_customer_scope(history) is None
