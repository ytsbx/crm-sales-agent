"""新能力经过实际 SQL、业务校验和 Agent 运行链路；仅使用内存 SQLite。"""
import re
from datetime import date, timedelta
from pathlib import Path
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import event

from app.core.config import settings
from app.core.errors import AppError
from app.modules.agent import runtime, tools
from app.modules.agent.usage_catalog import MODULES
from app.modules.order.model import OrderShipmentBatch, OrderShipmentBatchItem, SalesOrder, SalesOrderItem
from app.modules.agent.model import AgentExecution, AgentMessage, AgentSession
from app.modules.approval.model import ApprovalDefinition, ApprovalInstance, ApprovalRecord
from app.modules.quote import lifecycle, router as quotes, service
from app.modules.quote.model import QuoteCharge, QuoteVersion
from app.modules.quote.schema import SendRequest
from tests.conftest import make_user
from test_batch7_cost_lifecycle import case, build, USER, NOW  # noqa: F401


def context(session, user=USER):
    return tools.ToolContext(session=session, user=user, agent_session_id=1)


@pytest.mark.anyio
async def test_comparison_real_snapshots_and_arbitrary_pair(case):
    raw, session, quote, version = case
    item = await build(raw, session, version, cost="complete")
    # Clone creates actual saved snapshots, then compare V1/V3 (not just adjacent).
    second = await service.create_version(session, quote=quote, user=USER)
    third = await service.create_version(session, quote=quote, user=USER)
    third_item = (await service.version_items(session, third.id))[0]
    third_item.quantity = Decimal("3")
    third_item.quoted_price = Decimal("120.25")
    await service.recalc_version(session, third)
    second.approval_status = "approved"
    raw.commit()
    before = (quote.status, quote.current_version_id, third.total_amount, item.quoted_price)
    pair = await tools.compare_quote_versions(context(session), quote_no=quote.quote_no,
        from_version=1, to_version=3)
    assert "V1 → V3" in pair["reply"]
    assert "360.75" in pair["reply"] and "120.25" in pair["reply"]
    assert "数量" in pair["reply"] and "单价" in pair["reply"]
    assert f"/quotes/{quote.id}" in pair["reply"]
    latest = await tools.compare_quote_versions(context(session), quote_id=quote.id)
    assert "V2 → V3" in latest["reply"]
    assert (quote.status, quote.current_version_id, third.total_amount, item.quoted_price) == before
    # API defaults continue to compare every version.
    api = await quotes.compare_versions(quote.id, USER, session)
    assert len(api["data"]["versions"]) == 3


@pytest.mark.anyio
async def test_missing_private_versions_and_data_scope(case):
    raw, session, quote, version = case
    await build(raw, session, version, cost="complete")
    hidden = await service.create_version(session, quote=quote, user=USER)
    hidden.created_by = 999
    # 2026-12-07 主人选 A：报价负责人、客户跟进人也算自己人。
    # 这张单 owner=1、客户 1 的跟进人也是 1，USER 天然看得见；
    # 得把归属和跟进关系一起转给 999，才剩得下"局外人"。
    quote.owner_id = 999
    from app.modules.customer.model import CustomerFollower
    raw.query(CustomerFollower).filter(
        CustomerFollower.customer_id == quote.customer_id
    ).update({"user_id": 999})
    quote.status = "approved"
    raw.commit()
    data = await tools.compare_quote_versions(context(session), quote_id=quote.id, from_version=1, to_version=2)
    assert "未找到两个指定的可见版本" in data["reply"]
    outsider = make_user(888, permissions={"quote:view"})
    for lookup in ({"quote_id": quote.id}, {"quote_no": quote.quote_no}):
        with pytest.raises(AppError):
            await tools.compare_quote_versions(context(session, outsider), **lookup)
    with pytest.raises(AppError):
        await tools.explain_quote_blocker(context(session, outsider), "pdf", quote_id=quote.id)
    assert hidden.created_by == 999


@pytest.mark.anyio
async def test_comparison_includes_freight_terms_and_honest_pagination(case):
    raw, session, quote, version = case
    await build(raw, session, version, cost="complete")
    second = await service.create_version(session, quote=quote, user=USER)
    charges = await service.version_charges(session, second.id)
    charges[0].amount = Decimal("10")
    raw.add(QuoteCharge(quote_version_id=second.id, amount=Decimal("-5"), is_discount=True))
    second.trade_terms = "国内含运费"
    second.payment_terms = "月结30天"
    second.delivery_terms = "确认后7天"
    second.valid_until_snapshot = date.today() + timedelta(days=10)
    await service.recalc_version(session, second)
    raw.commit()
    first = await tools.compare_quote_versions(context(session), quote_id=quote.id)
    last = await tools.compare_quote_versions(context(session), quote_id=quote.id, page=2)
    assert first["total_changes"] == 6
    assert "还有差异" in first["reply"]
    assert "运费" in first["reply"] and "10.00" in first["reply"]
    assert "月结30天" in first["reply"] + last["reply"] and "确认后7天" in first["reply"] + last["reply"]
    assert "有效期" in last["reply"] and "第2页展示 1 项" in last["reply"]
    assert "cost_total" not in first["reply"] and "毛利" not in first["reply"]


