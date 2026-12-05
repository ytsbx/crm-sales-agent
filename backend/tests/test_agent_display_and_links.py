"""真实单价快照展示、提示咨询边界、业务链接及原权限。"""
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.config import settings
from app.core.errors import AppError
from app.modules.agent import runtime, tools
from app.modules.agent.model import AgentSession, AgentMessage
from app.modules.quote import service
from test_batch7_cost_lifecycle import case, build, USER  # noqa: F401
from test_agent_remaining_queries import query_data, actor  # noqa: F401


@pytest.mark.anyio
@pytest.mark.parametrize('old,new,shown',[
    ('1.0000','2121.0000','单价，1.00 → 2,121.00'),
    ('33.3300','33.3333','单价，33.33 → 33.3333'),
    ('0.0001','0.0010','单价，0.0001 → 0.001'),
])
async def test_real_comparison_formats_without_changing_snapshot_precision(case,old,new,shown):
    raw,session,quote,first=case
    item=await build(raw,session,first,cost='complete',amount='0.0001' if D(old)<1 else '10')
    item.quoted_price=D(old);await service.recalc_version(session,first)
    second=await service.create_version(session,quote=quote,user=USER)
    second_item=(await service.version_items(session,second.id))[0]
    second_item.quoted_price=D(new);await service.recalc_version(session,second);raw.commit()
    amounts=(first.total_amount,second.total_amount)
    result=await tools.compare_quote_versions(tools.ToolContext(session,USER,1),quote_id=quote.id)
    assert shown in result['reply']
    assert (item.quoted_price,second_item.quoted_price)==(D(old),D(new))
    assert (first.total_amount,second.total_amount)==amounts


@pytest.mark.parametrize('value,kind,expected',[
    ('1.2300','quoted_price','1.23'),('2121','total_amount','2,121.00'),
    ('0.001','quantity','0.001'),('1000.000','quantity','1,000'),
    (None,'quoted_price','无'),('2026-12-14','valid_until','2026-12-14'),
])
def test_money_quantity_and_date_display_have_separate_rules(value,kind,expected):
    assert tools._comparison_display(value,kind)==expected


@pytest.mark.parametrize('text',[
    '提交审批的提示文案能改吗','提交审批的提示语能不能更友好一点？',
    '提交审批失败的提示文案能改吗','请优化发送邮件的报错文案',
    '转订单的提示文案里能写未确认吗','提交审批会显示什么提示？',
])
def test_prompt_copy_consultation_is_not_an_operation_failure(text):
    assert tools.unsupported_quote_diagnostic_reply(text) is None


@pytest.mark.parametrize('text',[
    '转订单的时候提示运费未确认，这是为什么','提交审批提示成本不完整',
    '发送邮件失败了','报价不能提交审批',
])
def test_specific_errors_still_do_not_use_other_operations_as_diagnosis(text):
    assert tools.unsupported_quote_diagnostic_reply(text)


@pytest.mark.anyio
async def test_copy_consultation_reaches_model_without_business_action(case,monkeypatch):
    raw,session,quote,version=case
    for model in (AgentSession,AgentMessage):model.__table__.create(raw.get_bind(),checkfirst=True)
    chat=AgentSession(user_id=1,title='提示文案咨询');raw.add(chat);raw.commit()
    reply='可以讨论文案调整。当前对话不会修改系统配置。'
    async def stream():
        yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=reply,tool_calls=[]),finish_reason=None)])
    create=AsyncMock(return_value=stream())
    client=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)),close=AsyncMock())
    monkeypatch.setattr(runtime,'_client',lambda:client)
    monkeypatch.setattr(settings,'deepseek_api_key','isolated')
    result=await runtime.run_turn(session,agent_session=chat,user=USER,text='提交审批的提示文案能改吗')
    assert result['reply']==reply and result['actions']==[] and create.await_count==1
    assert version.sent_at is None


@pytest.mark.anyio
async def test_actual_material_and_case_links_target_specific_record_and_keep_permissions(query_data):
    raw,session=query_data
    ctx=actor(session)
    materials=await tools.find_library_materials(ctx,keyword='产品')
    cases=await tools.find_sales_cases(ctx,keyword='交期')
    detail=await tools.find_sales_cases(ctx,case_id=51)
    assert '](/library?material=41)' in materials['reply']
    assert '](/cases?case=51)' in cases['reply'] and '](/cases?case=51)' in detail['reply']
    for function,kwargs in ((tools.find_library_materials,{}),(tools.find_sales_cases,{'case_id':51})):
        with pytest.raises(AppError):await function(actor(session,permissions=set()),**kwargs)
    assert '13812345678' not in detail['reply']


def test_link_titles_cannot_change_target():
    link=tools._business_link('标题](https://example.invalid)\\尾部','/library?material=41')
    assert link.endswith('](/library?material=41)') and '标题\\]' in link
