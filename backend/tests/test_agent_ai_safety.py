"""AI 边界：不可信参数、确认卡读取范围及失败信息隔离。"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from tests.conftest import SyncSessionAsAsync, make_user
from app.core.errors import AppError
from app.core.config import settings
from app.modules.agent import runtime, commentary
from app.modules.agent.model import AgentAction
from app.modules.agent.tools import TOOLS, openai_tools, validate_tool_arguments
from app.modules.customer.model import Customer

@pytest.mark.parametrize('payload', [[], None, 1, {'customer_id': True}, {'customer_id': '1'}, {'extra': 1}, {}, {'customer_id': 1, 'extra': 2}])
def test_bad_model_arguments_rejected(payload):
    with pytest.raises(AppError):
        validate_tool_arguments(TOOLS['get_customer_overview'], payload)

def test_numbers_and_enums():
    for name,args in [('calculate_price',{'sku_id':1,'quantity':float('nan')}),('create_task',{'title':'test','priority':'invented'})]:
        with pytest.raises(AppError): validate_tool_arguments(TOOLS[name],args)
    assert validate_tool_arguments(TOOLS['create_task'],{'title':'test'}) == {'title':'test'}

def test_only_authorized_tools_sent_to_model():
    names={t['function']['name'] for t in openai_tools(make_user(permissions={'agent:use','customer:view'}))}
    assert 'search_customers' in names
    assert 'get_receivables_summary' not in names
    assert 'create_task' not in names

@pytest.mark.parametrize('owner,permissions,visible',[(101,{'customer:view'},True),(999,{'customer:view'},False),(101,set(),False),(None,{'customer:view'},True)])
def test_action_card_checks_scope_and_permission(db_session,owner,permissions,visible):
    customer=Customer(name='不可泄露的客户',level='A',status='active',
                      pool_status='public' if owner is None else 'private', owner_id=owner)
    db_session.add(customer);db_session.flush()
    if owner is not None:
        from tests.conftest import follow_customer
        follow_customer(db_session, customer.id, owner)
    action=AgentAction(tool_name='create_followup',proposed_payload={'customer_id':customer.id,'content':'待确认'},status='awaiting_confirmation')
    result=asyncio.run(runtime.action_display(SyncSessionAsAsync(db_session),action,user=make_user(101,permissions=permissions)))
    assert ('不可泄露的客户' in str(result)) == visible

@pytest.mark.anyio
async def test_clear_sessions_removes_all_own_history_but_preserves_executed_actions(db_session):
    from datetime import UTC, datetime

    from starlette.requests import Request

    from app.core.audit import AuditLog
    from app.modules.agent import router
    from app.modules.agent.model import AgentExecution, AgentMessage, AgentSession

    for model in (AgentSession, AgentMessage, AgentAction, AgentExecution, AuditLog):
        model.__table__.create(db_session.get_bind(), checkfirst=True)
    own_ids = list(range(1, 33))
    for session_id in own_ids + [99]:
        owner = 101 if session_id in own_ids else 999
        db_session.add(AgentSession(id=session_id, user_id=owner, title="AI 会话"))
        db_session.add(AgentMessage(session_id=session_id, role="user", content="会话消息"))
        db_session.add(AgentAction(
            session_id=session_id, action_type="test", tool_name="test",
            risk_level="L2", title="待确认", status="awaiting_confirmation",
        ))
        db_session.add(AgentExecution(
            session_id=session_id, user_id=owner, tool_name="test", risk_level="L1",
            started_at=datetime.now(UTC),
        ))
    db_session.add(AgentAction(
        session_id=1, action_type="test", tool_name="test",
        risk_level="L2", title="已执行", status="executed",
    ))
    db_session.commit()
    request = Request({"type": "http", "headers": []})
    user = make_user(101, permissions={"agent:use"})
    session = SyncSessionAsAsync(db_session)

    result = await router.clear_sessions(request, user, session)
    assert result["data"]["deleted_ids"] == own_ids
    assert all(db_session.get(AgentSession, row_id).deleted_at for row_id in own_ids)
    assert db_session.get(AgentSession, 99).deleted_at is None
    assert [row.session_id for row in db_session.query(AgentMessage)] == [99]
    assert [row.session_id for row in db_session.query(AgentExecution)] == [99]
    assert {(row.session_id, row.status) for row in db_session.query(AgentAction)} == {
        (1, "executed"), (99, "awaiting_confirmation"),
    }
    assert (await router.clear_sessions(request, user, session))["data"]["deleted_ids"] == []


@pytest.mark.anyio
async def test_stream_recovers_original_turn_without_running_it_twice(db_session, monkeypatch):
    from sqlalchemy.orm import Session

    from app.core.errors import ErrorCode
    from app.modules.agent import router
    from app.modules.agent.model import AgentMessage, AgentSession
    from app.modules.agent.schema import StreamMessageIn

    for model in (AgentSession, AgentMessage):
        model.__table__.create(db_session.get_bind(), checkfirst=True)
    db_session.add(AgentSession(id=1, user_id=101))
    db_session.commit()
    session = SyncSessionAsAsync(db_session)
    user = make_user(101)
    monkeypatch.setattr(runtime, "model_ready", lambda: False)
    payload = StreamMessageIn(content="整理当前进度", request_key="turn-key")

    async def status(key, actor=user):
        with Session(db_session.get_bind()) as raw:
            return (await router.stream_turn_status(1, key, actor, SyncSessionAsAsync(raw)))["data"]["status"]

    async def retry(message):
        with Session(db_session.get_bind()) as raw:
            response = await router.stream_message(1, message, user, SyncSessionAsAsync(raw))
            return "".join([frame async for frame in response.body_iterator])

    assert await status("turn-key") == "not_received"
    original = await router.stream_message(1, payload, user, session)
    assert await status("turn-key") == "running"
    with pytest.raises(AppError) as duplicate:
        await retry(payload)
    assert duplicate.value.code == ErrorCode.DUPLICATE

    frames = "".join([frame async for frame in original.body_iterator])
    assert "event: done" in frames
    assert await status("turn-key") == "done"
    assert "turn_already_saved" in await retry(payload)
    assert db_session.query(AgentMessage).filter_by(session_id=1, role="user").count() == 1
    with pytest.raises(AppError) as unauthorized:
        await status("turn-key", make_user(202))
    assert unauthorized.value.http_status == 404

    async def failing(*args, **kwargs):
        yield "notice", {"reason": "fixture"}
        raise AppError(ErrorCode.EXTERNAL_ERROR, "internal-provider-marker", 502)

    monkeypatch.setattr(runtime, "run_turn_events", failing)
    broken = await router.stream_message(1, StreamMessageIn(content="失败", request_key="broken-turn"), user, session)
    frames = "".join([frame async for frame in broken.body_iterator])
    assert "AI 服务暂时不可用" in frames
    assert "internal-provider-marker" not in frames
    assert await status("broken-turn") == "interrupted"
    with pytest.raises(AppError) as interrupted:
        await retry(StreamMessageIn(content="失败", request_key="broken-turn"))
    assert interrupted.value.code == ErrorCode.VERSION_CONFLICT


def test_provider_body_not_exposed():
    assert 'secret-token' not in runtime.model_error_message(RuntimeError('secret-token private-body'))

def test_bad_json_shape_becomes_recoverable_tool_result(monkeypatch):
    async def stream(calls=None,content=None):
        yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=content,tool_calls=calls),finish_reason=None)])
    call=SimpleNamespace(index=0,id='call-1',function=SimpleNamespace(name='get_customer_overview',arguments='[]'))
    create=AsyncMock(side_effect=[stream([call]),stream(content='请提供有效的客户编号')])
    client=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)),close=AsyncMock())
    monkeypatch.setattr(runtime,'_client',lambda:client)
    monkeypatch.setattr(runtime,'_history',AsyncMock(return_value=[{'role':'user','content':'test'}]))
    monkeypatch.setattr(settings,'deepseek_api_key','fake')
    handler=AsyncMock();monkeypatch.setattr(TOOLS['get_customer_overview'],'handler',handler)
    row=SimpleNamespace(id=1,user_id=101,deleted_at=None,title='test',context_type=None,context_id=None)
    session=SimpleNamespace(add=lambda row:None,commit=AsyncMock(),get=AsyncMock(return_value=row))
    result=asyncio.run(runtime.run_turn(session,agent_session=row,user=make_user(permissions={'customer:view'}),text='test'))
    assert result['reply']=='请提供有效的客户编号'
    assert result['actions']==[]
    handler.assert_not_awaited()
    assert '工具参数必须是对象' in str(create.await_args.kwargs['messages'])
    client.close.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize('outcome', ['saved', 'failed', 'timeout'])
async def test_stream_cancel_persists_partial_reply_and_propagates(monkeypatch, outcome):
    """ASGI 断线注入 CancelledError 时，已吐出的回复不能从会话历史消失。"""
    class OneChunkThenWait:
        def __init__(self):
            self.sent = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self.sent:
                self.sent = True
                return SimpleNamespace(
                    choices=[SimpleNamespace(
                        delta=SimpleNamespace(content='部分回复', tool_calls=[]),
                        finish_reason=None,
                    )]
                )
            await asyncio.Event().wait()

    class Session:
        def __init__(self):
            self.rows = []
            self.commits = 0
            self.attempts = 0
            self.rollbacks = 0

        def add(self, row):
            self.rows.append(row)

        async def commit(self):
            self.attempts += 1
            if self.attempts == 2 and outcome == 'failed':
                raise RuntimeError('isolated storage failure')
            if self.attempts == 2 and outcome == 'timeout':
                await asyncio.Event().wait()
            self.commits += 1

        async def rollback(self):
            self.rollbacks += 1

        async def get(self, model, identity, **kwargs):
            assert model.__name__ == 'AgentSession' and identity == 1
            return agent_session

    stream = OneChunkThenWait()
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(
            create=AsyncMock(return_value=stream),
        )),
        close=AsyncMock(),
    )
    monkeypatch.setattr(runtime, '_client', lambda: client)
    monkeypatch.setattr(runtime, '_history', AsyncMock(return_value=[]))
    monkeypatch.setattr(settings, 'deepseek_api_key', 'isolated-test-key')
    if outcome == 'timeout':
        original_scope = runtime.anyio.move_on_after
        def short_scope(seconds, *, shield):
            assert seconds == 5 and shield
            return original_scope(0.01, shield=shield)
        monkeypatch.setattr(runtime.anyio, 'move_on_after', short_scope)
    session = Session()
    agent_session = SimpleNamespace(id=1, user_id=101, deleted_at=None, title='新会话', context_type=None, context_id=None)
    events = runtime.run_turn_events(
        session,
        agent_session=agent_session,
        user=make_user(permissions=set()),
        text='你好',
    )

    assert await events.__anext__() == ('user_message', {'content': '你好'})
    assert await events.__anext__() == ('delta', {'text': '部分回复'})
    with pytest.raises(asyncio.CancelledError):
        await events.athrow(asyncio.CancelledError())

    assistants = [row for row in session.rows if getattr(row, 'role', None) == 'assistant']
    assert [row.content for row in assistants] == ['部分回复\n\n（连接中断，以上为已生成的部分）']
    assert session.commits == (2 if outcome == 'saved' else 1)
    assert session.rollbacks == 1
    client.close.assert_awaited_once()

def test_commentary_failure_hides_provider_body(monkeypatch):
    import openai
    class Client:
        def __init__(self,**kwargs):
            assert kwargs['max_retries']==0
            assert kwargs['timeout']<=20
            self.chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(side_effect=RuntimeError('secret-token'))))
        async def close(self):pass
    monkeypatch.setattr(openai,'AsyncOpenAI',Client)
    monkeypatch.setattr(settings,'deepseek_api_key','fake')
    monkeypatch.setattr(settings,'agent_commentary_enabled',True)
    text,note=asyncio.run(commentary.build_commentary('risk-analysis',{'amount':1}))
    assert text is None and 'secret-token' not in note
    assert '本地统计结果不受影响' in note

@pytest.mark.parametrize('name,payload,permissions', [
    ('customer_summary', {'customer_id':1}, set()),
    ('opportunity_analysis', {'opportunity_id':1}, set()),
    ('product_recommendation', {'customer_id':1,'opportunity_id':None}, {'product:view'}),
    ('pricing_analysis', {'customer_id':None}, set()),
    ('quote_draft', {'customer_id':None}, {'opportunity:view'}),
    ('followup_suggestion', {'customer_id':None,'lead_id':1}, set()),
    ('risk_analysis', {}, set()),
])
def test_analysis_denies_missing_module_permission_before_query(name,payload,permissions):
    from app.modules.agent import router
    with pytest.raises(AppError) as exc:
        asyncio.run(getattr(router,name)(payload=SimpleNamespace(**payload),user=make_user(permissions=permissions),session=None))
    assert exc.value.http_status == 403


@pytest.mark.anyio
@pytest.mark.parametrize("can_manage_price", [False, True])
async def test_quote_suggestion_uses_only_visible_prices(monkeypatch, can_manage_price):
    from decimal import Decimal

    from app.modules.agent import insights, router
    from app.modules.opportunity import service as opportunity_service
    from app.modules.pricing import service as pricing_service

    monkeypatch.setattr(opportunity_service, "get_visible_opportunity", AsyncMock(
        return_value=SimpleNamespace(id=1, title="报价核对", customer_id=None),
    ))
    monkeypatch.setattr(insights, "_opportunity_items", AsyncMock(return_value=[
        SimpleNamespace(id=11, sku_id=1, quantity=Decimal("2")),
        SimpleNamespace(id=12, sku_id=2, quantity=Decimal("3")),
    ]))
    monkeypatch.setattr(pricing_service, "calculate_price", AsyncMock(side_effect=[
        {"recommended_price": Decimal("41.23"), "sku": {}, "standard_price": None,
         "minimum_price": None, "protection_price": None, "approval_required": False},
        {"recommended_price": Decimal("12.50"), "sku": {}, "standard_price": None,
         "minimum_price": None, "protection_price": None, "approval_required": False,
         "price_rule": {"guide_price": Decimal("12.50")}},
    ]))
    build_commentary = AsyncMock(return_value=(None, None))
    monkeypatch.setattr(router, "build_commentary", build_commentary)
    permissions = {"agent:use", "opportunity:view", "product:view"}
    if can_manage_price:
        permissions.add("price:manage")

    response = await router.quote_draft(
        payload=SimpleNamespace(opportunity_id=1, customer_id=None),
        user=make_user(permissions=permissions),
        session=None,
    )
    result = response["data"]
    model_payload = build_commentary.await_args.args[1]
    for payload in (result, model_payload):
        hidden_line, public_line = payload["items"]
        assert hidden_line["suggested_price"] == (Decimal("41.23") if can_manage_price else None)
        assert hidden_line["amount"] == (Decimal("82.46") if can_manage_price else None)
        assert public_line["suggested_price"] == Decimal("12.50")
        assert public_line["amount"] == Decimal("37.50")
        assert payload["suggested_total"] == (Decimal("119.96") if can_manage_price else None)


@pytest.mark.anyio
@pytest.mark.parametrize(("quote", "approval", "hard_floor", "expected"), [
    (None, False, False, "建议报价"),
    ("96.1250", True, False, "需要审批"),
    ("90", False, True, "不能提交"),
    ("100", False, False, "未触发价格审批"),
])
async def test_ai_pricing_distinguishes_reference_range_from_approval(
    monkeypatch, quote, approval, hard_floor, expected,
):
    from decimal import Decimal

    from app.modules.agent import router
    from app.modules.agent.schema import PricingAnalysisIn
    from app.modules.pricing import service

    calculate = AsyncMock(return_value={
        "recommended_price": Decimal("100"), "recommended_range": [Decimal("96"), Decimal("104")],
        "minimum_price": Decimal("98"), "protection_price": None, "sku": {}, "quantity": Decimal("1.125"),
        "customer_id": None, "currency": "CNY", "cost": {}, "standard_price": None, "profit": None,
        "profit_rate": None, "approval_required": approval, "approval_triggers": {"below_hard_floor": hard_floor},
    })
    monkeypatch.setattr(service, "calculate_price", calculate)
    monkeypatch.setattr(router, "build_commentary", AsyncMock(return_value=(None, None)))
    result = await router.pricing_analysis(
        payload=PricingAnalysisIn(sku_id=1, quantity="1.125", quoted_price=quote, logistics_cost="0.35"),
        user=make_user(permissions={"product:view", "price:manage"}),
        session=None,
    )
    args = calculate.await_args.kwargs
    assert args["quantity"] == Decimal("1.125")
    assert args["quoted_price"] == (Decimal(quote) if quote else None)
    assert args["logistics_cost"] == Decimal("0.35")
    assert expected in result["data"]["insights"][0]
    assert any("参考区间 ¥96–¥104" in line for line in result["data"]["insights"])
    assert all("授权区间" not in line for line in result["data"]["insights"])


def test_opportunity_detail_does_not_read_other_modules_without_permission(db_session):
    from app.modules.agent.tools import get_opportunity_detail, ToolContext
    from app.modules.opportunity.model import Opportunity, OpportunityItem
    from app.modules.product.model import Sku
    for model in (Sku,OpportunityItem): model.__table__.create(db_session.get_bind(),checkfirst=True)
    customer=Customer(name='test',level='A',status='active',pool_status='private',owner_id=101)
    db_session.add(customer);db_session.flush()
    from tests.conftest import follow_customer
    follow_customer(db_session, customer.id, 101)
    opp=Opportunity(customer_id=customer.id,title='test',owner_id=101,stage_id=1,status='open')
    db_session.add(opp);db_session.flush()
    ctx=ToolContext(SyncSessionAsAsync(db_session),make_user(101,permissions={'opportunity:view'}),1)
    # FollowUp 表未创建：如果缺权限时仍执行查询，本测试会直接失败。
    result=asyncio.run(get_opportunity_detail(ctx,opp.id))
    assert result['quotes']==[] and result['recent_followups']==[]
    assert len(result['unavailable_blocks'])==2


def test_opportunity_detail_hides_system_followup_without_source_permission(db_session):
    from app.modules.agent.tools import get_opportunity_detail, ToolContext
    from app.modules.followup.model import FollowUp
    from app.modules.opportunity.model import Opportunity, OpportunityItem
    from app.modules.product.model import Sku
    from app.modules.quote.model import Quote
    from app.modules.sample.model import SampleRequest

    for model in (Sku, OpportunityItem, FollowUp, Quote, SampleRequest):
        model.__table__.create(db_session.get_bind(), checkfirst=True)
    customer = Customer(name="test-source", level="A", status="active", pool_status="private", owner_id=101)
    db_session.add(customer)
    db_session.flush()
    from tests.conftest import follow_customer
    follow_customer(db_session, customer.id, 101)
    opp = Opportunity(customer_id=customer.id, title="test-source", owner_id=101, stage_id=1, status="open")
    db_session.add(opp)
    db_session.flush()
    quote = Quote(quote_no="Q-SOURCE", customer_id=customer.id, opportunity_id=opp.id, owner_id=101)
    db_session.add(quote)
    db_session.flush()
    db_session.add_all([
        FollowUp(opportunity_id=opp.id, quote_id=quote.id, customer_id=customer.id,
                 owner_id=101, followup_type="系统", content="报价金额 9876.54"),
        FollowUp(opportunity_id=opp.id, customer_id=customer.id,
                 owner_id=999, followup_type="电话", content="普通沟通记录"),
    ])
    db_session.flush()
    ctx = ToolContext(SyncSessionAsAsync(db_session), make_user(101, permissions={"opportunity:view", "followup:view"}), 1)
    result = asyncio.run(get_opportunity_detail(ctx, opp.id))
    assert [row["content"] for row in result["recent_followups"]] == ["普通沟通记录"]

@pytest.mark.anyio
async def test_failed_agent_action_cannot_be_relabelled_as_cancelled(monkeypatch):
    from app.modules.agent import router
    action = SimpleNamespace(id=7, status='failed')
    monkeypatch.setattr(router, '_get_action', AsyncMock(return_value=action))
    session = SimpleNamespace(refresh=AsyncMock())
    with pytest.raises(AppError) as exc:
        await router.cancel_action(7, SimpleNamespace(reason='不再处理'), make_user(permissions={'agent:use'}), session)
    session.refresh.assert_awaited_once_with(action, with_for_update=True)
    assert exc.value.http_status == 400
    assert action.status == 'failed'


@pytest.mark.anyio
async def test_only_failed_agent_execution_can_retry(monkeypatch):
    from app.modules.agent import router
    row = SimpleNamespace(id=9, status='running', session_id=3)
    owner_session = SimpleNamespace(user_id=101, deleted_at=None)
    db = SimpleNamespace(get=AsyncMock(side_effect=[row, owner_session]))
    retry = AsyncMock()
    monkeypatch.setattr(router.runtime, 'retry_tool_call', retry)
    with pytest.raises(AppError) as exc:
        await router.retry_execution(9, make_user(101, permissions={'agent:use'}), db)
    assert exc.value.http_status == 400
    retry.assert_not_awaited()
