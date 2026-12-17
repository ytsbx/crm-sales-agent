from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.modules.customer.model import Customer
from app.modules.oa import identity_platform, tasks
from app.modules.task.model import OaTaskEvent, Task
from app.modules.user.model import Permission, Role, User, role_permissions, user_roles
from scripts import backfill_oa_followups as backfill
from tests.conftest import SyncSessionAsAsync, make_engine

pytestmark = pytest.mark.anyio
SOURCE = "urn:tongxu:test:crm"
SCOPE = "sales"
CONFIRMED = {1: "crm-user-1", 2: "verified-2", 3: "crm-user-3", 5: "crm-user-5"}


class BackfillSession(SyncSessionAsAsync):
    async def connection(self):
        async def run_sync(fn):
            return fn(self._session.connection())

        return SimpleNamespace(run_sync=run_sync)


@pytest.fixture
def synthetic(monkeypatch):
    monkeypatch.setattr(settings, "oa_task_source", "")
    monkeypatch.setattr(settings, "oa_task_scope", SCOPE)
    monkeypatch.setattr(settings, "oa_task_assignees", {2: "verified-2"})
    monkeypatch.setattr(settings, "oa_base_url", "https://oa.invalid")
    monkeypatch.setattr(settings, "oa_task_token", SecretStr("synthetic-push"))
    monkeypatch.setattr(settings, "oa_task_lookup_token", SecretStr("synthetic-lookup"))
    engine = make_engine()
    for model in (Role, Permission, Task, OaTaskEvent):
        model.__table__.create(engine)
    user_roles.create(engine)
    role_permissions.create(engine)
    with Session(engine) as db:
        db.add_all(User(id=id_, name=f"Employee {id_}", username=f"user{id_}", password_hash="synthetic",
                        status="disabled" if id_ == 3 else "active") for id_ in range(1, 6))
        db.add_all([Role(id=1, code="tester", name="Tester"), Role(id=2, code="view-only", name="View only")])
        db.add_all([Permission(id=1, code="task:view", name="View"),
                    Permission(id=2, code="task:manage", name="Manage")])
        db.flush()
        db.execute(user_roles.insert(), [{"user_id": id_, "role_id": 2 if id_ == 5 else 1}
                                         for id_ in range(1, 6)])
        db.execute(role_permissions.insert(), [{"role_id": 1, "permission_id": 1},
                                                {"role_id": 1, "permission_id": 2},
                                                {"role_id": 2, "permission_id": 1}])
        db.add_all([
            Customer(id=1, name="Active"),
            Customer(id=2, name="Deleted", deleted_at=datetime.now(UTC)),
            Customer(id=3, name="Disabled", status="disabled"),
        ])
        for id_, fields in enumerate([
            {}, {"status": "doing", "owner_id": 2}, {"status": "done"}, {"status": "cancelled"},
            {"customer_id": 2}, {"customer_id": 3}, {"customer_id": 99}, {"customer_id": None},
            {"owner_id": 3}, {"owner_id": 4}, {"owner_id": None}, {"owner_id": 5},
            {"task_type": "payment"}, {},
        ], start=1):
            db.add(Task(**{"id": id_, "title": "Private CRM title", "customer_id": 1, "owner_id": 1,
                           "task_type": "followup", "status": "pending", **fields}))
        db.flush()
        db.add(OaTaskEvent(task_id=14, revision=7, body={"legacy": True}, state="failed_final"))
        db.commit()
    monkeypatch.setattr(settings, "oa_task_source", SOURCE)
    yield engine
    engine.dispose()


async def test_preview_first_only_and_existing_lookup(synthetic):
    with Session(synthetic) as db:
        session = BackfillSession(db)
        statement = select(Task.__table__).order_by(Task.id)
        before = db.execute(statement).mappings().all()
        candidates = await backfill.preview(session, CONFIRMED, 0, 100)
        assert [(item["task_id"], item["source_status"]) for item in candidates] == [(1, "pending"), (2, "doing")]
        assert [item["task_id"] for item in await backfill.preview(session, CONFIRMED, 1, 1)] == [2]
        assert db.scalars(select(OaTaskEvent.task_id)).all() == [14]
        for task_id, owner_id, expected_ref in ((1, 1, "crm-user-1"), (2, 2, "verified-2")):
            assert await backfill.enqueue_snapshot(session, task_id, owner_id, expected_ref)
            assert not await backfill.enqueue_snapshot(session, task_id, owner_id, expected_ref)
            result = await tasks.lookup(task_id, SimpleNamespace(headers={"authorization": "Bearer synthetic-lookup"}),
                                        session)
            assert result["revision"] == result["object_ref"]["version"] == 1
            assert result["assignee_ref"] == expected_ref and result["title"] == "客户跟进"
        db.commit()
        assert db.execute(statement).mappings().all() == before
        assert await backfill.preview(session, CONFIRMED, 0, 100) == []
        assert not await backfill.enqueue_snapshot(session, 14, 1, "crm-user-1")
        assert not await backfill.enqueue_snapshot(session, 10, 1, "crm-user-1")
        assert not await backfill.enqueue_snapshot(session, 12, 5, "crm-user-5")


