"""企微同步 84061 回归：空成员不算失败，陈旧联系人不再每轮重试。"""
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy.orm import Session

from app.core.config import settings
from app.modules.wecom import service
from app.modules.wecom.client import ExternalContactBatch, WeComClient, WeComError
from app.modules.wecom.model import (
    WeComExternalContact,
    WeComFollowRelationship,
    WeComSyncJob,
)
from conftest import SyncSessionAsAsync, make_engine


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(settings, "wecom_corp_id", "test-corp")
    monkeypatch.setattr(settings, "wecom_external_contact_secret", "test-secret")
    monkeypatch.setattr(settings, "wecom_sync_max_pages", 3)


@pytest.mark.anyio
async def test_member_without_contacts_84061_is_empty_not_failure(configured):
    """成员没客户时企微返回 84061；应记为空成员，不记失败。"""

    def handle(request):
        path = request.url.path
        if path.endswith("/gettoken"):
            return httpx.Response(
                200, json={"access_token": "test-token", "expires_in": 7200}
            )
        if path.endswith("/get_follow_user_list"):
            return httpx.Response(200, json={"follow_user": ["empty", "has-contact"]})
        if path.endswith("/externalcontact/list"):
            userid = request.url.params["userid"]
            if userid == "empty":
                return httpx.Response(
                    200, json={"errcode": 84061, "errmsg": "not external contact"}
                )
            return httpx.Response(200, json={"external_userid": ["customer-1"]})
        if path.endswith("/externalcontact/get"):
            return httpx.Response(
                200,
                json={
                    "external_contact": {
                        "external_userid": "customer-1",
                        "name": "客户一",
                    }
                },
            )
        raise AssertionError(path)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="https://mock.invalid"
    ) as http:
        rows = await WeComClient(http=http).list_all_external_contacts()

    assert [row["external_userid"] for row in rows] == ["customer-1"]
    assert rows.errors == []
    assert rows.empty_members == ["empty"]


@pytest.mark.anyio
async def test_external_sync_records_empty_members_without_failing(monkeypatch):
    class API:
        async def list_all_external_contacts(self):
            return ExternalContactBatch(
                [{"external_userid": "customer-1", "name": "客户一"}],
                [],
                empty_members=["empty-a", "empty-b"],
            )

    monkeypatch.setattr(service.wecom_client, "get_client", lambda: API())
    engine = make_engine()
    for model in (WeComSyncJob, WeComExternalContact):
        model.__table__.create(engine)
    with Session(engine) as raw:
        job = await service.sync_external_contacts(
            SyncSessionAsAsync(raw), user=SimpleNamespace(id=1)
        )
        assert (job.status, job.success_count, job.fail_count) == ("success", 1, 0)
        assert job.detail["empty_members"] == ["empty-a", "empty-b"]
        assert job.detail["failed_members"] == 0
    engine.dispose()


@pytest.mark.anyio
async def test_follow_sync_skips_stale_contacts_before_wecom_call(monkeypatch):
    """上一轮外部联系人同步没再返回的旧联系人，直接标删除、不再调接口。"""
    calls = []

    class API:
        async def get_follow_users(self, external_userid):
            calls.append(external_userid)
            return []

    monkeypatch.setattr(service.wecom_client, "get_client", lambda: API())
    engine = make_engine()
    for model in (WeComSyncJob, WeComExternalContact, WeComFollowRelationship):
        model.__table__.create(engine)
    with Session(engine) as raw:
        raw.add(
            WeComSyncJob(
                id=10,
                job_type="external_contact",
                status="success",
                started_at=datetime(2026, 11, 30, 10, 0),
                finished_at=datetime(2026, 11, 30, 10, 30),
            )
        )
        raw.add_all(
            [
                WeComExternalContact(
                    id=1,
                    external_userid="stale",
                    last_sync_at=datetime(2026, 10, 15, 3, 0),
                ),
                WeComExternalContact(
                    id=2,
                    external_userid="current",
                    last_sync_at=datetime(2026, 11, 30, 10, 5),
                ),
                WeComFollowRelationship(
                    external_contact_id=1, wecom_userid="staff", status="active"
                ),
                WeComFollowRelationship(
                    external_contact_id=2, wecom_userid="staff", status="active"
                ),
            ]
        )
        raw.flush()
        job = await service.sync_follow_relations(
            SyncSessionAsAsync(raw), user=SimpleNamespace(id=1)
        )
        assert calls == ["current"]
        assert {
            row.external_contact_id: row.status
            for row in raw.query(WeComFollowRelationship)
        } == {1: "deleted", 2: "deleted"}
        assert (job.status, job.success_count, job.fail_count) == ("success", 0, 0)
        assert job.detail["skipped_stale_contacts"] == 1
        assert job.detail["checked"] == 1
        assert job.detail["marked_deleted"] == 2
    engine.dispose()


