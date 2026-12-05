"""Model acceptance using synthetic records and in-memory SQLite only."""
import argparse,asyncio,json,sys,time,hashlib
from pathlib import Path
from sqlalchemy.orm import Session
R=Path(__file__).resolve().parents[1];sys.path[:0]=[str(R/'backend'),str(R/'backend/tests')]
from conftest import make_engine
from test_agent_customer_scopes import customer_scopes
from app.modules.agent import runtime
from app.modules.agent.model import AgentSession,AgentMessage
from app.modules.agent.customer_scope import CLARIFICATION
from app.core.config import Settings,settings
p=argparse.ArgumentParser(description=__doc__);p.add_argument('--model-env',type=Path,required=True);p.add_argument('--output',type=Path,required=True);a=p.parse_args();c=Settings(_env_file=a.model_env)
for n in ('deepseek_api_key','deepseek_model','deepseek_base_url'):setattr(settings,n,getattr(c,n))
rows=[];calls=[];original=runtime._client

def client():
 c=original();fn=c.chat.completions.create
 async def create(**kw):calls.append(1);return await fn(**kw)
 c.chat.completions.create=create;return c
runtime._client=client
async def main():
 engine=make_engine()
 with Session(engine,expire_on_commit=False) as raw:
  raw,s,user=customer_scopes.__wrapped__(raw)
  for label,prior,choice,expected_tool,expected_total in [('choose_all',None,'1','search_customers',13),('choose_stale',None,'2','list_my_followup_customers',2),('explicit_all','我名下所有客户有哪些',None,'search_customers',13),('explicit_stale','太久没联系的客户有哪些',None,'list_my_followup_customers',2),('unrelated','查订单进度',None,None,None)]:
   chat=AgentSession(user_id=user.id,title=label);raw.add(chat);raw.flush()
   if prior:raw.add(AgentMessage(session_id=chat.id,role='user',content=prior));raw.add(AgentMessage(session_id=chat.id,role='assistant',content='上一轮结束'))
   raw.commit();before=len(calls);start=time.perf_counter()
   first=await runtime.run_turn(s,agent_session=chat,user=user,text='要跟进的客户有哪些？')
   if choice is not None:
    first_checks=first['reply']==CLARIFICATION and len(calls)==before
    result=await runtime.run_turn(s,agent_session=chat,user=user,text=choice)
    chosen=result
    result=await runtime.run_turn(s,agent_session=chat,user=user,text='要跟进的客户有哪些？')
    first_checks=first_checks and bool(chosen['tool_calls']) and chosen['tool_calls'][-1]['tool']==expected_tool
   else:first_checks=True;result=first
   if expected_tool:
    hits=[t for t in result['tool_calls'] if t['tool']==expected_tool];passed=first_checks and bool(hits) and hits[-1]['output'].get('total')==expected_total
    if expected_tool=='search_customers':passed=passed and hits[-1]['input'].get('mine') is True
   else:passed=first['reply']==CLARIFICATION and len(calls)==before
   row={'case':label,'passed':bool(passed),'first_reply':first['reply'],'reply':result['reply'],'tool_calls':result['tool_calls'],'model_calls':len(calls)-before,'elapsed_ms':round((time.perf_counter()-start)*1000)};rows.append(row)
   print(json.dumps({k:row[k] for k in ['case','passed','model_calls','elapsed_ms']},ensure_ascii=False),flush=True)
   a.output.parent.mkdir(parents=True,exist_ok=True);a.output.write_text(json.dumps({'environment':'synthetic in-memory SQLite','production_accessed':False,'scenarios':rows,'source_sha256':{n:hashlib.sha256((R/n).read_bytes()).hexdigest() for n in ['backend/app/modules/agent/runtime.py','backend/app/modules/agent/customer_scope.py']}},ensure_ascii=False,default=str,indent=2))
 if not all(x['passed'] for x in rows):raise SystemExit(1)
asyncio.run(main())
