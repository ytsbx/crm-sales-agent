"""按 CRM 任务编号只读核对投递历史，不联系 OA，不补投。"""
import argparse
import asyncio
import json

from sqlalchemy import select

from app.core.database import SessionLocal
from app.modules.task.model import OaTaskEvent, Task


async def inspect_task(session, task_id):
    task = await session.get(Task, task_id)
    if not task:
        raise ValueError("找不到任务")
    events = await session.scalars(
        select(OaTaskEvent).where(OaTaskEvent.task_id == task_id).order_by(OaTaskEvent.revision)
    )
    history = []
    previous_owner = None
    for event in events:
        data = event.body["data"]
        receipt = event.receipt or {}
        owner = data.get("assignee_ref")
        history.append(dict(
            revision=event.revision, event_id=event.body["id"],
            crm_status=data["source_status"], delivery=event.state,
            reassigned=previous_owner is not None and owner != previous_owner,
            receipt_id=receipt.get("receipt_id"), oa_processing=receipt.get("processing_status"),
            updated_at=event.updated_at.isoformat() if event.updated_at else None,
        ))
        previous_owner = owner
    return dict(task_id=task.id, crm_status=task.status, employee_read=None, history=history)


async def main(task_id):
    async with SessionLocal() as session:
        print(json.dumps(await inspect_task(session, task_id), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task_id", type=int)
    asyncio.run(main(parser.parse_args().task_id))