@pytest.mark.anyio
async def test_approval_matches_real_api_with_history(case):
    raw, session, quote, version = case
    definition = ApprovalDefinition(code="agent-check", name="测试审批", business_type="quote_version")
    raw.add(definition); raw.flush()
    instance = ApprovalInstance(definition_id=definition.id, business_type="quote_version",
        business_id=version.id, applicant_id=1, status="pending", current_node="manager",
        summary={"node_label": "主管审批", "current_assignee_name": "指定审批人"})
    raw.add(instance); raw.flush()
    raw.add(ApprovalRecord(approval_instance_id=instance.id, node_code="manager", action="reject",
        comment="请确认数量", approver_id=1))
    version.approval_status = "pending"
    raw.commit()
    result = await tools.get_approval_progress(context(session), quote_no=quote.quote_no)
    assert "待审批" in result["reply"] and "指定审批人" in result["reply"]
    assert "请确认数量" in result["reply"] and "未记录等待原因" in result["reply"]
    listing = await tools.get_approval_progress(context(session),pending_for_me=False)
    assert listing["total"] == 1 and "本人提交" in listing["reply"]
    outsider = make_user(888, permissions={"quote:view"})
    with pytest.raises(AppError):
        await tools.get_approval_progress(context(session, outsider), approval_id=instance.id)
    with pytest.raises(AppError):
        await tools.get_approval_progress(context(session, make_user(1)), approval_id=instance.id)


@pytest.mark.anyio
@pytest.mark.parametrize("operation", ["mark_sent", "pdf"])
@pytest.mark.parametrize("failure", ["approval", "cost", "unit", "freight", "none"])
async def test_diagnostic_matches_actual_business_gate_without_writes(case, operation, failure):
    raw, session, quote, version = case
    item = await build(raw, session, version, cost="partial" if failure == "cost" else "complete")
    quote.status = "approved"
    version.approval_status = "not_submitted" if failure == "approval" else "approved"
    if failure == "unit":
        item.unit_snapshot = None
    else:
        item.unit_snapshot = "件"
    if failure == "freight":
        for charge in await service.version_charges(session, version.id):
            charge.logistics_confirmed_at = None
    raw.commit()
    writes = []
    def watch(conn, cursor, statement, params, context, many):
        if statement.lstrip().split()[0].upper() in {"INSERT", "UPDATE", "DELETE"}:
            writes.append(statement)
    event.listen(raw.get_bind(), "before_cursor_execute", watch)
    try:
        result = await tools.explain_quote_blocker(context(session), operation, quote_id=quote.id)
    finally:
        event.remove(raw.get_bind(), "before_cursor_execute", watch)
    assert not writes
    assert version.sent_at is None and quote.status == "approved"
    # 正式报价已允许普通 SKU 留空单位。允许的场景只运行对应校验，不发送、不生成文件。
    blocked = failure not in {"none", "unit"}
    try:
        if operation == "pdf":
            # Real HTTP handler rejects before rendering when blocked.
            if blocked:
                await quotes.download_pdf(version.id, USER, session)
            else:
                await service.ensure_version_pdf_exportable(session, version)
        else:
            if blocked:
                from app.modules.notification.model import BusinessEvent
                BusinessEvent.__table__.create(raw.get_bind(), checkfirst=True)
                await lifecycle.mark_version_sent(session, quote=quote, version=version,
                    operator_id=1, payload=SendRequest(channel="微信", receiver="隔离接收人"))
            else:
                await lifecycle.ensure_version_sendable(session, quote=quote, version=version)
    except AppError as exc:
        assert blocked and result["reason"] == exc.message
    else:
        assert not blocked and result["reason"] is None


@pytest.mark.anyio
async def test_diagnostic_old_expired_and_permissions(case):
    raw, session, quote, version = case
    await build(raw, session, version, cost="complete")
    version.approval_status = "approved"
    quote.status = "approved"
    quote.valid_until = date.today() - timedelta(days=2)
    raw.commit()
    result = await tools.explain_quote_blocker(context(session), "mark_sent", quote_id=quote.id)
    assert "过有效期" in result["reply"]
    readonly = make_user(1, permissions={"quote:view"}, data_scope="all")
    result = await tools.explain_quote_blocker(context(session, readonly), "mark_sent", quote_id=quote.id)
    assert "没有管理报价的权限" in result["reply"]
    other = await service.create_version(session, quote=quote, user=USER)
    result = await tools.explain_quote_blocker(context(session), "mark_sent", quote_id=quote.id, version_no=1)
    assert "不是当前版本" in result["reply"]
    with pytest.raises(AppError):
        await tools.explain_quote_blocker(context(session), "submit", quote_id=quote.id)
    assert other.sent_at is None


