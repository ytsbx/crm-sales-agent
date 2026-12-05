import asyncio,json,sys,time,statistics,math
from pathlib import Path
from sqlalchemy import event
R=Path('/tmp/crm-opportunity-pages-20261204');sys.path[:0]=[str(R/'backend'),str(R/'backend/tests')]
from test_batch7_cost_lifecycle import case
from test_agent_full_acceptance import full_data
from app.modules.agent import tools
from app.modules.opportunity.model import Opportunity
source=(R/'old-handler.py').read_text().replace('async def list_opportunities(','async def old_list(')
ns=dict(vars(tools));exec(source,ns);old=ns['old_list']
async def main():
 gen=case.__wrapped__();raw,s,ctx,q,v=full_data.__wrapped__(next(gen))
 for i in range(1000):raw.add(Opportunity(title='benchmark'+str(i),customer_id=1,owner_id=1,stage_id=1,status='open'))
 raw.commit();queries=[]
 event.listen(raw.get_bind(),'before_cursor_execute',lambda conn,cursor,statement,params,context,many:queries.append(statement))
 result={}
 for name,fn in [('before',old),('after',tools.list_opportunities)]:
  for _ in range(3):await fn(ctx)
  samples=[];counts=[]
  for _ in range(40):
   queries.clear();start=time.perf_counter();data=await fn(ctx);samples.append((time.perf_counter()-start)*1000);counts.append(len(queries))
  result[name]={'median_ms':statistics.median(samples),'p95_ms':sorted(samples)[37],'sql_per_call':sorted(set(counts)),'returned_count':data['count'],'total':data.get('total')}
 result.update(environment='local in-memory SQLite; synthetic 1002 open opportunities; warm 40 runs; not production latency',additional_model_calls=0)
 (R/'benchmark.json').write_text(json.dumps(result,indent=2));print(json.dumps(result,indent=2))
asyncio.run(main())