@pytest.mark.anyio
async def test_partial_external_sync_is_not_used_as_stale_watermark(monkeypatch):
    """partial 任务有成员没拉到，不能拿它判断旧联系人已不存在。"""
    calls = []

    class API:
        async def get_follow_users(self, external_userid):
            calls.append(external_userid)
            return []

    monkeypatch.setattr(service.wecom_client, "get_client", lambda: API())
    engine = make_engine()
    for model in (WeComSyncJob, WeComExternalContact, WeComFollowRelationship):
        model.__table__.create(engine)
    with Session(engine) as raw:
        raw.add(
            WeComSyncJob(
                id=10,
                job_type="external_contact",
                status="partial",
                started_at=datetime(2026, 11, 30, 10, 0),
                finished_at=datetime(2026, 11, 30, 10, 30),
            )
        )
        raw.add_all(
            [
                WeComExternalContact(
                    id=1,
                    external_userid="old",
                    last_sync_at=datetime(2026, 10, 15, 3, 0),
                ),
                WeComExternalContact(
                    id=2,
                    external_userid="current",
                    last_sync_at=datetime(2026, 11, 30, 10, 5),
                ),
                WeComFollowRelationship(
                    external_contact_id=1, wecom_userid="staff", status="active"
                ),
                WeComFollowRelationship(
                    external_contact_id=2, wecom_userid="staff", status="active"
                ),
            ]
        )
        raw.flush()
        job = await service.sync_follow_relations(
            SyncSessionAsAsync(raw), user=SimpleNamespace(id=1)
        )
        assert sorted(calls) == ["current", "old"]
        assert job.detail["skipped_stale_contacts"] == 0
        assert job.detail["checked"] == 2
    engine.dispose()


@pytest.mark.anyio
async def test_follow_sync_84061_marks_relations_deleted_without_failing(monkeypatch):
    """当前联系人返回 84061：关系标删除，不算失败。"""

    class API:
        async def get_follow_users(self, external_userid):
            raise WeComError(84061, "not external contact", "externalcontact/get")

    monkeypatch.setattr(service.wecom_client, "get_client", lambda: API())
    engine = make_engine()
    for model in (WeComSyncJob, WeComExternalContact, WeComFollowRelationship):
        model.__table__.create(engine)
    with Session(engine) as raw:
        raw.add(
            WeComSyncJob(
                id=10,
                job_type="external_contact",
                status="success",
                started_at=datetime(2026, 11, 30, 10, 0),
                finished_at=datetime(2026, 11, 30, 10, 30),
            )
        )
        raw.add(
            WeComExternalContact(
                id=1,
                external_userid="gone",
                last_sync_at=datetime(2026, 11, 30, 10, 5),
            )
        )
        relation = WeComFollowRelationship(
            external_contact_id=1, wecom_userid="staff", status="active"
        )
        raw.add(relation)
        raw.flush()
        job = await service.sync_follow_relations(
            SyncSessionAsAsync(raw), user=SimpleNamespace(id=1)
        )
        assert relation.status == "deleted"
        assert (job.status, job.success_count, job.fail_count) == ("success", 0, 0)
        assert job.detail["missing_contacts"] == 1
        assert job.detail["missing_relations"] == 1
    engine.dispose()