def test_tool_selection_permissions_and_schema():
    viewer = make_user(1, permissions={"quote:view"})
    names = lambda user, query: {x["function"]["name"] for x in tools.openai_tools(user, query=query)}
    assert "compare_quote_versions" in names(viewer, "这两个报价版本差在哪")
    assert "calculate_price" not in names(viewer, "查客户")
    assert "get_approval_progress" in names(viewer, "我的审批进度")
    for user in [make_user(1), make_user(1, permissions={"customer:view"})]:
        assert not tools.BUSINESS_QUERY_TOOLS & names(user, "审批版本不能导出")
    assert "get_approval_progress" in names(make_user(1, permissions={"sample:view"}), "审批")
    assert not tools.BUSINESS_QUERY_TOOLS & names(viewer, "查客户")
    assert set().union(*(names for _, names in tools.TOOL_GROUPS)) == set(tools.TOOLS)
    with pytest.raises(AppError):
        tools.validate_tool_arguments(tools.TOOLS["explain_quote_blocker"], {"operation": "submit"})


@pytest.mark.parametrize("question,required", [
    ("查客户甲的联系人", {"search_customers", "get_customer_overview", "get_contact"}),
    ("为客户创建任务提醒", {"search_customers", "create_task"}),
    ("给客户安排下周寄样任务", {"search_customers", "create_task"}),
    ("核价并生成报价草稿", {"list_sku_options", "calculate_price", "create_quote_draft"}),
    ("订单还有多少应收和回款", {"get_order", "get_receivables_summary"}),
    ("给客户记录跟进", {"search_customers", "create_followup"}),
    ("物流运费试算", {"search_skus", "calculate_logistics"}),
])
def test_existing_workflows_keep_dependencies(question, required):
    admin = make_user(1, roles={"admin"})
    selected = {x["function"]["name"] for x in tools.openai_tools(admin, query=question)}
    assert required <= selected
    assert len(selected) < len(tools.TOOLS)


@pytest.mark.anyio
@pytest.mark.parametrize("text", ["这个报价提交审批失败是什么原因？", "为什么无法发送邮件？"])
async def test_unsupported_diagnosis_never_substitutes_other_operations(case, monkeypatch, text):
    raw, session, quote, version = case
    for model in (AgentSession, AgentMessage):
        model.__table__.create(raw.get_bind(), checkfirst=True)
    chat = AgentSession(user_id=1, title="能力边界")
    raw.add(chat); raw.commit()
    client = AsyncMock(side_effect=AssertionError("不应调用模型或其他诊断"))
    monkeypatch.setattr(runtime, "_client", client)
    result = await runtime.run_turn(session, agent_session=chat, user=USER, text=text)
    assert "不能代替" in result["reply"]
    assert not result["actions"] and not result["tool_calls"]
    client.assert_not_called()
    guarded = await tools.explain_quote_blocker(
        tools.ToolContext(session, USER, chat.id, request_text=text), "mark_sent", quote_id=1)
    assert guarded["unsupported"]
    assert version.sent_at is None


@pytest.mark.parametrize("text", [
    "报价提交审批为什么必须先确认成本？",
    "提交审批需要哪些资料，为什么这么麻烦",
    "转订单需要什么条件？", "如何发送邮件？", "提交审批的规则是什么？",
    "提交审批的规则里，哪些资料不能漏？", "转订单流程有哪些条件不能缺？",
    "提交审批为什么不能跳过成本确认？",
])
def test_rule_questions_are_not_unsupported_operation_failures(text):
    assert tools.unsupported_quote_diagnostic_reply(text) is None


def test_reported_error_remains_a_failure_not_a_rule_question():
    assert tools.quote_diagnostic_operation("转订单的时候提示运费未确认，这是为什么") == "convert"


@pytest.mark.anyio
async def test_ordinary_rule_question_reaches_model_and_saves_answer(case, monkeypatch):
    raw, session, quote, version = case
    for model in (AgentSession, AgentMessage):
        model.__table__.create(raw.get_bind(), checkfirst=True)
    chat = AgentSession(user_id=1, title="规则咨询")
    raw.add(chat);raw.commit()
    reply = "确认成本用于判断报价是否满足正式报价条件。"
    async def stream():
        yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=reply,tool_calls=[]),finish_reason=None)])
    create = AsyncMock(return_value=stream())
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)),close=AsyncMock())
    monkeypatch.setattr(runtime,"_client",lambda:client)
    monkeypatch.setattr(settings,"deepseek_api_key","isolated-key")
    result=await runtime.run_turn(session,agent_session=chat,user=USER,text="报价提交审批为什么必须先确认成本？")
    assert result["reply"]==reply and "不支持" not in result["reply"]
    assert create.await_count==1 and result["actions"]==[]
    assert raw.query(AgentMessage).filter_by(role="assistant").one().content==reply


