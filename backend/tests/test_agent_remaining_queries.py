"""其余 AI 查询：实际内存数据库、原业务接口、权限及最终回答。"""
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import event

from app.core.config import settings
from app.core.errors import AppError
from app.modules.agent import router as agent_router, runtime, tools
from app.modules.agent.model import AgentExecution, AgentMessage, AgentSession
from app.modules.approval.model import ApprovalInstance
from app.modules.cases.model import SalesCase, CaseEvidence
from app.modules.contract.model import ContractTemplate
from app.modules.file.model import BusinessFile, FileRecord
from app.modules.sample.model import SampleRequest, SampleItem, SampleShipment
from app.modules.satisfaction.model import SatisfactionResponse
from app.modules.user.model import User
from app.modules.order.model import SalesOrder, SalesOrderItem
from tests.conftest import SyncSessionAsAsync, make_user


@pytest.fixture
def query_data(db_session):
    raw = db_session
    for model in (User, ApprovalInstance, SampleItem, SampleShipment, ContractTemplate, SalesOrderItem,
                  FileRecord, BusinessFile, SalesCase, CaseEvidence, SatisfactionResponse,
                  AgentSession, AgentMessage, AgentExecution):
        model.__table__.create(raw.get_bind(), checkfirst=True)
    raw.add_all([User(id=101, username="q101", name="甲业务员", password_hash="isolated"),
                 User(id=102, username="q102", name="乙业务员", password_hash="isolated")])
    from app.modules.customer.model import Customer
    raw.add_all([Customer(id=11, name="甲客户", owner_id=101), Customer(id=12, name="乙客户", owner_id=102)])
    today = date.today()
    raw.add_all([
        SalesOrder(id=21, order_no="ORDER-OWN", customer_id=11, owner_id=101, status="pending", delivery_date=today),
        SalesOrder(id=22, order_no="ORDER-OTHER", customer_id=12, owner_id=102, status="pending", delivery_date=today),
        SalesOrder(id=23, order_no="ORDER-DONE", customer_id=11, owner_id=101, status="completed", delivery_date=today),
        SalesOrder(id=24, order_no="ORDER-LATER", customer_id=11, owner_id=101, status="pending", delivery_date=today+timedelta(days=20)),
        SampleRequest(id=31, owner_id=101, customer_id=11, created_by=101, status="shipped", shipped_at=datetime.now(UTC)),
        SampleRequest(id=32, owner_id=102, customer_id=12, created_by=102, status="shipped"),
        SampleRequest(id=33, owner_id=101, created_by=102, status="pending", source_context={"dingtalk_oa":{"mode":"standalone"}}),
        SampleShipment(sample_request_id=31, carrier="顺丰", tracking_no="ISOLATED-31", shipping_fee=Decimal("10")),
        ContractTemplate(id=41, name="产品培训", doc_type="training", version=1, created_by=101,body="",created_at=datetime.now(UTC)),
        ContractTemplate(id=42, name="合同模板", doc_type="contract", version=1, created_by=101,body="",created_at=datetime.now(UTC)),
        SalesCase(id=51, title="交期沟通案例", author_id=102, customer_id=12, customer_label="某企业", status="published",
                  background="乙客户的电话13812345678，成本5元", key_actions="提前核对交付日期", result="按期交付",
                  created_at=datetime.now(UTC),updated_at=datetime.now(UTC)),
        SalesCase(id=52, title="未公开的草稿", author_id=102, customer_id=12, status="draft",
                  created_at=datetime.now(UTC),updated_at=datetime.now(UTC)),
    ])
    for index in range(7):
        raw.add(SatisfactionResponse(id=uuid4(), salesperson_id=101 if index<6 else 102,
            salesperson_name="甲业务员" if index<6 else "乙业务员", template_version=1,
            score_tenths=600 if index<6 else 900, created_at=datetime.now(UTC),
            answers={"customer_name":f"隔离评价{index}","improvement":"交期通知更及时"}))
    raw.commit()
    return raw, SyncSessionAsAsync(raw)


def actor(session, *, admin=False, permissions=None):
    return tools.ToolContext(session, make_user(101, roles={"admin"} if admin else {"salesperson"},
        data_scope="all" if admin else "self",
        permissions=permissions if permissions is not None else {"order:view","sample:view","quote:view"}), 1)


@pytest.mark.anyio
async def test_order_filters_scope_and_counts(query_data):
    raw, session = query_data
    result = await tools.list_order_progress(actor(session), delivery_before=date.today().isoformat(), mine=True)
    assert result["total"] == 1
    assert "ORDER-OWN" in result["reply"]
    assert "ORDER-OTHER" not in result["reply"] and "ORDER-DONE" not in result["reply"]
    assert "不据此判定" in result["reply"]
    all_scope = actor(session, admin=True)
    result = await tools.list_order_progress(all_scope, mine=True)
    assert result["total"] == 3
    result = await tools.list_order_progress(all_scope, keyword="ORDER-OTHER")
    assert result["total"] == 1 and "/orders/22" in result["reply"]
    with pytest.raises(AppError):
        await tools.list_order_progress(actor(session), delivery_before="明天")


