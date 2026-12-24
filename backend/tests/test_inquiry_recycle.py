import pytest
from fastapi import Request
from app.core.audit import AuditLog
from app.core.errors import AppError
from app.modules.inquiry import router as r
from app.modules.inquiry.model import CustomInquiry
from app.modules.dingtalk.model import OaInstance
from app.modules.sample.model import SampleItem
from app.modules.quote.model import QuoteItem
from tests.conftest import SyncSessionAsAsync, make_user

pytestmark = pytest.mark.anyio
request = Request({"type": "http", "headers": []})


@pytest.fixture
def setup(db_session):
    for model in (OaInstance, SampleItem, QuoteItem, AuditLog):
        model.__table__.create(db_session.get_bind(), checkfirst=True)
    row = CustomInquiry(title="测试", created_by=1, extra={"factory_price": "35.00"})
    db_session.add(row)
    db_session.flush()
    db_session.add(OaInstance(created_at=r.svc.now(), inquiry_id=row.id, provider="self_oa", instance_id="test",
                              status="approved", idempotency_key="test"))
    db_session.commit()
    return SyncSessionAsAsync(db_session), row.id


async def test_recycle_restore(setup, db_session):
    s, key = setup
    owner = make_user(1, data_scope="all")
    other = make_user(2, data_scope="all")
    admin = make_user(3, roles=("admin",), data_scope="all")
    summary = await r.status_summary(owner, s)
    assert [x["status"] for x in summary["data"] if x["count"]] == ["ready"]
    with pytest.raises(AppError):
        await r.delete_inquiry(key, request, other, s)
    await r.delete_inquiry(key, request, owner, s)
    assert (await r.recycled_inquiries(None, 1, 20, other, s))["data"]["total"] == 0
    assert (await r.recycled_inquiries("测试", 1, 20, admin, s))["data"]["total"] == 1
    with pytest.raises(AppError):
        await r.restore_inquiry(key, request, other, s)
    db_session.add(CustomInquiry(root_id=key, version=2, title="新版", created_by=1))
    db_session.commit()
    await r.restore_inquiry(key, request, admin, s)
    assert db_session.get(CustomInquiry, key).superseded_at
    assert db_session.query(OaInstance).one().status == "approved"
    await r.delete_inquiry(key, request, admin, s)
    await r.restore_inquiry(key, request, owner, s)


async def test_block_pending(setup, db_session):
    s, key = setup
    db_session.query(OaInstance).one().status = "pending"
    db_session.commit()
    with pytest.raises(AppError, match="审批"):
        await r.delete_inquiry(key, request, make_user(1, data_scope="all"), s)


@pytest.mark.parametrize("model", [SampleItem, QuoteItem])
async def test_block_linked(setup, db_session, model):
    s, key = setup
    item = SampleItem(sample_request_id=1) if model is SampleItem else QuoteItem(quote_version_id=1)
    item.inquiry_id = key
    db_session.add(item)
    db_session.commit()
    with pytest.raises(AppError, match="已关联"):
        await r.delete_inquiry(key, request, make_user(1, data_scope="all"), s)


@pytest.mark.parametrize("status,extra,stage", [
    ("approved", {"factory_prices": [{"price": "12.50"}]}, "ready"),
    ("approved", {"factory_price": "0.00"}, "pricing"),
    ("pending", {}, "pending"), ("rejected", {}, "rejected"),
    ("withdrawn", {}, "draft"),
])
async def test_stage_matches_filter(setup, db_session, status, extra, stage):
    s, key = setup
    db_session.query(OaInstance).one().status = status
    db_session.get(CustomInquiry, key).extra = extra
    db_session.commit()
    user = make_user(1, data_scope="all")
    rows = await r.list_inquiries(page=1, page_size=20, user=user, session=s, stage=stage)
    assert rows["data"]["total"] == 1
    assert rows["data"]["items"][0]["progress"] == stage


async def test_archived_approved_restore(setup, db_session):
    s, key = setup
    owner = make_user(1)
    db_session.get(CustomInquiry, key).status = "archived"
    db_session.commit()
    await r.delete_inquiry(key, request, owner, s)
    await r.restore_inquiry(key, request, owner, s)
    assert db_session.get(CustomInquiry, key).status == "archived"
    assert db_session.query(AuditLog).count() == 2


async def test_linked_quote_progress(setup, db_session):
    from app.modules.quote.model import Quote, QuoteVersion
    s, key = setup
    db_session.add_all([Quote(id=1, quote_no="Q1", customer_id=1, created_by=1, status="sent"),
                        QuoteVersion(id=1, quote_id=1, created_at=r.svc.now()), QuoteItem(quote_version_id=1, inquiry_id=key)])
    db_session.commit()
    rows = await r.list_inquiries(page=1, page_size=20, user=make_user(1), session=s, stage="quoted")
    assert rows["data"]["total"] == 1


async def test_draft_then_sent(setup, db_session):
    from app.modules.quote.model import Quote, QuoteVersion
    s, key = setup
    user = make_user(1)
    version = QuoteVersion(id=1, quote_id=1, created_at=r.svc.now())
    db_session.add_all([Quote(id=1, quote_no="D1", customer_id=1, created_by=1, status="draft"),
                        version, QuoteItem(quote_version_id=1, inquiry_id=key)])
    db_session.commit()
    for expected in ("unsent", "quoted"):
        rows = await r.list_inquiries(page=1, page_size=20, user=user, session=s, stage=expected)
        assert rows["data"]["items"][0]["can_recycle"] is False
        summary = await r.status_summary(user, s)
        assert [x["status"] for x in summary["data"] if x["count"]] == [expected]
        version.sent_at = r.svc.now()
        db_session.commit()


async def test_sample_visibility_and_archive(setup, db_session):
    from app.modules.sample.model import SampleRequest
    from app.modules.sample.sources import load_source
    s, key = setup
    sample = SampleRequest(id=1, owner_id=1, created_by=1, status="approved", requested_at=r.svc.now())
    db_session.add_all([sample, SampleItem(sample_request_id=1, inquiry_id=key)])
    db_session.commit()
    for user, labels in [(make_user(1), []), (make_user(2, permissions=("sample:view",)), []),
                         (make_user(1, permissions=("sample:view", "quote:view")), ["待制作"])]:
        rows = await r.list_inquiries(page=1, page_size=20, user=user, session=s)
        row = rows["data"]["items"][0]
        assert not row["can_recycle"]
        assert row["sample_progress"] == labels
    db_session.get(CustomInquiry, key).status = "archived"
    db_session.commit()
    with pytest.raises(AppError, match="已归档"):
        await load_source(s, user, inquiry_id=key)


async def test_archive_tabs_before_pagination(setup, db_session):
    s, key = setup
    db_session.add(CustomInquiry(title="测试已归档", created_by=1, status="archived"))
    db_session.commit()
    async def page(**filters):
        return (await r.list_inquiries(user=make_user(1), session=s, page=1, page_size=1,
                                       keyword="测试", **filters))["data"]
    assert (await page())["total"] == 2
    assert (await page(archived=False))["items"][0]["id"] == key
    assert (await page(archived=False))["total"] == 1
    assert (await page(archived=True))["items"][0]["progress"] == "archived"
    assert (await page(archived=True, stage="ready"))["total"] == 0
