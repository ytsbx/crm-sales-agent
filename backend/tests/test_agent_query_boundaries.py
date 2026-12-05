"""费用只计一次、审批方向、分页面貌和复合回答范围，使用真实内存业务数据。"""
from datetime import date, datetime, UTC
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.core.config import settings
from app.modules.agent import runtime, tools
from app.modules.agent.model import AgentSession, AgentMessage, AgentExecution
from app.modules.approval.model import ApprovalDefinition, ApprovalInstance
from app.modules.quote import service
from app.modules.quote.model import QuoteCharge
from app.modules.satisfaction.model import SatisfactionResponse
from app.modules.user.model import User
from conftest import make_user
from test_batch7_cost_lifecycle import case, build, USER  # noqa: F401
from test_agent_remaining_queries import query_data, actor  # noqa: F401


@pytest.mark.anyio
@pytest.mark.parametrize('before_other,after_freight,after_other,expected', [
    ('0','10','0',1), ('0','0','5',1), ('0','10','5',2), ('20','10','10',2),
])
async def test_fee_components_are_counted_once_and_keys_never_exposed(case,before_other,after_freight,after_other,expected):
    raw,session,quote,first=case
    await build(raw,session,first,cost='complete')
    raw.add(QuoteCharge(quote_version_id=first.id,charge_type='other',amount=D(before_other)))
    await service.recalc_version(session,first)
    second=await service.create_version(session,quote=quote,user=USER)
    for key in ('trade_terms','payment_terms','delivery_terms','valid_until_snapshot'):
        setattr(second,key,getattr(first,key))
    for charge in await service.version_charges(session,second.id):
        charge.amount=D(after_freight if charge.charge_type=='logistics' else after_other)
    await service.recalc_version(session,second);raw.commit()
    result=await tools.compare_quote_versions(tools.ToolContext(session,USER,1),quote_id=quote.id)
    assert result['total_changes']==expected
    assert '附加费用合计' not in result['reply']
    for field in ('charge_amount','logistics_amount','other_charge_amount','discount_amount'):
        assert field not in result['reply']
    assert '运费' in result['reply'] if after_freight!='0' else '其他费用合计' in result['reply']
    assert first.charge_amount==D(before_other) and second.charge_amount==D(after_freight)+D(after_other)


@pytest.mark.anyio
async def test_inconsistent_historical_components_only_compare_total(case):
    raw,session,quote,first=case
    await build(raw,session,first,cost='complete')
    second=await service.create_version(session,quote=quote,user=USER)
    for key in ('trade_terms','payment_terms','delivery_terms','valid_until_snapshot'):
        setattr(second,key,getattr(first,key))
    (await service.version_charges(session,second.id))[0].amount=D('10')
    await service.recalc_version(session,second)
    first.logistics_amount=D('3');raw.commit()
    result=await tools.compare_quote_versions(tools.ToolContext(session,USER,1),quote_id=quote.id)
    assert result['total_changes']==1 and '附加费用合计，0.00 → 10.00' in result['reply']
    assert '不推断运费和其他费用变化' in result['reply']
    assert 'charge_amount' not in result['reply']


@pytest.mark.anyio
async def test_missing_approval_direction_clarifies_without_querying():
    session=AsyncMock()
    result=await tools.get_approval_progress(tools.ToolContext(session,USER,1))
    assert result['needs_clarification'] and '待我处理' in result['reply'] and '本人提交' in result['reply']
    session.execute.assert_not_awaited()


@pytest.mark.anyio
async def test_approval_directions_use_actual_pending_center_and_submitted_scope(case):
    raw,session,quote,version=case
    definition=ApprovalDefinition(code='direction-check',name='方向回归',business_type='quote_version')
    raw.add(definition);raw.flush()
    for applicant in (1,2):
        raw.add(ApprovalInstance(definition_id=definition.id,business_type='quote_version',business_id=version.id,
            applicant_id=applicant,status='pending',current_node='manager'))
    version.approval_status='pending';quote.status='pending_approval';raw.commit()
    user=make_user(1,roles={'admin'},data_scope='all')
    ctx=tools.ToolContext(session,user,1)
    submitted=await tools.get_approval_progress(ctx,pending_for_me=False)
    pending=await tools.get_approval_progress(ctx,pending_for_me=True)
    assert submitted['total']==1 and '本人提交' in submitted['reply']
    assert pending['total']==2 and '待我处理' in pending['reply']


@pytest.mark.anyio
async def test_monthly_summary_identifies_partial_employee_page_at_start(query_data):
    raw,session=query_data
    for uid in range(103,109):
        raw.add(User(id=uid,name=f'新增业务员{uid}',username=f'u{uid}',password_hash='isolated'))
        raw.add(SatisfactionResponse(id=uuid4(),salesperson_id=uid,salesperson_name=f'新增业务员{uid}',
            score_tenths=800,template_version=1,created_at=datetime.now(UTC),answers={}))
    raw.commit()
    month=date.today().strftime('%Y-%m')
    first=await tools.get_satisfaction_summary(actor(session,admin=True),month=month)
    second=await tools.get_satisfaction_summary(actor(session,admin=True),month=month,page=2)
    assert '汇总第1页，本页 5 人，共 8 人' in first['reply'].splitlines()[0]
    assert '汇总第2页，本页 3 人，共 8 人' in second['reply'].splitlines()[0]


@pytest.mark.anyio
async def test_compound_answer_keeps_program_scope_even_when_model_omits_it(query_data,monkeypatch):
    raw,session=query_data
    user=actor(session,admin=True).user
    chat=AgentSession(user_id=user.id,title='复合范围测试');raw.add(chat);raw.commit()
    async def stream(calls=None,content=None):
        yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=content,tool_calls=calls or []),finish_reason=None)])
    calls=[SimpleNamespace(index=i,id=f'call-{i}',function=SimpleNamespace(name=name,arguments=args))
           for i,(name,args) in enumerate([
               ('list_order_progress','{"mine":true,"delivery_before":"'+date.today().isoformat()+'"}'),
               ('get_satisfaction_summary','{"month":"'+date.today().strftime('%Y-%m')+'","low_score_only":true}'),
           ])]
    create=AsyncMock(side_effect=[stream(calls=calls),stream(content='订单和客户评价已查到，建议继续跟进。')])
    client=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)),close=AsyncMock())
    monkeypatch.setattr(runtime,'_client',lambda:client)
    monkeypatch.setattr(settings,'deepseek_api_key','isolated-key')
    events=[event async for event in runtime.run_turn_events(session,agent_session=chat,user=user,
        text='查我的订单和本月低分评价，并说明范围')]
    final=next(data for kind,data in events if kind=='done')
    assert '**查询范围**' in final['reply']
    assert '不据此判定实际逾期或未发货' in final['reply']
    assert '共 6 份' in final['reply'] and '本页 5 份' in final['reply']
    assert '不能据此归纳全部评价' in final['reply']
    assert create.await_count==2  # 原有取工具+组织复合答案，无第三次核验或润色。
    assert raw.query(AgentMessage).filter_by(session_id=chat.id,role='assistant').one().content==final['reply']
    streamed=''.join(data['text']for kind,data in events if kind=='delta')
    assert streamed==final['reply']