def test_topic_switch_and_followup_do_not_accumulate_unrelated_tool_groups():
    admin=make_user(1,roles={"admin"})
    selected=lambda query,previous: {t["function"]["name"] for t in tools.openai_tools(admin,query=query,previous_queries=previous)}
    quote_tools={"compare_quote_versions","get_approval_progress","explain_quote_blocker"}
    orders=selected("我的订单进度",("比较报价的两个版本","审批到哪了"))
    assert "list_order_progress" in orders and not quote_tools & orders
    followup=selected("再看第二版",("继续","比较报价的两个版本","我的订单进度"))
    assert "compare_quote_versions" in followup and "list_order_progress" not in followup
    assert "get_sample_progress" in selected("它现在怎么样了",("查打样进度","比较报价"))
    assert len(selected("你好",()))==len(tools.TOOLS)


@pytest.mark.anyio
async def test_default_comparison_reports_insufficient_versions_without_invented_selection(case):
    raw,session,quote,version=case
    result=await tools.compare_quote_versions(context(session),quote_id=quote.id)
    assert "当前可见版本不足两个" in result["reply"] and "指定" not in result["reply"]


@pytest.mark.anyio
async def test_already_sent_is_not_reported_as_blocked(case):
    raw,session,quote,version=case
    version.sent_at=NOW
    version.approval_status="approved"
    quote.status="sent"
    raw.commit()
    from app.modules.notification.model import BusinessEvent
    BusinessEvent.__table__.create(raw.get_bind(),checkfirst=True)
    result=await tools.explain_quote_blocker(context(session),"mark_sent",quote_id=quote.id)
    assert result["status"]=="already_sent" and result["reason"] is None
    assert "不是操作失败" in result["reply"] and "首先遇到" not in result["reply"]
    assert await lifecycle.mark_version_sent(session,quote=quote,version=version,operator_id=1,
        payload=SendRequest(channel="微信",receiver="隔离接收人")) is False


@pytest.mark.anyio
async def test_followup_keeps_quote_tool_and_returns_actual_comparison(case,monkeypatch):
    raw,session,quote,version=case
    await build(raw,session,version,cost="complete")
    await service.create_version(session,quote=quote,user=USER)
    for model in (AgentSession,AgentMessage,AgentExecution):model.__table__.create(raw.get_bind(),checkfirst=True)
    chat=AgentSession(user_id=1,title="追问上下文")
    raw.add(chat);raw.flush()
    raw.add_all([AgentMessage(session_id=chat.id,role="user",content="查我的订单"),
                 AgentMessage(session_id=chat.id,role="user",content="比较报价COST-Q的版本")])
    raw.commit()
    async def stream():
        call=SimpleNamespace(index=0,id="compare-1",function=SimpleNamespace(name="compare_quote_versions",arguments='{"quote_id":1}'))
        yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=None,tool_calls=[call]),finish_reason=None)])
    create=AsyncMock(return_value=stream())
    client=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)),close=AsyncMock())
    monkeypatch.setattr(runtime,"_client",lambda:client)
    monkeypatch.setattr(settings,"deepseek_api_key","isolated-key")
    result=await runtime.run_turn(session,agent_session=chat,user=USER,text="再看第二版")
    names={t["function"]["name"] for t in create.await_args.kwargs["tools"]}
    assert "compare_quote_versions" in names and "get_order" not in names
    assert "V1 → V2" in result["reply"] and create.await_count==1


@pytest.mark.anyio
@pytest.mark.parametrize("question,tool_name,args,expected", [
    ("这个报价为什么不能导出PDF？", "explain_quote_blocker", '{"quote_id":1,"operation":"pdf"}', "未通过审批"),
    ("我提交的待审批有哪些？", "get_approval_progress", '{"pending_for_me":false}', "本人提交"),
    ("比较这个报价的两个版本", "compare_quote_versions", '{"quote_id":1}', "V1 → V2"),
])
async def test_real_agent_returns_sql_result_with_one_model_call(case, monkeypatch, question, tool_name, args, expected):
    raw, session, quote, version = case
    for model in (AgentSession, AgentMessage, AgentExecution):
        model.__table__.create(raw.get_bind(), checkfirst=True)
    chat = AgentSession(user_id=1, title="能力验收")
    if tool_name == "compare_quote_versions":
        await build(raw, session, version, cost="complete")
        await service.create_version(session, quote=quote, user=USER)
    raw.add(chat); raw.commit()
    async def stream():
        call = SimpleNamespace(index=0, id="call-1", function=SimpleNamespace(
            name=tool_name, arguments=args))
        yield SimpleNamespace(choices=[SimpleNamespace(
            delta=SimpleNamespace(content=None, tool_calls=[call]), finish_reason=None)])
    create = AsyncMock(return_value=stream())
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)), close=AsyncMock())
    monkeypatch.setattr(runtime, "_client", lambda: client)
    monkeypatch.setattr(settings, "deepseek_api_key", "isolated-fake-key")
    result = await runtime.run_turn(session, agent_session=chat, user=USER, text=question)
    assert expected in result["reply"] and "](/" in result["reply"]
    assert create.await_count == 1
    assert result["actions"] == []
    assert raw.query(AgentExecution).one().tool_name == tool_name
    assert raw.query(AgentMessage).filter_by(role="assistant").one().content == result["reply"]
    assert version.approval_status == "not_submitted" and version.sent_at is None



