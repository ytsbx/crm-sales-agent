"""Run only with a private, migrated Unix socket database. No live OA client or scheduler."""
import asyncio
import json
import os
import secrets
from pathlib import Path

import httpx
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.engine import make_url

url = make_url(os.environ["DATABASE_URL"])
socket = Path(url.query["host"]).resolve()
if (url.host or url.username != "crm_local" or url.database != "crm_oa_isolated"
        or socket.parent != Path("/tmp").resolve() or not socket.name.startswith("crm-oa-pg.")
        or socket.stat().st_mode & 0o077 or Path(".env").exists()):
    raise SystemExit("Requires private disposable CRM QA cluster, no .env")

from app.core.config import settings
from app.core.database import SessionLocal, engine, get_db
from app.main import app
from app.modules.oa import tasks
from app.modules.task.model import Task, OaTaskEvent
from pydantic import SecretStr

async def check_delivery(events):
    settings.oa_base_url = "https://oa.invalid"
    settings.oa_task_token = SecretStr(secrets.token_urlsafe())
    calls = []

    def receive(request):
        calls.append(request.method)
        body = row.body
        if request.method == "POST":
            assert json.loads(request.content) == body
            assert request.headers["Idempotency-Key"] == body["id"]
            if len(calls) == 1:
                raise httpx.ReadTimeout("simulated missing acknowledgement")
            if row is events[-1]:
                return httpx.Response(409)
        else:
            assert request.url.params["id"] == body["id"]
        return httpx.Response(200, json=dict(
            source=body["source"], id=body["id"], tenant_id=body["data"]["tenant_id"],
            receipt_id="mock-" + body["id"], processing_status="applied",
        ))

    async with AsyncClient(transport=httpx.MockTransport(receive)) as client:
        for row in events:
            try:
                await tasks.transmit(client, row)
            except httpx.ReadTimeout:
                assert row is events[0]
                row.state = "unknown"  # same recovery path as the scheduler
                await tasks.transmit(client, row)
            if row is events[-1]:
                assert row.state == "needs_attention" and row.state not in tasks.WAIT
                assert row.receipt == {"http_status": 409}
            else:
                assert row.state == "applied"
    assert calls == ["POST", "GET"] + ["POST"] * 7
    print("mock: timeout recovered by lookup, 7 applied, 1 conflict paused")


async def main():
    assert make_url(settings.database_url) == url
    token = secrets.token_urlsafe()
    settings.oa_task_source = "urn:tongxu:demo:crm"
    settings.oa_task_scope = "sales"
    settings.oa_task_lookup_token = SecretStr(token)
    settings.oa_task_assignees = {8: "qa-a", 9: "qa-b"}
    async with SessionLocal() as db:
        assert await db.scalar(text("select current_setting('listen_addresses')")) == ""
        assert await db.scalar(text("select count(*) from tasks")) == 0
        print("migration", await db.scalar(text("select version_num from alembic_version")))
        async def session():
            yield db
        app.dependency_overrides[get_db] = session
        async with AsyncClient(transport=ASGITransport(app=app), base_url="https://crm.invalid") as client:
            endpoint = "/integration/v1/tasks/"
            headers = {"Authorization": "Bearer " + token}
            assert (await client.get(endpoint+"7")).status_code == 401
            assert (await client.get(endpoint+"7", headers=headers)).status_code == 404
            for task_id, changes in [(71, [(8, "pending"), (8, "doing"), (8, "done")]),
                                      (72, [(8, "pending"), (9, "pending"), (9, "done")]),
                                      (73, [(8, "pending"), (8, "cancelled")])]:
                task = Task(id=task_id, customer_id=10, title="QA", task_type="followup")
                db.add(task)
                for rev, (owner, state) in enumerate(changes, 1):
                    task.owner_id, task.status = owner, state
                    await db.flush()
                    res = await client.get(endpoint+str(task_id), headers=headers)
                    assert res.status_code == 200, res.status_code
                    data = res.json()
                    assert data["revision"] == rev and data["source_status"] == state
                    assert data["assignee_ref"] == settings.oa_task_assignees[owner]
                    print(task_id, rev, data["status"], data["assignee_ref"])
            settings.oa_task_assignees = {8: "changed"}
            assert (await client.get(endpoint+"73", headers=headers)).status_code == 409
            events = (await db.scalars(select(OaTaskEvent).order_by(OaTaskEvent.id))).all()
            assert len(events) == len({r.body["id"] for r in events}) == 8
            await check_delivery(events)
            samples = [r.body for r in events]
            await db.rollback()
            assert await db.scalar(text("select count(*) from oa_task_events")) == 0
            print("401/404/409 and rollback passed")
            (socket / "events.json").write_text(json.dumps(samples, ensure_ascii=False, indent=2)+"\n")
    await engine.dispose()

if __name__ == "__main__":
    asyncio.run(main())
