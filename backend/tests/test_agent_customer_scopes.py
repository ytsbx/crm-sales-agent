"""客户完整名单与工作台冷落子集：实际SQL、业务动作、最终回答范围。"""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.config import settings
from app.modules.agent import runtime, tools
from app.modules.agent.model import AgentSession, AgentMessage, AgentExecution
from app.modules.analytics import service as analytics
from app.modules.settings.model import SystemSetting
from conftest import SyncSessionAsAsync, make_user
from test_agent_scope_and_receivables import _customer, _order


@pytest.fixture
def customer_scopes(db_session):
    SystemSetting.__table__.create(db_session.get_bind(),checkfirst=True)
    old=datetime.now(UTC)-timedelta(days=60)
    for index in range(12):
        customer=_customer(db_session,name=f'本人客户{index}')
        customer.created_at=old
        _order(db_session,customer_id=customer.id,owner_id=101,order_no=f'SCOPE-{index}')
        if index>1:customer.last_progress_at=datetime.now(UTC)
    other=_customer(db_session,owner_id=102,name='同事客户')
    other.created_at=old
    _order(db_session,customer_id=other.id,owner_id=102,order_no='SCOPE-OTHER')
    no_business=_customer(db_session,name='无在途业务客户')
    no_business.created_at=old
    for model in (AgentSession,AgentMessage,AgentExecution):model.__table__.create(db_session.get_bind(),checkfirst=True)
    db_session.commit()
    return db_session,SyncSessionAsAsync(db_session),make_user(101,permissions={'customer:view'},data_scope='all')


@pytest.mark.anyio
async def test_directory_and_stale_subset_keep_distinct_counts(customer_scopes):
    raw,session,user=customer_scopes
    ctx=tools.ToolContext(session,user,1)
    full=await tools.search_customers(ctx,mine=True)
    stale=await tools.list_my_followup_customers(ctx)
    assert full['query_kind']=='customer_directory' and full['total']==13 and full['count']==10 and full['has_more']
    assert stale['query_kind']=='stale_customers' and stale['total']==2 and stale['count']==2 and not stale['has_more']
    assert '这不是本人全部客户名单' in stale['scope_notes'][0]
    assert '手工跟进与业务进展' in stale['criteria']
    assert all(row['name'] not in ('同事客户','无在途业务客户') for row in stale['customers'])
    assert {row['name']for row in stale['customers']}=={'本人客户0','本人客户1'}
    assert '未按待跟进规则筛选' in full['scope_notes'][0]
    assert '名单共 13 家' in full['scope_notes'][0]


@pytest.mark.anyio
async def test_recent_business_action_and_config_threshold_still_use_dashboard_rules(customer_scopes,monkeypatch):
    raw,session,user=customer_scopes
    config=AsyncMock(return_value=90)
    monkeypatch.setattr(analytics.settings_service,'get_number',config)
    result=await tools.list_my_followup_customers(tools.ToolContext(session,user,1))
    assert result['days']==90 and result['total']==0
    config.assert_awaited_once_with(session,'customer_stale_days','days',30)
    assert '不表示你没有客户' in runtime._my_followup_reply(result)


@pytest.mark.anyio
async def test_customer_scope_survives_model_summary(customer_scopes,monkeypatch):
    raw,session,user=customer_scopes
    chat=AgentSession(user_id=user.id,title='客户范围');raw.add(chat);raw.commit()
    async def stream(calls=None,content=None):
        yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=content,tool_calls=calls or []),finish_reason=None)])
    call=SimpleNamespace(index=0,id='customers',function=SimpleNamespace(name='search_customers',arguments='{"mine":true}'))
    create=AsyncMock(side_effect=[stream([call]),stream(content='已找到你的客户。')])
    client=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)),close=AsyncMock())
    monkeypatch.setattr(runtime,'_client',lambda:client)
    monkeypatch.setattr(settings,'deepseek_api_key','isolated')
    result=await runtime.run_turn(session,agent_session=chat,user=user,text='我名下有哪些客户？')
    assert '名单共 13 家，本次展示 10 家' in result['reply']
    assert '未按待跟进规则筛选' in result['reply']
    assert create.await_count==2  # 保持原客户搜索链路，范围追加不产生第三次调用。
