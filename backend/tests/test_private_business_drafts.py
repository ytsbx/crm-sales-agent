"""Private drafts are scoped by the creating account even for global users."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from app.core.audit import AuditLog
from app.core.draft_visibility import draft_scope, ensure_draft_access
from app.core.errors import AppError
from app.modules.audit_router import _draft_audit_scope
from app.modules.bizdoc.model import BizDoc
from app.modules.cases.model import SalesCase
from app.modules.contract.model import ContractDocument
from app.modules.customer.model import CustomerFollower
from app.modules.dingtalk.model import OaInstance
from app.modules.inquiry.model import CustomInquiry
from app.modules.order.model import OrderDraft
from app.modules.product.model import Sku  # noqa: F401  quote_items 的外键要它先注册
from app.modules.quote.model import Quote, QuoteCharge, QuoteItem, QuoteVersion
from app.modules.sample.model import SampleItem, SampleRequest
from tests.conftest import SyncSessionAsAsync


@pytest.mark.anyio
async def test_drafts_creator_and_other_account_with_real_list_and_direct_predicates(db_session):
    bind = db_session.get_bind()
    for model in (AuditLog, BizDoc, ContractDocument, SalesCase, CustomInquiry, OaInstance,
                  OrderDraft, QuoteItem, QuoteCharge, SampleItem, SampleRequest):
        model.__table__.create(bind, checkfirst=True)
    now = datetime.now(UTC)
    quote = Quote(id=1, quote_no="Q-DRAFT", customer_id=1, owner_id=202, created_by=101, status="draft")
    order = OrderDraft(id=1, customer_id=1, source_context={}, owner_id=202, created_by=101,
                       request_key="private-draft-test", request_hash="test", status="draft")
    inquiry = CustomInquiry(id=1, title="需求", created_by=101, extra={"oa_draft": {"fields": {}}})
    sample = SampleRequest(id=1, owner_id=202, created_by=101, status="pending",
                           source_context={"dingtalk_oa": {"mode": "standalone", "fields": {}}})
    contract = ContractDocument(id=1, doc_no="C-DRAFT", title="合同", customer_id=1,
                                content_snapshot="隔离内容", created_by=101, status="draft", created_at=now)
    case = SalesCase(id=1, author_id=101, title="案例草稿", status="draft", created_at=now)
    db_session.add_all([quote, order, inquiry, sample, contract, case,
                        AuditLog(operator_id=101, business_type="sample", business_id=1, action="create")])
    db_session.add_all([
        AuditLog(operator_id=101, business_type=kind, business_id=inquiry.id, action="update")
        for kind in ("inquiry", "custom_inquiry")
    ])
    db_session.flush()
    session = SyncSessionAsAsync(db_session)
    # 报价比别的草稿宽一档（2026-12-07）：负责人也是自己人。
    # 202=负责人、101=创建人，两人都该看得到。
    for actor in (202, 101):
        assert await session.scalar(select(Quote.id).where(draft_scope(Quote, actor))) == quote.id
    assert (await session.scalar(select(Quote.id).where(draft_scope(Quote, 999)))) is None
    with pytest.raises(AppError) as blocked:
        await ensure_draft_access(session, Quote, quote.id, 999)
    assert blocked.value.http_status == 404

    for row in (order, inquiry, sample, contract, case):
        model = type(row)
        for actor in (202, 999):
            assert (await session.scalar(select(model.id).where(draft_scope(model, actor)))) is None
            with pytest.raises(AppError) as blocked:
                await ensure_draft_access(session, model, row.id, actor)
            assert blocked.value.http_status == 404
        assert await session.scalar(select(model.id).where(draft_scope(model, 101))) == row.id
        assert await ensure_draft_access(session, model, row.id, 101)

    assert await session.scalar(select(AuditLog.id).where(_draft_audit_scope(202))) is None
    assert set(await session.scalars(select(AuditLog.business_type).where(_draft_audit_scope(101)))) == {
        "sample", "inquiry", "custom_inquiry",
    }
    quote.status = "pending_approval"
    case.status = "pending_review"
    order.status = "converted"
    sample.source_context = {"dingtalk_oa": {"mode": "standalone", "submitted": True}}
    for kind in ("inquiry", "contract"):
        db_session.add(OaInstance(oa_type=kind, inquiry_id=1, inquiry_version=1, status="pending",
                                  idempotency_key=f"privacy-{kind}", submit_round=1,
                                  instance_id=f"real-oa-{kind}", created_at=now))
    db_session.flush()
    for row in (quote, order, inquiry, sample, contract, case):
        model = type(row)
        assert await session.scalar(select(model.id).where(draft_scope(model, 202))) == row.id
        assert not await ensure_draft_access(session, model, row.id, 202)


@pytest.mark.anyio
async def test_quote_draft_stays_visible_to_owner_after_manager_created_latest_version(db_session):
    """2026-12-07 真实事故：主管给业务员的单建了 V2，业务员——这单负责人——反而看不到。

    可见范围是「身份」而不是「谁最后动的手」，所以负责人、该客户的跟进人、
    当前版本创建人，这三类人都该看得到；被转走后自然看不到。
    """
    bind = db_session.get_bind()
    for model in (Quote, QuoteVersion, CustomerFollower):
        model.__table__.create(bind, checkfirst=True)
    now = datetime.now(UTC)
    quote = Quote(id=1, quote_no="Q-SUPERVISOR-EDIT", customer_id=1, owner_id=202,
                  created_by=202, status="draft", current_version_id=2)
    db_session.add_all([
        quote,
        QuoteVersion(id=1, quote_id=1, version_no=1, subtotal_amount=0, charge_amount=0,
                     discount_amount=0, total_amount=0, currency="CNY",
                     approval_status="approved", approval_required=True, created_by=202,
                     created_at=now, sent_at=now),
        # 主管 999 建的最新版，还没提交
        QuoteVersion(id=2, quote_id=1, version_no=2, subtotal_amount=0, charge_amount=0,
                     discount_amount=0, total_amount=0, currency="CNY",
                     approval_status="not_submitted", approval_required=True, created_by=999,
                     created_at=now),
        CustomerFollower(id=1, customer_id=1, user_id=303, source="manual", created_at=now),
    ])
    db_session.flush()
    session = SyncSessionAsAsync(db_session)

    for actor in (202, 303, 999):
        assert await session.scalar(select(Quote.id).where(draft_scope(Quote, actor))) == quote.id
        assert await ensure_draft_access(session, Quote, quote.id, actor)

    assert (await session.scalar(select(Quote.id).where(draft_scope(Quote, 404)))) is None
    with pytest.raises(AppError) as blocked:
        await ensure_draft_access(session, Quote, quote.id, 404)
    assert blocked.value.http_status == 404

    # 转走之后就该看不到了：负责人换人、跟进关系删掉
    quote.owner_id = 405
    db_session.get(CustomerFollower, 1).deleted_at = now
    db_session.flush()
    session = SyncSessionAsAsync(db_session)
    assert (await session.scalar(select(Quote.id).where(draft_scope(Quote, 202)))) is None
    assert (await session.scalar(select(Quote.id).where(draft_scope(Quote, 303)))) is None


@pytest.mark.anyio
async def test_quote_version_draft_visible_to_the_quote_owner(db_session):
    """2026-12-07 主人选 A：版本的地位跟着报价单走。

    主管在这张单上建了未提交的 V2，负责人得能看见——否则他面对的是
    「单是草稿，可选版本却只有已审批的那个」这种自相矛盾的界面。
    """
    bind = db_session.get_bind()
    for model in (Quote, QuoteVersion, CustomerFollower):
        model.__table__.create(bind, checkfirst=True)
    now = datetime.now(UTC)
    db_session.add_all([
        Quote(id=1, quote_no="Q-VERSION-SCOPE", customer_id=1, owner_id=202,
              created_by=202, status="draft", current_version_id=2),
        QuoteVersion(id=1, quote_id=1, version_no=1, subtotal_amount=0, charge_amount=0,
                     discount_amount=0, total_amount=0, currency="CNY",
                     approval_status="approved", approval_required=True, created_by=202,
                     created_at=now, sent_at=now),
        QuoteVersion(id=2, quote_id=1, version_no=2, subtotal_amount=0, charge_amount=0,
                     discount_amount=0, total_amount=0, currency="CNY",
                     approval_status="not_submitted", approval_required=True, created_by=999,
                     created_at=now),
        CustomerFollower(id=1, customer_id=1, user_id=303, source="manual", created_at=now),
    ])
    db_session.flush()
    session = SyncSessionAsAsync(db_session)

    for actor in (202, 303, 999):
        ids = set(await session.scalars(
            select(QuoteVersion.id).where(draft_scope(QuoteVersion, actor))
        ))
        assert ids == {1, 2}, f"{actor} 应该两版都能看到"
        assert await ensure_draft_access(session, QuoteVersion, 2, actor)

    assert (await session.scalar(
        select(QuoteVersion.id).where(draft_scope(QuoteVersion, 404), QuoteVersion.id == 2)
    )) is None
    with pytest.raises(AppError) as blocked:
        await ensure_draft_access(session, QuoteVersion, 2, 404)
    assert blocked.value.http_status == 404
