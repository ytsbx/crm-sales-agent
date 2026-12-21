"""One event per persisted follow-up change. OA checks terminal facts against the outbox."""

import hmac
import json
from datetime import UTC, datetime
from uuid import uuid4

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import event, select, func, inspect
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings as cfg
from app.core.database import SessionLocal, get_db
from app.modules.task.model import OaTaskEvent as Event, Task

router = APIRouter()
STATUSES = {"pending": "open", "doing": "in_progress", "done": "done", "cancelled": "cancelled"}
WAIT = ("queued", "received", "retry_wait", "unknown")
PLATFORM_ASSIGNEE_HINT = "crm.identity-platform.v1"


def assignee_ref(owner_id):
    reference = f"crm-user-{owner_id}" if owner_id else "unassigned"
    if cfg.identity_platform_bindings_enabled:
        return reference
    return cfg.oa_task_assignees.get(owner_id, reference)


def followup_title(task):
    # 仅从结构化关联识别来源，客户姓名和任务正文不出 CRM。
    if task.source_business_type == "sample" and task.source_business_id:
        return "打样跟进"
    if task.quote_id:
        return "报价跟进"
    return "客户跟进"


def matches_snapshot(task, data):
    current = snapshot(task, data["revision"], data["object_ref"]["version"])
    # 旧事件统一名为客户跟进，不能因展示文案变化补发或使历史链接失效。
    if data.get("title") == "客户跟进":
        current["title"] = data["title"]
    return current == data


def snapshot(task, revision, object_version):
    due = task.due_at
    if due and not due.tzinfo:
        due = due.replace(tzinfo=UTC)
    data = dict(
        tenant_id=cfg.oa_task_source.split(":")[2],
        task_id=str(task.id),
        revision=revision,
        object_ref=dict(kind="crm_task", id=str(task.id), version=object_version),
        assignee_ref=assignee_ref(task.owner_id),
        scope_ref=cfg.oa_task_scope,
        status=STATUSES[task.status],
        source_status=task.status,
        title=followup_title(task),
        action_code="followup",
        route_key="crm.followup",
        due_at=due.isoformat(timespec="milliseconds") if due else None,
        result_ref=f"task-{task.id}-r{revision}" if task.status in ("done", "cancelled") else None,
    )
    if cfg.identity_platform_bindings_enabled:
        data["optional_hint"] = PLATFORM_ASSIGNEE_HINT
    return data


def make_event(data):
    key = str(uuid4())
    return dict(
        specversion="1.0",
        type="cn.tongxu.task.snapshot.v1",
        source=cfg.oa_task_source,
        id=key,
        correlationid=key,
        subject="tasks/" + data["task_id"],
        datacontenttype="application/json",
        time=datetime.now(UTC).isoformat(timespec="milliseconds"),
        data=data,
    )


def latest(task_id):
    return select(Event.body).where(Event.task_id == task_id).order_by(Event.revision.desc()).limit(1)


@event.listens_for(Task, "after_insert")
@event.listens_for(Task, "after_update")
def capture(mapper, connection, task):
    if not cfg.oa_task_source or task.task_type != "followup" or not task.customer_id:
        return
    if mapper is not None and not inspect(task).pending:
        # Bulk handover and concurrent ORM changes must use the persisted row.
        values = connection.execute(select(Task.__table__).where(Task.id == task.id)).mappings().one()
        task = Task(**values)
    previous = connection.scalar(latest(task.id))
    old = previous["data"] if previous else None
    rev = old["revision"] if old else 0
    ver = old["object_ref"]["version"] if old else 0
    if old and matches_snapshot(task, old):
        return
    data = snapshot(task, rev + 1, ver + 1)
    connection.execute(
        Event.__table__.insert().values(
            task_id=task.id, revision=rev + 1, body=make_event(data), state="queued"
        )
    )