@pytest.mark.anyio
@pytest.mark.parametrize("question,permissions,expected", [
    ("我是新来的业务，我怎么学习产品", ("product:view", "order:view"), ("产品中心", "规格 SKU", "/library")),
    ("我是创建这个系统的业务主管，我需要怎么把新人培训放在这个系统，而不是重复培训",
     ("order:view", "order:manage", "file:manage", "task:view", "task:manage"), ("上传资料", "销售任务", "/library")),
    ("销售目标是做什么的", ("customer:view", "task:view"), ("/tasks?view=goals", "月度考核", "实际完成情况")),
    ("销售任务这个模块是干嘛的", ("task:view",), ("/tasks", "具体的销售待办", "截止时间")),
    ("销售目标和销售任务分别是做什么的", ("customer:view", "task:view"), ("/tasks?view=goals", "/tasks")),
    ("销售目标和销售任务有什么区别", ("customer:view", "task:view"),
     ("/tasks?view=goals", "/tasks", "实际完成情况", "具体的销售待办")),
    ("销售任务这个模块是干嘛的", (), ("销售任务", "缺少该模块的查看权限")),
    ("销售目标怎么建立任务", ("customer:view", "task:view", "task:manage"),
     ("/tasks?view=goals", "/tasks", "新建任务", "主管确认后才派发")),
    ("销售目标怎么建立任务", ("customer:view", "task:view"),
     ("/tasks?view=goals", "/tasks", "缺少执行该操作的权限")),
    ("销售目标怎么用", ("customer:view", "task:view"),
     ("/tasks?view=goals", "聚水潭", "销售主管")),
    ("销售目标怎么用", ("customer:view", "task:view", "settings:manage"),
     ("/tasks?view=goals", "查看明细", "销售主管")),
    ("怎么在销售目标建立目标", ("customer:view", "task:view", "settings:manage"),
     ("/tasks?view=goals", "任务管理权限", "销售主管")),
    ("怎么在销售目标建立目标", ("customer:view", "task:view"),
     ("/tasks?view=goals", "任务管理权限", "销售主管")),
    ("销售目标在这个系统里我怎么建立", ("customer:view", "task:view", "settings:manage"),
     ("/tasks?view=goals", "任务管理权限", "销售主管")),
    ("销售目标在这个系统里我怎么建立", ("customer:view", "task:view"),
     ("/tasks?view=goals", "任务管理权限", "销售主管")),
    ("怎么上传新人培训课件", (), ("有资料库", "缺少「查看订单」权限")),
])
async def test_usage_guidance_answers_real_workflows_without_model(case, monkeypatch, question, permissions, expected):
    raw, session, _, _ = case
    for model in (AgentSession, AgentMessage):
        model.__table__.create(raw.get_bind(), checkfirst=True)
    chat = AgentSession(user_id=1, title="系统指引")
    raw.add(chat)
    raw.commit()
    monkeypatch.setattr(runtime, "_client", Mock(side_effect=AssertionError("操作指引无需调用模型")))
    user = make_user(1, permissions=permissions)
    result = await runtime.run_turn(session, agent_session=chat, user=user, text=question)
    assert all(value in result["reply"] for value in expected)
    assert result["actions"] == [] and result["tool_calls"] == []
    assert raw.query(AgentMessage).filter_by(role="assistant").one().content == result["reply"]
    if "settings:manage" not in permissions:
        assert "设置月度目标" not in result["reply"]


@pytest.mark.parametrize("question", [
    "销售任务这个模块是干嘛的，顺便帮我查一下今天的任务",
    "这张订单是做什么的",
    "销售目标最近实际完成了多少",
    "帮我找新人培训课件",
    "销售目标完成了多少",
    "怎么设置销售目标并查一下我的订单",
    "帮我查产品 SKU",
])
def test_usage_guidance_does_not_intercept_data_requests(question):
    assert runtime.quick_usage_reply(question, USER) is None



def test_every_sidebar_path_has_usage_guidance_and_matches_display_name():
    source = (Path(__file__).resolve().parents[2] / "frontend/src/app/menu.ts").read_text(encoding="utf-8")
    menus = source.split("export const MENU_GROUPS", 1)[1].split("export const MENUS", 1)[0]
    entries = re.findall(r"path:\s*'([^']+)',\s*label:\s*'([^']+)'", menus)
    assert {(path, label) for label, path, _, _ in MODULES} == set(entries)
    assert len(entries) == len(MODULES)


