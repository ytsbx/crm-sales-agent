"""客户聚合与确定性摘要不得把已有十进制金额变成浮点误差。"""

from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from conftest import SyncSessionAsAsync, make_user
from app.modules.agent import insights
from app.modules.customer import router, service
from app.modules.customer.model import Customer
from app.modules.file.model import BusinessFile, FileRecord
from app.modules.opportunity.model import Opportunity, OpportunityItem
from app.modules.order.model import SalesOrder
from app.modules.order.jst_order_store import JstOrder
from app.modules.shipment.model import JstShipment, JstShipmentItem, JstBuyerLink, JstDrpLink
from app.modules.followup.model import FollowUp
from app.modules.product.model import Product, Sku
from app.modules.quote.model import Quote, QuoteVersion


@pytest.fixture
def customer_db(db_session):
    for model in (BusinessFile, FileRecord, JstOrder, JstShipment, JstShipmentItem, JstBuyerLink, JstDrpLink, FollowUp):
        model.__table__.create(db_session.bind, checkfirst=True)
    customer = Customer(id=1, name="隔离金额客户", owner_id=101)
    db_session.add(customer)
    db_session.flush()
    from tests.conftest import follow_customer

    follow_customer(db_session, 1, 101)
    return db_session, SyncSessionAsAsync(db_session)


@pytest.mark.anyio
async def test_overview_exact_amounts_keep_order_permission_and_scope(customer_db):
    raw, session = customer_db
    raw.add_all([
        SalesOrder(id=i, order_no=f"ISO-{i}", customer_id=1, owner_id=owner,
                   currency="CNY", total_amount=Decimal(amount))
        for i, owner, amount in [(1, 101, "1.01"), (2, 101, "2.02"), (3, 999, "100.00")]
    ])
    raw.flush()
    user = make_user(101, permissions=["customer:view", "order:view"])
    own = await service.customer_overview(session, user, 1)
    assert own["counts"]["orders"] == 2
    assert own["counts"]["order_amounts"][0]["amount_exact"] == "3.03"
    assert {r["total_amount_exact"] for r in own["orders"]} == {"1.01", "2.02"}
    all_scope = await service.customer_overview(
        session, make_user(101, permissions=["order:view"], data_scope="all"), 1,
    )
    assert all_scope["counts"]["order_amounts"][0]["amount_exact"] == "103.03"
    denied = await service.customer_overview(session, make_user(101), 1)
    assert denied["counts"]["order_amounts"] is None
    assert denied["orders"] == []


@pytest.mark.anyio
async def test_customer_summary_excludes_cancelled_order_amount(customer_db):
    raw, session = customer_db
    raw.add_all([
        SalesOrder(id=1, order_no="DELIVERED", customer_id=1, owner_id=101,
                   status="delivered", currency="CNY", total_amount=Decimal("100")),
        SalesOrder(id=2, order_no="CANCELLED", customer_id=1, owner_id=101,
                   status="cancelled", currency="CNY", total_amount=Decimal("900")),
    ])
    raw.flush()
    user = make_user(101, permissions=["customer:view", "order:view"])
    overview = await service.customer_overview(session, user, 1)
    assert {order["order_no"] for order in overview["orders"]} == {"DELIVERED", "CANCELLED"}
    summary = await insights.customer_summary(session, user, customer_id=1)
    assert Decimal(overview["counts"]["order_amounts"][0]["amount_exact"]) == Decimal("100")
    assert summary["counts"]["orders"] == 0
    assert "累计成交" not in str(summary)


@pytest.mark.anyio
async def test_recent_order_keeps_large_decimal(customer_db):
    raw, session = customer_db
    # SQLite SUM 自身使用二进制，聚合大额精度另由真实PG接口验证。
    # 保留ORM引用，避免把SQLite重新加载Numeric的误差误认成序列化问题。
    order = SalesOrder(id=1, order_no="ISO-LARGE", customer_id=1, owner_id=101,
                       currency="CNY", total_amount=Decimal("99999999999999.99"))
    raw.add(order)
    raw.flush()
    data = await service.customer_overview(session, make_user(101, permissions=["order:view"]), 1)
    assert data["orders"][0]["total_amount_exact"] == "99999999999999.99"


