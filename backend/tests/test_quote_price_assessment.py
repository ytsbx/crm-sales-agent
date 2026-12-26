"""草稿验价只读，逐项与整单越权判据应与同一申请人的正式提交一致。"""
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event

from app.core.errors import AppError, ErrorCode
from app.modules.approval import rules_engine
from app.modules.approval.model import ApprovalInstance
from app.modules.pricing.model import PricePermission, PriceRule
from app.modules.quote import service
from app.modules.quote.model import QuoteCharge
from app.modules.settings.model import SystemSetting
from app.modules.user.model import Role
from test_batch7_cost_lifecycle import USER, case  # noqa: F401
from test_customer_special_exemption import seed


async def draft(case, *, price="15", discount="0", **agreement):
    raw, session, _, version = case
    seed(raw, **agreement)  # 成本 9，保护价 12，约定价 10。
    item = await service.build_item_snapshot(
        session, version=version, sku_id=1, quantity=D(1), customer_id=1,
        quoted_price=D(price), logistics_cost=D(0), opportunity_item_id=None,
        spec_snapshot=None, remark=None, role_codes=USER.roles,
    )
    raw.add(item)
    if D(discount):
        raw.add(QuoteCharge(quote_version_id=version.id, charge_type="other",
                            amount=D(discount), is_discount=True))
    raw.flush()
    await service.recalc_version(session, version)
    raw.flush()
    return item


async def assess(case, item, roles, *, can_see_floor=False):
    raw, session, quote, version = case
    raw.flush()
    previous = (item.approval_required, item.approval_reason)
    writes = []

    def watch(conn, cursor, statement, parameters, context, executemany):
        if context.isinsert or context.isupdate or context.isdelete:
            writes.append(statement.split()[0])

    # 既排查在查询中被自动刷入数据库的修改，也排查留在 ORM 中的待写状态。
    engine = raw.get_bind()
    event.listen(engine, "before_cursor_execute", watch)
    try:
        return await service.assess_quote_prices(
            session, quote=quote, version=version, items=[item], user_roles=roles,
            can_see_floor=can_see_floor,
        )
    finally:
        event.remove(engine, "before_cursor_execute", watch)
        assert not writes and not raw.new and not raw.dirty and not raw.deleted
        assert (item.approval_required, item.approval_reason) == previous
        assert quote.status == "draft" and version.approval_status == "not_submitted"
        assert not version.approval_required and version.submitted_at is None
        assert raw.query(ApprovalInstance).count() == 0


async def submit(case, roles, *, can_see_floor=False):
    _, session, quote, version = case
    return await service.submit_for_approval(
        session, quote=quote, version=version, applicant_id=USER.id, user_roles=roles,
        can_see_floor=can_see_floor,
    )


@pytest.mark.anyio
@pytest.mark.parametrize("discount,required", [("0", False), ("-1", True)])
async def test_customer_agreement_waived_only_without_extra_discount(case, discount, required):
    item = await draft(case, price="10", discount=discount)
    result = await assess(case, item, USER.roles)
    assert bool(result.offending) is required
    assert set(result.item_reasons) == ({item.id} if required else set())
    _, submitted = await submit(case, USER.roles)
    assert submitted is required and item.approval_required is required


@pytest.mark.anyio
async def test_order_discount_can_require_approval_without_any_line_violation(case):
    item = await draft(case, price="15", discount="-4")
    result = await assess(case, item, USER.roles)
    assert not result.item_reasons
    assert result.offending and all(row["sku_code"] == "整单（优惠后）" for row in result.offending)
    instance, required = await submit(case, USER.roles)
    assert required and instance.status == "pending" and not item.approval_required


@pytest.mark.anyio
@pytest.mark.parametrize("roles,required", [
    (["wide"], False), (["strict_margin"], True), (["wide", "strict_discount"], True),
])
async def test_applicant_roles_not_saved_line_flags_determine_result(case, roles, required):
    raw, _, _, _ = case
    item = await draft(case, price="13", status="historical")
    item.standard_price_snapshot = D(15)
    for role_id, (code, margin, limit) in enumerate([
        ("wide", "0.20", "0.30"), ("strict_margin", "0.40", "0.30"),
        ("strict_discount", "0.20", "0.10"),
    ], 1):
        raw.add(Role(id=role_id, code=code, name=code))
        raw.add(PricePermission(role_id=role_id, minimum_margin=D(margin), discount_limit=D(limit)))
    item.approval_required = not required
    item.approval_reason = "旧核价标记" if not required else None
    result = await assess(case, item, roles)
    assert bool(result.offending) is required
    assert set(result.item_reasons) == ({item.id} if required else set())
    _, submitted = await submit(case, roles)
    assert submitted is required and item.approval_required is required
    assert item.approval_reason == result.item_reasons.get(item.id)
    if "strict_margin" in roles:
        assert result.floors[item.id] == D("15")


@pytest.mark.anyio
@pytest.mark.parametrize("price,required", [("12", False), ("9", False), ("8.9999", True)])
async def test_no_placeholder_margin_or_discount_when_no_control_price(case, price, required):
    raw, session, _, version = case
    item = await draft(case, price=price, status="historical")
    raw.query(PriceRule).one().status = "inactive"
    raw.flush()
    await service.refresh_cost_snapshots(session, version=version, user=USER)
    result = await assess(case, item, USER.roles)
    assert result.min_margin == 0 and result.floors[item.id] == D("9")
    assert bool(result.offending) is required
    instance, submitted = await submit(case, USER.roles)
    assert submitted is required
    if required:
        assert instance.status == "pending" and instance.current_node == "manager"


