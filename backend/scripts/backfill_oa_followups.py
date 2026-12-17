"""Preview or enqueue snapshots for historical CRM follow-up tasks."""

import argparse
import asyncio
import json
import re

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import SessionLocal
from app.modules.customer.model import Customer
from app.modules.oa import identity_platform, tasks
from app.modules.task.locking import lock_task_customers
from app.modules.task.model import OaTaskEvent, Task
from app.modules.user.model import User
from app.modules.user.service import get_user_roles_and_permissions, lock_user_row

TOKEN_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,139}")
MAX_ID = 2**63 - 1


def options(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, help="已在 OA 登记的 CRM 来源")
    parser.add_argument("--scope", required=True, help="已在 OA 登记的路由范围")
    parser.add_argument("--assignee", action="append", required=True, metavar="CRM_ID=OA_PERSON_REF",
                        help="已核对的 CRM 经办账号与其待办引用，可重复提供")
    parser.add_argument("--refresh-managed", action="store_true",
                        help="托管模式下为已有旧人员快照的未完成任务追加新修订")
    parser.add_argument("--after-id", type=int, default=0, help="只检查 ID 大于此值的任务")
    parser.add_argument("--limit", type=int, default=200, help="本批最多检查 1–1000 条，默认 200")
    parser.add_argument("--apply", action="store_true", help="将合规快照入队，默认只预览")
    args = parser.parse_args(argv)
    if (not tasks.delivery_configured() or args.source != settings.oa_task_source
            or args.scope != settings.oa_task_scope or not TOKEN_REF.fullmatch(args.scope)):
        parser.error("OA 待办投递未配置，或指定来源/范围与 CRM 配置不一致")
    if not (0 <= args.after_id <= MAX_ID and 1 <= args.limit <= 1000):
        parser.error("任务游标或本批条数超出范围")

    if args.refresh_managed and not settings.identity_platform_bindings_enabled:
        parser.error("--refresh-managed 需要先启用 OA 身份平台")

    confirmed = {}
    for value in args.assignee:
        owner, _, reference = value.partition("=")
        if (not re.fullmatch(r"[1-9][0-9]{0,18}", owner)
                or not TOKEN_REF.fullmatch(reference) or reference == "unassigned"):
            parser.error("--assignee 必须是有效的 CRM_ID=OA_PERSON_REF")
        owner_id = int(owner)
        if (owner_id > MAX_ID or owner_id in confirmed or reference in confirmed.values()
                or tasks.assignee_ref(owner_id) != reference):
            parser.error("人员映射重复，或已核对的引用与 CRM 快照配置不一致")
        confirmed[owner_id] = reference
    return args, confirmed


async def can_handle(session: AsyncSession, owner_id: int) -> bool:
    roles, permissions = await get_user_roles_and_permissions(session, owner_id)
    return any(role.code == "admin" for role in roles) or {"task:view", "task:manage"} <= permissions


async def eligible_owner(session: AsyncSession, owner_id: int) -> bool:
    return await can_handle(session, owner_id) and (
        not settings.identity_platform_bindings_enabled
        or await identity_platform.resolve(account_id=owner_id) is not None
    )


def eligible(owners, *, refresh_managed=False):
    if refresh_managed:
        previous = tasks.latest(Task.id).correlate(Task).scalar_subquery()
        event_filter = (
            (previous["source"].as_string() == settings.oa_task_source)
            & (previous["data"]["scope_ref"].as_string() == settings.oa_task_scope)
            & previous["data"]["optional_hint"].as_string().is_distinct_from(tasks.PLATFORM_ASSIGNEE_HINT)
        )
    else:
        event_filter = ~select(OaTaskEvent.id).where(OaTaskEvent.task_id == Task.id).exists()
    return (
        select(Task)
        .join(Customer, Customer.id == Task.customer_id)
        .join(User, User.id == Task.owner_id)
        .where(
            Task.task_type == "followup",
            Task.customer_id > 0,
            Task.status.in_(("pending", "doing")),
            Task.owner_id.in_(owners),
            Customer.status == "active",
            Customer.deleted_at.is_(None),
            User.status == "active",
            event_filter,
        )
    )


async def preview(session: AsyncSession, confirmed, after_id, limit, *, refresh_managed=False):
    owners = [owner_id for owner_id in confirmed if await eligible_owner(session, owner_id)]
    statement = eligible(owners, refresh_managed=refresh_managed).where(Task.id > after_id).order_by(Task.id).limit(limit)
    return [
        {"task_id": task.id, "owner_id": task.owner_id, "assignee_ref": confirmed[task.owner_id],
         "source_status": task.status}
        for task in (await session.scalars(statement)).all()
    ]


async def enqueue_snapshot(
    session: AsyncSession, task_id: int, owner_id: int, reference: str, *, refresh_managed=False,
) -> bool:
    # Offboarding locks the account before touching customers. Task writes lock customer then task.
    if not await lock_user_row(session, owner_id):
        return False
    parents = await lock_task_customers(session, [task_id])
    locked = await session.scalar(select(Task).where(Task.id == task_id).with_for_update()
                                  .execution_options(populate_existing=True))
    if locked is None or locked.customer_id != parents.get(task_id):
        return False
    # A separate statement after the row lock sees events committed by the preceding writer.
    task = await session.scalar(eligible([owner_id], refresh_managed=refresh_managed).where(Task.id == task_id))
    if task is None or tasks.assignee_ref(owner_id) != reference or not await eligible_owner(session, owner_id):
        return False
    connection = await session.connection()
    await connection.run_sync(lambda conn: tasks.capture(None, conn, task))
    return True


async def main():
    args, confirmed = options()
    async with SessionLocal() as session:
        candidates = await preview(
            session, confirmed, args.after_id, args.limit, refresh_managed=args.refresh_managed,
        )

    queued, skipped = [], []
    if args.apply:
        for candidate in candidates:
            task_id = candidate["task_id"]
            async with SessionLocal.begin() as session:
                created = await enqueue_snapshot(
                    session, task_id, candidate["owner_id"], candidate["assignee_ref"],
                    refresh_managed=args.refresh_managed,
                )
            (queued if created else skipped).append(task_id)

    print(json.dumps({
        "mode": "apply" if args.apply else "preview", "source": args.source, "scope": args.scope,
        "refresh_managed": args.refresh_managed,
        "candidates": candidates, "queued_task_ids": queued, "skipped_after_recheck": skipped,
        "next_after_id": candidates[-1]["task_id"] if len(candidates) == args.limit else None,
    }, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