@pytest.mark.anyio
async def test_customer_links_keep_exact_opportunity_and_quote_amounts(customer_db):
    raw, session = customer_db
    for model in (Product, Sku, OpportunityItem):
        model.__table__.create(raw.bind, checkfirst=True)
    amount = Decimal("99999999999999.99")
    # 保留 identity map 中的 Decimal，隔离测试只核对序列化，避开 SQLite Numeric 转换。
    opportunity = Opportunity(id=1, customer_id=1, title="商机", stage_id=1, owner_id=101,
                              expected_amount=amount)
    version = QuoteVersion(id=1, quote_id=1, total_amount=amount, created_at=datetime.now(UTC))
    raw.add_all([
        opportunity, version,
        Quote(id=1, quote_no="ISO-Q1", customer_id=1, owner_id=101, status="sent", current_version_id=1),
        Quote(id=2, quote_no="ISO-Q2", customer_id=1, owner_id=101, status="sent"),
    ])
    raw.flush()
    user = make_user(101, permissions=["customer:view", "opportunity:view", "quote:view"])
    opportunities = await router.customer_opportunities(1, page=1, page_size=20, user=user, session=session)
    assert opportunities["data"]["items"][0]["expected_amount_exact"] == str(amount)
    overview = await service.customer_overview(session, user, 1)
    assert overview["opportunities"] == []  # 历史精度由只读档案接口保持，当前概览不再展示商机
    quotes = await router.customer_quotes(1, page=1, page_size=20, user=user, session=session)
    by_no = {row["quote_no"]: row for row in quotes["data"]["items"]}
    assert by_no["ISO-Q1"]["current_version_amount_exact"] == str(amount)
    assert by_no["ISO-Q2"]["current_version_amount_exact"] is None


@pytest.mark.anyio
@pytest.mark.parametrize("level,label", [
    ("A", "核心"), ("B", "重要"), ("C", "一般"), ("D", "一般"),
    (None, "未分级"), ("UNRATED", "未分级"),
])
async def test_summary_labels_without_legacy_amounts(customer_db, monkeypatch, level, label):
    raw, session = customer_db
    raw.get(Customer, 1).level = level
    raw.flush()
    monkeypatch.setattr(service, "customer_overview", AsyncMock())
    result = await insights.customer_summary(session, make_user(101), customer_id=1)
    service.customer_overview.assert_not_awaited()
    assert result["customer"]["level"] == label
    assert result["counts"]["orders"] is None
    assert "order_amounts" not in result["counts"]
    assert "累计成交" not in str(result)


@pytest.mark.anyio
async def test_customer_analysis_matches_panorama_and_scopes_details(customer_db):
    raw, session = customer_db
    raw.get(Customer, 1).level = "B"
    now = datetime.now(UTC)
    for oid, root, status, owner in [(1, 10, "Sent", 101), (2, 10, "Sent", 101),
                                     (3, 20, "Sent", 999), (4, 30, "Cancelled", 101),
                                     (5, 40, "Sent", 101), (6, None, None, 101)]:
        if status:
            raw.add(JstOrder(order_id=oid, ordered_at=now, synced_at=now,
                             payload={"status": status, "original_order_id": root}))
        raw.add(JstShipment(id=oid, io_id=oid, o_id=oid, customer_id=1, shop_id="1",
                            status="Delete" if oid == 5 else "Confirmed", sales_owner_id=owner))
        raw.add(JstShipmentItem(id=oid, shipment_id=oid, ioi_id=oid, name=f"商品{oid}"))
    raw.add(FollowUp(customer_id=1, followup_type="系统", content="自动创建"))
    raw.flush()
    user = make_user(permissions=["customer:view", "order:view", "followup:view", "quote:view"])
    result = await insights.customer_summary(session, user, customer_id=1)
    assert result["customer"]["level"] == "重要"
    assert result["counts"]["orders"] == 3
    assert result["counts"]["followups"] == 0
    assert result["recent_orders"][0]["products"] == ["商品2"]
    assert "商品3" not in str(result)
    follow = await insights.followup_suggestion(session, user, customer_id=1)
    assert follow["insights"] == result["insights"]
    assert "补货" in follow["suggestions"][0]["action"]
    assert "首次联系" not in str(follow)
    hidden = await insights.customer_summary(session, make_user(permissions=["customer:view"]), customer_id=1)
    assert hidden["counts"]["orders"] is None and hidden["recent_orders"] == []
    assert "订单" not in str(hidden["insights"])
    assert "跟进记录" not in str(hidden["insights"])