@pytest.mark.parametrize("role,permissions,question,expected", [
    ("admin", (), "销售目标咋建", "设置月度目标"),
    ("admin", (), "去哪开报价？从哪儿进", "新建报价"),
    ("admin", (), "报 价 怎么新建报价版本", "新版成为当前草稿"),
    ("admin", (), "在哪录入回款", "聚水潭"),
    ("admin", (), "修改交期在哪点", "聚水潭"),
    ("admin", (), "如何登记退货", "聚水潭"),
    ("admin", (), "历史月份运费哪里看", "明细报表 → 运费明细"),
    ("admin", (), "怎么新建线索", "/leads"),
    ("salesperson", ("lead:view",), "怎么新建线索", "缺少执行该操作的权限"),
    ("salesperson", ("wecom:view", "wecom:import"), "在哪预览生成线索", "缺少执行该操作的权限"),
    ("admin", (), "订单中心怎么用", "聚水潭"),
    ("salesperson", ("order:view",), "怎么新建销售订单", "线下大货和定制订单"),
    ("salesperson", ("order:view",), "怎么新建订单", "线下大货和定制订单"),
    ("admin", (), "如何登记发货", "聚水潭"),
    ("salesperson", ("order:view", "order:manage"), "在哪登记回款", "聚水潭"),
    ("salesperson", ("order:view", "payment:manage"), "在哪登记回款", "聚水潭"),
    ("salesperson", ("quote:view", "quote:manage"), "怎么准备订单", "聚水潭"),
    ("admin", (), "作废报价在哪", "关联订单"),
    ("salesperson", (), "在哪里修改密码", "/settings?tab=profile"),
])
def test_system_catalog_matches_intent_and_permissions(role, permissions, question, expected, monkeypatch):
    monkeypatch.setattr(settings, "scheduler_enabled", False)
    user = make_user(1, permissions=permissions, roles=(role,))
    assert expected in runtime.quick_usage_reply(question, user)


@pytest.mark.anyio
@pytest.mark.parametrize("order_status", [None, "pending", "cancelled"])
async def test_quote_void_diagnosis_matches_the_action_gate(case, order_status):
    raw, session, quote, _ = case
    quote.status = "accepted"
    if order_status:
        raw.add(SalesOrder(id=71, quote_id=quote.id, customer_id=quote.customer_id,
                           owner_id=quote.owner_id, order_no="SO-VOID-GUIDE", status=order_status))
    raw.commit()
    assert runtime.quick_usage_reply("这张报价为什么不能作废", USER) is None
    result = await tools.explain_quote_blocker(context(session), "void", quote_no=quote.quote_no)
    if order_status:
        assert "已转成订单" in result["reason"]
        assert "id=71" not in result["reply"]
    else:
        assert result["reason"] is None and "填写原因" in result["reply"]
    assert quote.status == "accepted"



@pytest.mark.anyio
@pytest.mark.parametrize("order_status,quote_status,question,expected", [
    (None, "draft", "这张报价怎么不能转订单", "聚水潭"),
    (None, "draft", "这张报价为什么不能下单", "客户接受"),
    ("pending", "accepted", "Q202612020001 为什么不能转销售订单", "聚水潭"),
    ("cancelled", "accepted", "这张报价为什么不能转成订单", "聚水潭"),
    ("pending", "accepted", "这张报价为何不能作废", "已转成订单"),
])
async def test_quote_diagnostic_checks_real_record_without_model(case, monkeypatch, order_status, quote_status, question, expected):
    raw, session, quote, version = case
    for model in (AgentSession, AgentMessage, AgentExecution):
        model.__table__.create(raw.get_bind(), checkfirst=True)
    quote.quote_no = "Q202612020001"
    quote.status = quote_status
    if order_status:
        raw.add(SalesOrder(id=71, quote_id=quote.id, quote_version_id=version.id, customer_id=quote.customer_id,
                           owner_id=quote.owner_id, order_no="SO-PRIVATE", status=order_status))
    chat = AgentSession(user_id=1, title="报价诊断", context_type="quote", context_id=quote.id)
    raw.add(chat)
    raw.commit()
    monkeypatch.setattr(runtime, "_client", Mock(side_effect=AssertionError("已确定对象，直接只读检查")))
    user = make_user(1, permissions=("quote:manage", "quote:view", "order:manage"), data_scope="all")
    result = await runtime.run_turn(session, agent_session=chat, user=user, text=question)
    assert expected in result["reply"]
    if "转" in question:
        assert "客户接受" in result["reply"] and "仅同步" not in result["reply"]
        assert "转销售订单" not in result["reply"]
    assert "SO-PRIVATE" not in result["reply"]
    assert not result["actions"]
    assert result["tool_calls"][0]["tool"] == "explain_quote_blocker"
    assert raw.query(SalesOrder).count() == int(bool(order_status))
    assert quote.status == quote_status


@pytest.mark.parametrize("question", [
    "这张订单怎么不能作废",
    "Q202612020001 为何不能作废回款",
    "能解释作废规则为什么这样吗",
    "为什么不能作废报价，同时帮我查订单",
])
def test_quote_diagnostic_does_not_capture_other_workflows(question):
    assert tools.quote_diagnostic_operation(question) is None