@pytest.mark.anyio
async def test_draft_rechecks_raised_floor_without_rewriting_submitted_price(case):
    raw, _, _, _ = case
    item = await draft(case, price="13", status="historical")
    raw.query(PriceRule).one().minimum_price = D("14")
    result = await assess(case, item, USER.roles)
    assert result.floors[item.id] == D("14") and item.id in result.item_reasons
    assert item.minimum_price_snapshot == D("12") and item.quoted_price == D("13")
    instance, required = await submit(case, USER.roles)
    assert required and instance.status == "pending"
    hidden = service.serialize_item(item, can_see_cost=False)
    assert hidden["approval_reason"] == "报价超出价格权限，需要审批"
    assert hidden["minimum_price_snapshot_exact"] is None
    assert "14.00" in service.serialize_item(item)["approval_reason"]


@pytest.mark.anyio
async def test_draft_explicit_refresh_removes_old_floor_without_repricing(case):
    _, session, _, version = case
    item = await draft(case, price="13", status="historical")
    item.minimum_price_snapshot = D("16")
    assert (await assess(case, item, USER.roles)).offending
    await service.refresh_cost_snapshots(session, version=version, user=USER)
    result = await assess(case, item, USER.roles)
    assert not result.offending and result.floors[item.id] == D("12")
    assert item.quantity == 1 and item.quoted_price == D("13")


@pytest.mark.anyio
@pytest.mark.parametrize("qty,discount", [(1, "-4"), (1000, "-3000.01")])
async def test_discount_below_control_total_not_offset_by_tax_freight_or_fees(case, qty, discount):
    raw, session, _, version = case
    item = await draft(case, price="15", discount=discount, status="historical")
    item.quantity = D(qty)
    version.invoice_type, version.invoice_tax_rate = "special", D("13")
    freight = raw.query(QuoteCharge).filter_by(charge_type="logistics").one()
    freight.amount, freight.freight_payer = D("20"), "customer"
    raw.add(QuoteCharge(quote_version_id=version.id, charge_type="other", amount=D("10")))
    raw.flush()
    await service.recalc_version(session, version)
    assert version.total_amount > D("12") * qty
    result = await assess(case, item, USER.roles)
    assert not result.item_reasons and result.offending
    assert result.offending[0]["quoted_price_cny"] == D("15") * qty + D(discount)
    instance, required = await submit(case, USER.roles)
    assert required and instance.status == "pending"


@pytest.mark.anyio
async def test_auto_pass_can_approve_a_price_violation(case, monkeypatch):
    item = await draft(case, price="9.99")
    decision = SimpleNamespace(kind="auto_pass", action={}, rule_name="金额免审", trace=lambda: {})
    monkeypatch.setattr(rules_engine, "route", AsyncMock(return_value=decision))
    result = await assess(case, item, USER.roles)
    assert result.offending and item.id in result.item_reasons
    instance, required = await submit(case, USER.roles)
    assert required and instance.summary["auto_passed"]
    assert instance.status == case[3].approval_status == "approved"


@pytest.mark.anyio
@pytest.mark.parametrize("price,discount", [("8", "0"), ("15", "-7")])
@pytest.mark.parametrize("visible", [False, True])
async def test_hard_floor_visibility_matches_submission(case, price, discount, visible):
    raw, _, _, _ = case
    raw.add(SystemSetting(key="hard_floor", value={"mode": "cost"}))
    item = await draft(case, price=price, discount=discount, agreed_price=D(8))
    with pytest.raises(AppError) as preview:
        await assess(case, item, USER.roles, can_see_floor=visible)
    with pytest.raises(AppError) as submitted:
        await submit(case, USER.roles, can_see_floor=visible)
    for error in (preview.value, submitted.value):
        assert error.code == ErrorCode.PRICE_BELOW_HARD_FLOOR
        assert "绝对底价" in error.message
        assert ("9.00" in error.message) is visible
    assert raw.query(ApprovalInstance).count() == 0


@pytest.mark.anyio
@pytest.mark.parametrize("price,discount,exceeded,line_hit", [
    ("10", "0", False, False), ("9", "0", True, True), ("15", "-4", True, False),
])
async def test_detail_shows_current_price_decision_without_submitting(case, price, discount, exceeded, line_hit):
    from conftest import make_user
    from app.modules.order.jst_order_store import JstOrder
    from app.modules.quote.router import get_version

    raw, session, quote, version = case
    JstOrder.__table__.create(raw.get_bind(), checkfirst=True)
    item = await draft(case, price=price, discount=discount)
    item.approval_required = not line_hit
    raw.flush()
    user = make_user(1, permissions=("quote:manage", "quote:view"), data_scope="all")
    detail = (await get_version(version.id, user, session))["data"]
    assert detail["price_review"] == {"requires_approval": exceeded}
    assert detail["items"][0]["approval_required"] is line_hit
    assert "review_floor" not in detail["items"][0]
    if line_hit:
        visible = (await get_version(version.id, USER, session))["data"]
        assert D(visible["items"][0]["review_floor"]) == D("12")
    assert item.approval_required is not line_hit
    assert version.approval_status == "not_submitted" and quote.status == "draft"
    assert raw.query(ApprovalInstance).count() == 0
    viewer = make_user(1, permissions=("quote:view",), data_scope="all")
    assert "price_review" not in (await get_version(version.id, viewer, session))["data"]
