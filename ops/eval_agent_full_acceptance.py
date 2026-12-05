import argparse,asyncio,json,sys,time,hashlib
from pathlib import Path
from datetime import UTC,datetime
from decimal import Decimal
R=Path(__file__).resolve().parents[1];sys.path[:0]=[str(R/'backend'),str(R/'backend/tests')]
from app.core.config import Settings,settings
from app.modules.agent import runtime,tools
from app.modules.agent.model import AgentSession,AgentMessage,AgentExecution,AgentAction
from app.core.base import Base
from test_batch7_cost_lifecycle import case,build
from test_agent_full_acceptance import full_data
from test_agent_remaining_queries import query_data,actor
from conftest import make_engine
from sqlalchemy.orm import Session
from app.modules.opportunity.model import OpportunityItem
from app.modules.pricing.model import LogisticsRate
from app.modules.product.model import Sku
parser=argparse.ArgumentParser(description='Real model plus synthetic SQLite only; no production writes')
parser.add_argument('--model-env',type=Path,required=True)
parser.add_argument('--output',type=Path,required=True)
args=parser.parse_args()
config=Settings(_env_file=args.model_env)
for n in ('deepseek_api_key','deepseek_base_url','deepseek_model'):setattr(settings,n,getattr(config,n))
ROWS=[];calls=[];original=runtime._client

def client():
 c=original();create=c.chat.completions.create
 async def counted(**kw):calls.append([x['function']['name'] for x in kw.get('tools',[])]);return await create(**kw)
 c.chat.completions.create=counted;return c
runtime._client=client
async def run(raw,session,user,name,text):
 chat=AgentSession(user_id=user.id,title='isolated 29 tools');raw.add(chat);raw.commit();start=time.perf_counter();before=len(calls)
 try:
  result=await asyncio.wait_for(runtime.run_turn(session,agent_session=chat,user=user,text=text),45)
  trace=result['tool_calls'];hit=[x for x in trace if x['tool']==name]
  checks={'selected_expected_tool':bool(hit),'no_tool_error':bool(hit) and not any('error' in x['output'] for x in hit),'reply_present':bool(result['reply'])}
  if tools.TOOLS[name].risk!='L1':checks['confirmation_required']=bool(result['actions']) and raw.query(AgentAction).filter_by(session_id=chat.id,status='executed').count()==0
  row={'tool':name,'question':text,'reply':result['reply'],'trace':trace,'actions':result['actions'],'checks':checks,'passed':all(checks.values())}
 except Exception as e:row={'tool':name,'question':text,'passed':False,'error_type':type(e).__name__,'error':str(e)[:220]}
 row.update(elapsed_ms=round((time.perf_counter()-start)*1000),model_calls=len(calls)-before);ROWS.append(row);print(json.dumps({k:row[k] for k in ['tool','passed','elapsed_ms','model_calls']},ensure_ascii=False),flush=True)
 args.output.parent.mkdir(parents=True,exist_ok=True)
 args.output.write_text(json.dumps({'model':settings.deepseek_model,'production_accessed':False,'data':'synthetic SQLite','scenarios':ROWS},default=str,ensure_ascii=False,indent=2))
async def main():
 gen=case.__wrapped__();c=next(gen);raw,s,ctx,q,v=full_data.__wrapped__(c)
 # Create tables imported by overview/detail and logistics; no actual external services.
 from app.modules.sample.model import SampleItem,SampleShipment
 from app.modules.order.model import SalesOrderItem
 for cls in (LogisticsRate,SampleItem,SampleShipment,SalesOrderItem):cls.__table__.create(raw.get_bind(),checkfirst=True)
 await build(raw,s,v,cost='complete');raw.add(OpportunityItem(opportunity_id=1,sku_id=1,quantity=Decimal(2)));raw.get(Sku,1).weight=Decimal(2);raw.add(LogisticsRate(provider='隔离物流',shipping_method='陆运',unit_price_per_kg=Decimal('2.5'),min_charge=Decimal(50),status='active'));raw.commit()
 scenarios={
 'search_customers':'我名下有哪些客户？',
 'list_my_followup_customers':'我的待跟进客户有哪些',
 'get_customer_overview':'查看编号1客户的全貌',
 'list_opportunities':'查进行中的商机清单',
 'get_opportunity_detail':'查看编号1商机详情',
 'list_my_tasks':'我有哪些待办任务？',
 'list_sku_options':'列出COST的可报价产品规格和起订量',
 'calculate_price':'给编号1客户核算编号1商品购买2件的建议报价',
 'get_receivables_summary':'我的应收和回款汇总是多少？',
 'create_followup':'给编号1客户记录跟进：今天电话沟通客户已拒绝继续合作，免填原因是客户明确拒绝。先让我确认',
 'create_task':'为编号1客户创建待办：明天联系客户。先让我确认',
 'update_opportunity_next_action':'将编号1商机的下一步动作改为明天确认采购数量，先让我确认',
 'request_quote_approval':'将报价COST-Q的当前V1版本提交审批，先查清楚对应版本，再生成确认卡',
 'search_leads':'查找甲线索',
 'get_contact':'查看编号1联系人的信息',
 'get_product':'查看编号1产品详情',
 'search_skus':'按产品名称回归产品搜索商品规格',
 'calculate_logistics':'试算编号1商品2件的陆运费用',
 'get_order':'查看编号21订单详情',
 'create_quote_draft':'从编号1商机生成报价草稿，先让我确认',
 'create_quote_version':'为编号1报价新建一个版本，先让我确认',
 'get_approval_progress':'有哪些由我提交的审批？',
 'compare_quote_versions':'比较报价COST-Q的最近两个版本',
 'explain_quote_blocker':'检查报价COST-Q为什么不能导出正式PDF',
 }
 for name,text in scenarios.items():
  if name=='get_order':continue
  await run(raw,s,ctx.user,name,text)
 # Separate real dataset for order/sample/material/case/evaluation queries.
 engine=make_engine()
 with Session(engine,expire_on_commit=False) as raw2:
  raw2,session2=query_data.__wrapped__(raw2)
  for cls in (AgentAction,):cls.__table__.create(raw2.get_bind(),checkfirst=True)
  user=actor(session2,admin=True).user
  for name,text in [('get_order','查看编号21订单详情'),('list_order_progress','我的订单进度如何？'),('get_sample_progress','编号31样品寄送进度如何？'),('find_library_materials','找产品培训资料'),('find_sales_cases','打开编号51销售案例'),('get_satisfaction_summary',f'查看{datetime.now(UTC):%Y-%m}客户评价汇总')]:await run(raw2,session2,user,name,text)
 print('DONE',len(ROWS),'passed',sum(x['passed'] for x in ROWS),flush=True)
asyncio.run(main())