@pytest.mark.anyio
@pytest.mark.parametrize("questions,expected", [
    (("销售目标怎么用", "那怎么建任务", "我看不到这个按钮"),
     ("实际完成情况", "新建任务", "新建任务")),
    (("销售目标怎么用", "那在哪里设置", "为什么我看不到按钮"),
     ("实际完成情况", "设置月度目标", "当前账号具备设置权限")),
    (("怎么新建线索", "我这里找不到入口"),
     ("线索中心", "如果页面仍没有对应入口")),
])
async def test_usage_followup_uses_only_recent_user_questions(case, monkeypatch, questions, expected):
    raw, session, _, _ = case
    for model in (AgentSession, AgentMessage):
        model.__table__.create(raw.get_bind(), checkfirst=True)
    chat = AgentSession(user_id=1, title="连续操作")
    raw.add(chat)
    raw.commit()
    monkeypatch.setattr(runtime, "_client", Mock(side_effect=AssertionError("已核实的连续指引无需模型")))
    user = make_user(1, roles=("admin",))
    for question, expectation in zip(questions, expected, strict=True):
        result = await runtime.run_turn(session, agent_session=chat, user=user, text=question)
        assert expectation in result["reply"]
        assert result["actions"] == [] and result["tool_calls"] == []


def test_usage_guide_for_changed_permissions_and_different_topic():
    restricted = make_user(1, permissions=("customer:view", "task:view"))
    reply = runtime.followup_usage_reply("我看不到这个按钮", restricted, ["那怎么建任务", "销售目标怎么用"])
    assert "/tasks" in reply and "缺少执行该操作的权限" in reply
    assert "点「新建任务」" not in reply
    explicit = runtime.quick_usage_reply("我看不到设置月度目标按钮", restricted)
    assert "销售主管" in explicit
    assert runtime.followup_usage_reply("我看不到按钮", restricted, ["帮我查回款", "销售目标怎么用"]) is None
    assert runtime.followup_usage_reply("帮我直接建任务", restricted, ["销售目标怎么用"]) is None
    overview = runtime.quick_usage_reply("这个系统怎么用？", restricted)
    assert "/customers" in overview and "/tasks" in overview
    assert "(/quotes)" not in overview



@pytest.mark.parametrize("name,path,permissions,_description", MODULES)
def test_every_menu_has_purpose_answer(name, path, permissions, _description):
    actor = make_user(1, roles=("admin",))
    reply = runtime.quick_usage_reply(f"{name}这个模块是干嘛的", actor)
    assert reply and f"]({path})" in reply



@pytest.mark.anyio
@pytest.mark.parametrize("status,batch_status,may_manage,question,expected", [
    ("pending", None, True, "这张订单为什么不能登记发货", "先点「排发货批次」"),
    ("cancelled", None, True, "这张订单为什么不能登记发货", "订单已取消"),
    ("pending", "cancelled", True, "SO202612020001 第2批怎么不能登记发货", "该批次已取消"),
    ("pending", "shipped", True, "第2批怎么不能登记发货", "该批次已登记发货"),
    ("pending", "planned", True, "第2批为什么不能登记发货", "第 2 批仍待发"),
    ("pending", "planned", False, "第2批为什么不能登记发货", "没有「订单管理」权限"),
])
async def test_agent_shipment_checks_visible_order_and_batch_without_mutation(
    case, monkeypatch, status, batch_status, may_manage, question, expected,
):
    raw, session, _, _ = case
    for model in (AgentSession, AgentMessage, AgentExecution, SalesOrderItem, OrderShipmentBatch, OrderShipmentBatchItem):
        model.__table__.create(raw.get_bind(), checkfirst=True)
    order = SalesOrder(id=70, customer_id=1, owner_id=1, order_no="SO202612020001", status=status)
    chat = AgentSession(user_id=1, title="发货诊断", context_type="order", context_id=order.id)
    raw.add_all([order, chat])
    raw.flush()
    if batch_status:
        order_item = SalesOrderItem(id=73, order_id=order.id, sku_snapshot="验收商品", quantity=1, unit_price=100, amount=100)
        batch = OrderShipmentBatch(id=72, order_id=order.id, batch_no=2, status=batch_status, created_at=NOW)
        raw.add_all([order_item, batch])
        raw.flush()
        raw.add(OrderShipmentBatchItem(batch_id=batch.id, order_item_id=order_item.id, planned_qty=1))
    raw.commit()
    user = make_user(1, permissions=("order:view", "order:manage") if may_manage else ("order:view",))
    monkeypatch.setattr(runtime, "_client", Mock(side_effect=AssertionError("发货诊断无需模型")))
    result = await runtime.run_turn(session, agent_session=chat, user=user, text=question)
    assert "聚水潭" in result["reply"] and "/orders" in result["reply"]
    assert result["actions"] == []
    assert result["tool_calls"][0]["tool"] == "explain_shipment_blocker"
    assert order.status == status
    if batch_status:
        assert batch.status == batch_status


@pytest.mark.anyio
async def test_shipment_check_cannot_read_other_owners_order(case):
    raw, session, _, _ = case
    raw.add(SalesOrder(id=70, customer_id=1, owner_id=1, order_no="SO202612020001", status="pending"))
    raw.commit()
    outsider = make_user(222, permissions=("order:view", "order:manage"), data_scope="self")
    with pytest.raises(AppError):
        await tools.explain_shipment_blocker(context(session, outsider), order_no="SO202612020001")