async def test_state_is_checked_again_after_preview(synthetic):
    with Session(synthetic) as db:
        assert len(await backfill.preview(BackfillSession(db), CONFIRMED, 0, 100)) == 2
    # Simulate changes committed between the preview and apply snapshots.
    with Session(synthetic) as db:
        db.execute(Task.__table__.update().where(Task.id == 1).values(status="cancelled"))
        db.execute(User.__table__.update().where(User.id == 2).values(status="disabled"))
        db.commit()
    with Session(synthetic) as db:
        session = BackfillSession(db)
        assert not await backfill.enqueue_snapshot(session, 1, 1, "crm-user-1")
        assert not await backfill.enqueue_snapshot(session, 2, 2, "verified-2")
        assert db.scalars(select(OaTaskEvent.task_id)).all() == [14]


async def test_cli_requires_confirmed_mapping_and_dry_run_default(synthetic):
    args = ["--source", SOURCE, "--scope", SCOPE]
    with pytest.raises(SystemExit):
        backfill.options(args)
    with pytest.raises(SystemExit):
        backfill.options([*args, "--assignee", "2=crm-user-2"])
    with pytest.raises(SystemExit):
        backfill.options([*args, "--assignee", "1=unassigned"])
    with pytest.raises(SystemExit):
        backfill.options([*args, "--scope", "other", "--assignee", "1=crm-user-1"])
    config, mappings = backfill.options([*args, "--assignee", "1=crm-user-1", "--assignee", "2=verified-2"])
    assert not config.apply and mappings == {1: "crm-user-1", 2: "verified-2"}


async def test_refresh_existing_task_uses_only_current_platform_account(synthetic, monkeypatch):
    monkeypatch.setattr(settings, "identity_platform_bindings_enabled", False)
    monkeypatch.setattr(settings, "oa_task_assignees", {2: "crm-user-999"})
    with Session(synthetic) as db:
        original = db.execute(select(Task.__table__).where(Task.id == 2)).mappings().one()
        tasks.capture(None, db.connection(), db.get(Task, 2))
        db.commit()
        old = db.scalar(select(OaTaskEvent).where(OaTaskEvent.task_id == 2))
        assert old.body["data"]["assignee_ref"] == "crm-user-999"
        monkeypatch.setattr(settings, "identity_platform_bindings_enabled", True)
        monkeypatch.setattr(identity_platform, "resolve", _binding_for_2)
        session = BackfillSession(db)
        args = ["--source", SOURCE, "--scope", SCOPE, "--refresh-managed"]
        with pytest.raises(SystemExit):
            backfill.options([*args, "--assignee", "2=crm-user-999"])
        _, confirmed = backfill.options([*args, "--assignee", "1=crm-user-1", "--assignee", "2=crm-user-2"])
        pending = await backfill.preview(session, confirmed, 0, 100, refresh_managed=True)
        assert [(row["task_id"], row["assignee_ref"]) for row in pending] == [(2, "crm-user-2")]

        request = SimpleNamespace(headers={"authorization": "Bearer synthetic-lookup"})
        with pytest.raises(HTTPException) as conflict:
            await tasks.lookup(2, request, session)
        assert conflict.value.status_code == 409
        # An old alias that looks canonical may never be sent in managed mode.
        await tasks.transmit(None, old)
        assert old.state == "needs_attention"

        assert await backfill.enqueue_snapshot(session, 2, 2, "crm-user-2", refresh_managed=True)
        assert not await backfill.enqueue_snapshot(session, 2, 2, "crm-user-2", refresh_managed=True)
        assert not await backfill.enqueue_snapshot(session, 1, 1, "crm-user-1")
        snapshot = await tasks.lookup(2, request, session)
        assert snapshot["optional_hint"] == tasks.PLATFORM_ASSIGNEE_HINT
        assert snapshot["assignee_ref"] == "crm-user-2"
        assert snapshot["revision"] == snapshot["object_ref"]["version"] == 2
        db.commit()
        assert db.execute(select(Task.__table__).where(Task.id == 2)).mappings().one() == original


async def _binding_for_2(*, account_id):
    return identity_platform.Binding("a0a87c2c-b5bb-449f-965e-aec3e560523c", 2, 1) if account_id == 2 else None