@pytest.mark.anyio
async def test_distribution_quote_and_manual_followup(customer_db):
    raw, session = customer_db
    raw.add(JstDrpLink(drp_co_id="12", customer_id=1))
    raw.add(Quote(id=1, customer_id=1, owner_id=101, status="sent", quote_no="Q1", current_version_id=1))
    raw.add(QuoteVersion(id=1, quote_id=1, created_at=datetime.now(UTC), distribution_pricing=True))
    raw.add(FollowUp(customer_id=1, followup_type="电话", content="问价", next_action="核实包装"))
    raw.flush()
    user = make_user(permissions=["customer:view", "followup:view", "quote:view"])
    result = await insights.followup_suggestion(session, user, customer_id=1)
    assert "分销客户" in result["insights"][0]
    assert "核实包装" in str(result["suggestions"])
    assert "分销含运单价" in str(result["suggestions"])


@pytest.mark.anyio
@pytest.mark.parametrize("reply,expected", [("2", "核对报价"), ("B级客户，没有订单", "回访"), ("12", "回访")])
async def test_customer_commentary_only_selects_verified_actions(monkeypatch, reply, expected):
    from types import SimpleNamespace
    import openai
    from app.modules.agent import commentary, router

    response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=reply))])
    create = AsyncMock(return_value=response)
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kw: SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create)), close=AsyncMock()))
    monkeypatch.setattr(commentary.settings, "agent_commentary_enabled", True)
    monkeypatch.setattr(commentary.settings, "deepseek_api_key", "fake")
    result = await router._with_commentary("customer-summary", {
        "insights": ["重要客户", "聚水潭已关联 3 笔有效订单"],
        "next_steps": [{"action": name, "priority": "normal"} for name in ("回访", "核对报价")],
        "customer": {"name": "不要外传的名称"},
    })
    assert result["commentary"] == expected
    assert result["customer_actions"][0]["action"] == expected
    assert "不要外传的名称" not in str(create.call_args)


@pytest.mark.anyio
async def test_missing_snapshot_and_expired_quotes_do_not_create_false_actions(customer_db):
    from datetime import timedelta
    from app.core.timebase import today_business
    raw, session = customer_db
    raw.add(JstShipment(id=1, io_id=1, o_id=100, customer_id=1, shop_id="1", sales_owner_id=101))
    raw.add_all([
        Quote(id=1, customer_id=1, owner_id=101, status="sent", quote_no="expired",
              valid_until=today_business() - timedelta(days=1)),
        Quote(id=2, customer_id=1, owner_id=101, status="sent", quote_no="archive", archived=True),
        Quote(id=3, customer_id=1, owner_id=999, status="sent", quote_no="hidden"),
    ])
    raw.flush()
    user = make_user(permissions=["customer:view", "order:view", "quote:view"])
    summary = await insights.customer_summary(session, user, customer_id=1)
    assert summary["counts"]["orders"] == 1 and not summary["recent_orders"]
    assert summary["counts"]["quotes"] == 2 and "hidden" not in str(summary)
    assert "询问客户对报价的反馈" not in str(summary["next_steps"])