@pytest.mark.anyio
async def test_sample_scope_private_draft_and_shipping_facts(query_data):
    raw, session = query_data
    result = await tools.get_sample_progress(actor(session), mine=True)
    assert result["total"] == 1 and "/samples/31" in result["reply"]
    result = await tools.get_sample_progress(actor(session), sample_id=31)
    assert "顺丰" in result["reply"] and "ISOLATED-31" in result["reply"]
    assert "不是快递实时轨迹" in result["reply"]
    for sample_id in (32,33):
        with pytest.raises(AppError):
            await tools.get_sample_progress(actor(session), sample_id=sample_id)


@pytest.mark.anyio
async def test_material_title_search_and_cases_redaction(query_data):
    raw, session = query_data
    result = await tools.find_library_materials(actor(session), keyword="产品")
    assert "产品培训" in result["reply"] and "合同模板" not in result["reply"]
    assert "不包含附件正文" in result["reply"]
    result = await tools.find_sales_cases(actor(session), keyword="交期")
    assert result["total"] == 1 and "交期沟通案例" in result["reply"]
    result = await tools.find_sales_cases(actor(session), case_id=51)
    assert "提前核对交付日期" in result["reply"]
    assert "乙客户" not in result["reply"] and "13812345678" not in result["reply"] and "5元" not in result["reply"]
    with pytest.raises(AppError):
        await tools.find_sales_cases(actor(session), case_id=52)


@pytest.mark.anyio
async def test_satisfaction_admin_only_monthly_scope_and_pagination(query_data):
    raw, session = query_data
    month = date.today().strftime("%Y-%m")
    with pytest.raises(AppError):
        await tools.get_satisfaction_summary(actor(session), month=month)
    first = await tools.get_satisfaction_summary(actor(session,admin=True), month=month, low_score_only=True)
    assert first["total"] == 6 and "本页 5 份" in first["reply"]
    assert "平均 60.0 分" in first["reply"] and "低于70分 6 份" in first["reply"]
    assert "平均 90.0 分" in first["reply"]
    assert "不能据此归纳全部" in first["reply"]
    second = await tools.get_satisfaction_summary(actor(session,admin=True), month=month, low_score_only=True,page=2)
    assert "本页 1 份" in second["reply"]
    selected = await tools.get_satisfaction_summary(actor(session,admin=True),month=month,salesperson_id=102)
    assert selected["total"] == 1 and "甲业务员" not in selected["reply"]


@pytest.mark.anyio
async def test_tools_directory_matches_permissions_and_no_business_writes(query_data):
    raw, session = query_data
    admin = actor(session, admin=True)
    visible = (await agent_router.list_tools(actor(session).user))["data"]
    assert "get_satisfaction_summary" not in {row["name"] for row in visible}
    denied = actor(session,permissions=set())
    jobs = [
        (tools.list_order_progress,{}), (tools.get_sample_progress,{}),
        (tools.find_library_materials,{}), (tools.find_sales_cases,{}),
        (tools.get_satisfaction_summary,{"month":date.today().strftime("%Y-%m")}),
    ]
    writes=[]
    def watch(conn,cursor,statement,params,context,many):
        if statement.lstrip().split()[0].upper() in {"INSERT","UPDATE","DELETE"}:writes.append(statement)
    event.listen(raw.get_bind(),"before_cursor_execute",watch)
    try:
        for function,args in jobs:
            with pytest.raises(AppError):await function(denied,**args)
            result=await function(admin,**args)
            assert result["reply"]
    finally:
        event.remove(raw.get_bind(),"before_cursor_execute",watch)
    assert writes==[]


@pytest.mark.anyio
@pytest.mark.parametrize("name,args,question,expected", [
    ("list_order_progress",'{"mine":true}',"我的订单进度","ORDER-OWN"),
    ("get_sample_progress",'{"sample_id":31}',"查打样单31现在什么状态","ISOLATED-31"),
    ("find_library_materials",'{"keyword":"产品"}',"找产品培训资料","产品培训"),
    ("find_sales_cases",'{"case_id":51}',"看看案例51的做法","提前核对交付日期"),
    ("get_satisfaction_summary",None,"本月客户评价汇总","客户评价整月数据"),
])
async def test_final_answer_reuses_real_query_without_polishing(query_data,monkeypatch,name,args,question,expected):
    raw,session=query_data
    user=actor(session,admin=True).user
    chat=AgentSession(user_id=user.id,title="隔离端到端")
    raw.add(chat);raw.flush()
    if name=="list_order_progress":
        raw.add(AgentMessage(session_id=chat.id,role="user",content="先看报价审批和版本对比"))
    raw.commit()
    if args is None:args='{"month":"'+date.today().strftime("%Y-%m")+'"}'
    async def stream():
        call=SimpleNamespace(index=0,id="query-1",function=SimpleNamespace(name=name,arguments=args))
        yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=None,tool_calls=[call]),finish_reason=None)])
    create=AsyncMock(return_value=stream())
    client=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)),close=AsyncMock())
    monkeypatch.setattr(runtime,"_client",lambda:client)
    monkeypatch.setattr(settings,"deepseek_api_key","isolated")
    result=await runtime.run_turn(session,agent_session=chat,user=user,text=question)
    assert expected in result["reply"] and "](/" in result["reply"]
    assert create.await_count==1 and result["actions"]==[]
    assert '**查询范围**' not in result['reply']
    if name=="list_order_progress":
        names={t["function"]["name"] for t in create.await_args.kwargs["tools"]}
        assert "list_order_progress" in names and "compare_quote_versions" not in names
