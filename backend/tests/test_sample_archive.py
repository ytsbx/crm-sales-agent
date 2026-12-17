from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from starlette.requests import Request

from app.core.audit import AuditLog
from app.core.errors import AppError
from app.modules.approval.model import ApprovalInstance
from app.modules.sample import router
from app.modules.sample.model import SampleItem, SampleRequest, SampleShipment
from app.modules.sample.schema import SampleArchive
from conftest import SyncSessionAsAsync, make_user


@pytest.mark.anyio
async def test_archive_shipped_sample_preserves_history_and_allows_restore(db_session):
    for model in (SampleRequest, SampleItem, SampleShipment, ApprovalInstance, AuditLog):
        model.__table__.create(db_session.get_bind(), checkfirst=True)
    user = make_user(101, permissions=("sample:view", "sample:manage"))
    other = make_user(102, permissions=("sample:view", "sample:manage"))
    now = datetime.now(UTC)
    approval = {"submitted": True, "instance_id": "sample-approval-17"}
    sample = SampleRequest(id=19, owner_id=101, created_by=101, status="shipped", shipped_at=now,
                           source_context={"dingtalk_oa": approval})
    db_session.add_all([
        sample,
        SampleShipment(id=18, sample_request_id=19, carrier="测试快递", tracking_no="TEST-19", shipped_at=now),
    ])
    db_session.commit()
    session = SyncSessionAsAsync(db_session)
    request = Request({"type": "http", "headers": []})

    async def rows(archived=None, include_deleted=False):
        response = await router.list_samples(
            include_history=False, include_deleted=include_deleted, archived=archived,
            ship_approval_status=None, page=1, page_size=20, user=user, session=session,
        )
        return response["data"]["items"]

    async def set_archive(archived, actor=user):
        return await router.set_sample_archive(19, SampleArchive(archived=archived), request, actor, session)

    original = (await router.get_sample(19, user, session))["data"]
    assert [item["id"] for item in await rows(False)] == [19]
    with pytest.raises(AppError) as hidden:
        await set_archive(True, other)
    assert hidden.value.http_status == 403

    await set_archive(True)
    archived_at = sample.archived_at
    await set_archive(True)
    assert sample.archived_at == archived_at
    assert not await rows(False)
    assert not await rows(include_deleted=True)
    archived = (await rows(True))[0]
    assert archived["status"] == "shipped"
    assert archived["shipped_at"] == original["shipped_at"]
    assert archived["shipments"] == original["shipments"]
    assert sample.source_context["dingtalk_oa"] == approval
    assert (await router.get_sample(19, user, session))["data"]["archived_at"]

    with pytest.raises(AppError, match="不能删除"):
        await router.delete_sample(19, request, user, session)
    await set_archive(False)
    assert not await rows(True)
    assert [item["id"] for item in await rows(False)] == [19]
    entries = db_session.scalars(select(AuditLog).order_by(AuditLog.id)).all()
    assert [entry.action for entry in entries] == ["archive_sample", "unarchive_sample"]
