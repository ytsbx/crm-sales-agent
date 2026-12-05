"""Real model + synthetic in-memory SQLite. No production business data."""
import argparse,asyncio,json,sys,time,re,hashlib
from pathlib import Path
R=Path(__file__).resolve().parents[1];sys.path[:0]=[str(R/'backend'),str(R/'backend/tests')]
from app.core.config import Settings,settings
from app.modules.agent import runtime
from app.modules.agent.model import AgentSession
from test_batch7_cost_lifecycle import case
from test_agent_full_acceptance import full_data
from test_agent_opportunity_pagination import paged_data
p=argparse.ArgumentParser(description=__doc__);p.add_argument('--model-env',type=Path,required=True);p.add_argument('--output',type=Path,required=True);args=p.parse_args()
config=Settings(_env_file=args.model_env)
for n in ('deepseek_api_key','deepseek_base_url','deepseek_model'):setattr(settings,n,getattr(config,n))
async def main():
 gen=case.__wrapped__();base=next(gen);f=full_data.__wrapped__(base);raw,s,ctx=paged_data.__wrapped__(f)
 chat=raw.get(AgentSession,1);rows=[]
 scenarios=[('当前一共有多少个进行中的商机？请告诉我准确总数',22,None),('列出第1页的进行中商机',22,1),('继续下一页',22,2),('查已成交商机的准确总数',1,None),('列出标题含分页商机的进行中商机第2页',20,2)]
 for question,total,page in scenarios:
  start=time.perf_counter();r=await asyncio.wait_for(runtime.run_turn(s,agent_session=chat,user=ctx.user,text=question),45)
  t=[x for x in r['tool_calls'] if x['tool']=='list_opportunities'];checks={'used_real_query':bool(t),'correct_total':bool(t) and t[-1]['output'].get('total')==total,'no_tool_error':not any('error' in x['output'] for x in t),'answer_keeps_total':str(total) in r['reply']}
  if page is not None:checks['correct_page']=bool(t) and t[-1]['output'].get('page')==page
  if total==22:checks['not_old_incorrect_total']=not re.search(r'共\s*\*{0,2}15\s*(?:个|条)',r['reply'])
  rows.append({'question':question,'reply':r['reply'],'tool_calls':r['tool_calls'],'checks':checks,'passed':all(checks.values()),'elapsed_ms':round((time.perf_counter()-start)*1000)})
  print(json.dumps({'question':question,'passed':rows[-1]['passed'],'elapsed_ms':rows[-1]['elapsed_ms']},ensure_ascii=False),flush=True)
  args.output.parent.mkdir(parents=True,exist_ok=True);args.output.write_text(json.dumps({'environment':'synthetic SQLite and project model','production_accessed':False,'scenarios':rows,'source_sha256':{n:hashlib.sha256((R/n).read_bytes()).hexdigest() for n in ['backend/app/modules/agent/tools.py','backend/app/modules/agent/runtime.py']}},ensure_ascii=False,default=str,indent=2))
 if not all(r['passed'] for r in rows):raise SystemExit(1)
asyncio.run(main())