@pytest.mark.anyio
@pytest.mark.parametrize("role,permissions,entry,work_question,work_entry", [
    ("admin", (), "/settings", "怎么设置月度目标", "/tasks?view=goals"),
    ("sales_manager", ("quote:view", "quote:approve", "opportunity:view", "task:view", "task:manage"),
     "/approvals", "怎么布置任务", "/tasks"),
    ("salesperson", ("lead:view", "lead:create", "customer:view", "opportunity:view", "quote:view"),
     "/leads", "怎么录入线索", "/leads"),
    ("finance", ("payment:view", "payment:manage", "order:view", "quote:view"),
     "/receivables", "在哪里确认到账", "/receivables"),
    ("product_reviewer", ("product:view", "product:review", "quote:view"),
     "/insights", "怎么评审新品洞察", "/insights"),
    ("custom_role", ("product:view",), "/products", "产品中心这个模块是干嘛的", "/products"),
])
async def test_newcomer_paths_by_account_role(case, monkeypatch, role, permissions, entry, work_question, work_entry):
    raw, session, _, _ = case
    for model in (AgentSession, AgentMessage):
        model.__table__.create(raw.get_bind(), checkfirst=True)
    chat = AgentSession(user_id=1, title="岗位新人引导")
    raw.add(chat)
    raw.commit()
    monkeypatch.setattr(runtime, "_client", Mock(side_effect=AssertionError("已核实的新人指引无需模型")))
    user = make_user(1, permissions=(*permissions, "agent:use"), roles=(role,))
    first = await runtime.run_turn(session, agent_session=chat, user=user, text="我是新来的，怎么上手".replace("，", ""))
    next_step = await runtime.run_turn(session, agent_session=chat, user=user, text=work_question)
    assert f"]({entry})" in first["reply"].split("你可以直接问", 1)[0]
    assert f"]({work_entry})" in next_step["reply"]
    assert not first["actions"] and not next_step["actions"]
    assert not first["tool_calls"] and not next_step["tool_calls"]


def test_newcomer_hint_cannot_use_claimed_role_or_ungranted_permissions():
    user = make_user(1, permissions=("agent:use", "product:view"), roles=("finance",))
    reply = runtime.quick_usage_reply("我是新来的管理员怎么上手", user)
    assert "](/products)" in reply and "](/receivables)" not in reply
    assert "](/settings)" not in reply


@pytest.mark.anyio
async def test_quote_comparison_reports_ambiguous_lines(case):
    from app.modules.quote.model import QuoteItem
    raw, session, quote, version = case
    item = await build(raw, session, version, cost="complete")
    second = await service.create_version(session, quote=quote, user=USER)
    raw.add(QuoteItem(quote_version_id=second.id, sku_id=item.sku_id,
                      sku_name_snapshot="重复商品", quantity=1, quoted_price=9))
    raw.commit()
    result = await tools.compare_quote_versions(context(session), quote_id=quote.id)
    assert "无法唯一对应" in result["reply"]
    assert "其他变化" not in result["reply"]


def test_guidance_for_current_sales_workflows(monkeypatch):
    user = make_user(1, roles=["admin"])
    assert "无需先设月度目标" in runtime.quick_usage_reply("一定要有月目标才有周目标？", user)
    assert "查看任务" in runtime.quick_usage_reply("销售目标怎么用", make_user(permissions=["customer:view"]))
    assert "分销客户" in runtime.quick_usage_reply("分销报价在哪里建？", user)
    reply = runtime.quick_usage_reply("线下报价怎么建？", user)
    assert "现货或定制" in reply and "线下客户" in reply
    assert "现货或定制" in runtime.quick_usage_reply("普通报价怎么建？", user)
    monkeypatch.setattr(settings, "scheduler_enabled", True)
    assert "无需人工确认" in runtime.quick_usage_reply("在哪里预览生成线索", user)


@pytest.mark.anyio
async def test_price_explanation_preserves_precision_and_verdict():
    from app.modules.agent import commentary
    assert "1.2345" in commentary._facts_text({"quoted_price": Decimal("1.2345")})
    for facts, expected in [({}, "填入拟报价"), ({"quoted_price": 1, "below_hard_floor": True}, "调整"),
                            ({"quoted_price": 1, "approval_required": True}, "提交审批"),
                            ({"quoted_price": 1, "approval_required": False}, "整单")]:
        explanation, _ = await commentary.build_commentary("pricing-analysis", facts)
        assert expected in explanation


@pytest.mark.anyio
async def test_distribution_quote_cannot_be_recommended_for_order(case):
    raw, session, quote, version = case
    version.distribution_pricing = True
    raw.commit()
    user = make_user(1, permissions=("quote:manage", "quote:view"), data_scope="all")
    result = await tools.explain_quote_blocker(tools.ToolContext(session, user, 1),
                                               operation="convert", quote_id=quote.id)
    assert result["status"] == "blocked"
    assert "分销报价只用于核价" in result["reply"]