@pytest.mark.anyio
async def test_jst_product_choices_filter_unusable_duplicates_and_unrelated_orders(customer_db):
    from app.modules.agent import tools
    raw, session = customer_db
    for cls in (Product, Sku):
        cls.__table__.create(raw.bind, checkfirst=True)
    raw.add(Product(id=1, name="浴桶", status="active"))
    for n in range(1, 7):
        raw.add(Sku(id=n, sku_code=str(n), name="浴桶", product_id=1, status="active",
                    manual_fields={"crm_code": None} if n == 2 else {}, jst_enabled=0 if n == 3 else 1))
        raw.add(JstShipment(id=n, io_id=n, o_id=n if n != 6 else 1,
                            customer_id=2 if n == 5 else 1, shop_id="1",
                            sales_owner_id=999 if n == 4 else 101))
        raw.add(JstShipmentItem(id=n, shipment_id=n, ioi_id=n, sku_id=str(1 if n == 6 else n), qty=1))
    raw.flush()
    user = make_user(permissions=["customer:view", "product:view", "order:view"])
    result = await insights.product_recommendation(session, user, customer_id=1)
    assert [(r["sku_code"], r["source"], r["order_times"]) for r in result["recommendations"]] == [
        ("1", "customer_history", 1), ("5", "visible_history", 1)]
    denied = await insights.product_recommendation(session, make_user(permissions=["customer:view"]), customer_id=1)
    assert denied["recommendations"] == []
    for search in (tools.list_sku_options, tools.search_skus):
        options = await search(tools.ToolContext(session, user, 1), keyword="浴桶")
        assert options["count"] == 4
        assert {r["sku_code"] for r in options["skus"]} == {"1", "4", "5", "6"}


@pytest.mark.anyio
async def test_chat_suggested_prompts_use_bound_customer_and_no_model(customer_db, monkeypatch):
    from app.modules.agent import runtime
    from app.modules.agent.model import AgentSession, AgentMessage, AgentExecution
    raw, session = customer_db
    for model in (AgentSession, AgentMessage, AgentExecution):
        model.__table__.create(raw.bind, checkfirst=True)
    raw.get(Customer, 1).level = "B"
    raw.add(JstShipment(id=1, io_id=1, o_id=100, customer_id=1, shop_id="1", sales_owner_id=101))
    chat = AgentSession(user_id=101, title="分析", context_type="customer", context_id=1)
    raw.add(chat)
    raw.commit()
    monkeypatch.setattr(runtime, "_client", lambda: pytest.fail("No model needed"))
    for text in ("总结这个客户的业务情况", "这个客户下一步怎么跟进？"):
        result = await runtime.run_turn(session, agent_session=chat, user=make_user(
            permissions=["customer:view", "order:view", "agent:use"]), text=text)
        assert "重要" in result["reply"] and "1 笔有效订单" in result["reply"]
        assert "补货" in result["reply"] and "B级" not in result["reply"]
        assert result["actions"] == []


@pytest.mark.anyio
@pytest.mark.parametrize("status", ["converted", "invalid"])
async def test_terminal_lead_no_contact_suggestion(customer_db, monkeypatch, status):
    from types import SimpleNamespace
    from app.modules.lead import service as lead_service
    from app.modules.agent import commentary
    _, session = customer_db
    monkeypatch.setattr(lead_service, "get_visible_lead", AsyncMock(return_value=SimpleNamespace(
        id=1, name="线索", last_followup_at=None, status=status)))
    result = await insights.followup_suggestion(session, make_user(), lead_id=1)
    assert "电话" not in str(result) and "回访" not in str(result)
    assert await commentary.build_commentary("followup-suggestion", result) == (None, None)