async def bulk_change(session, statement):
    if not cfg.oa_task_source:
        return (await session.execute(statement)).rowcount or 0
    changed = (
        (await session.execute(statement.returning(Task).execution_options(populate_existing=True)))
        .scalars()
        .all()
    )
    connection = await session.connection()
    for task in changed:
        await connection.run_sync(lambda conn: capture(None, conn, task))
    return len(changed)


@router.get("/integration/v1/tasks/{task_id}")
async def lookup(task_id: int, request: Request, session: AsyncSession = Depends(get_db)):
    token = cfg.oa_task_lookup_token.get_secret_value()
    if (
        not token
        or not cfg.oa_task_source
        or not hmac.compare_digest(
            request.headers.get("authorization", "").encode(), ("Bearer " + token).encode()
        )
    ):
        raise HTTPException(401)
    body = await session.scalar(latest(task_id))
    task = await session.get(Task, task_id)
    if (
        not body
        or not task
        or task.task_type != "followup"
        or not task.customer_id
        or body["source"] != cfg.oa_task_source
    ):
        raise HTTPException(404)
    data = body["data"]
    if not data["assignee_ref"] or not matches_snapshot(task, data):
        raise HTTPException(409)
    return data


async def transmit(client, row):
    body = row.body
    headers = {
        "Authorization": "Bearer " + cfg.oa_task_token.get_secret_value(),
        "X-Request-ID": str(uuid4()),
    }
    base = cfg.oa_base_url.rstrip("/") + "/api/v1/connectors/"
    if body["source"] != cfg.oa_task_source or body["data"]["scope_ref"] != cfg.oa_task_scope:
        row.state = "needs_attention"
        return
    managed_snapshot = body["data"].get("optional_hint") == PLATFORM_ASSIGNEE_HINT
    if managed_snapshot != cfg.identity_platform_bindings_enabled:
        row.state = "needs_attention"
        row.receipt = {"reason": "assignee_identity_mode_changed"}
        return
    response = None
    if row.state != "queued":
        response = await client.get(
            base + "receipts", headers=headers, params={"source": body["source"], "id": body["id"]}
        )
    if response is None or response.status_code == 404:
        headers.update({"Idempotency-Key": body["id"], "Content-Type": "application/cloudevents+json"})
        response = await client.post(
            base + "events",
            headers=headers,
            content=json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(),
        )
    if response.status_code in (400, 409, 422):
        row.state = "needs_attention"
        row.receipt = {"http_status": response.status_code}
        return
    response.raise_for_status()
    result = response.json()
    if (
        not isinstance(result, dict)
        or result.get("source") != body["source"]
        or result.get("id") != body["id"]
        or result.get("tenant_id") != body["data"]["tenant_id"]
        or not result.get("receipt_id")
        or result.get("processing_status")
        not in (
            "received",
            "retry_wait",
            "applied",
            "ignored_stale",
            "same_snapshot",
            "needs_attention",
            "conflict",
            "failed_final",
        )
    ):
        raise ValueError("Unexpected receipt")
    row.receipt = result
    row.state = result["processing_status"]


def delivery_configured():
    return bool(
        cfg.oa_task_source
        and cfg.oa_task_scope
        and cfg.oa_task_token.get_secret_value()
        and cfg.oa_task_lookup_token.get_secret_value()
        and cfg.oa_base_url.startswith("https://")
    )


async def deliver():
    if not delivery_configured():
        return
    async with SessionLocal() as session, httpx.AsyncClient(timeout=4) as client:
        frontier = select(func.min(Event.id)).where(Event.state.in_(WAIT)).group_by(Event.task_id)
        ids = list(
            await session.scalars(
                select(Event.id).where(Event.id.in_(frontier)).order_by(Event.updated_at).limit(20)
            )
        )
        for key in ids:
            row = await session.scalar(
                select(Event)
                .where(Event.id == key, Event.state.in_(WAIT))
                .with_for_update(skip_locked=True)
            )
            if row:
                try:
                    await transmit(client, row)
                except (httpx.HTTPError, ValueError):
                    row.state = "unknown"
                row.updated_at = datetime.now(UTC)
            await session.commit()
