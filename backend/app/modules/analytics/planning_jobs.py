"""周一生成草稿，绝不自动批准或派发。沿用通用调度开关。"""
import logging

from sqlalchemy import select

from app.core.database import SessionLocal
from app.core.data_scope import scoped_owner_ids
from app.core.deps import CurrentUser
from app.core.errors import AppError
from app.core.timebase import today_business
from app.modules.analytics import jst_goals, planning
from app.modules.analytics.model import SalesTarget
from app.modules.analytics.planning_schema import PlanGenerate
from app.modules.user.model import User
from app.modules.user.service import get_user_roles_and_permissions, resolve_data_scope

logger = logging.getLogger(__name__)


async def run_weekly_plans():
    week = planning.monday(today_business())
    async with SessionLocal() as session:
        owners = list((await session.scalars(select(SalesTarget.user_id).where(
            SalesTarget.period == today_business().strftime("%Y-%m"), SalesTarget.deleted_at.is_(None),
            SalesTarget.assess_basis == jst_goals.BASIS, SalesTarget.user_id.is_not(None)))).all())
        people = list((await session.scalars(select(User).where(User.status == "active").order_by(User.id))).all())
        reviewers = []
        for person in people:
            roles, permissions = await get_user_roles_and_permissions(session, person.id)
            ctx = CurrentUser(person, permissions, [role.code for role in roles], resolve_data_scope(roles))
            if jst_goals.manager(ctx) and ("admin" in ctx.roles or {"customer:view", "task:view", "task:manage"}.issubset(permissions)):
                reviewers.append((ctx, await scoped_owner_ids(session, ctx)))
    generated = skipped = 0
    for owner_id in owners:
        reviewer = next((actor for actor, scope in reviewers if scope is None or owner_id in scope), None)
        if reviewer is None:
            skipped += 1
            continue
        try:
            async with SessionLocal() as session:
                await planning.generate(session, reviewer, PlanGenerate(owner_id=owner_id, week_start=week))
                await session.commit()
            generated += 1
        except AppError as exc:
            skipped += 1
            logger.info("周计划待补条件 owner=%s code=%s", owner_id, exc.code)
        except Exception:
            skipped += 1
            logger.exception("周计划草稿生成失败 owner=%s", owner_id)
    logger.info("周计划草稿扫描完成：已备妥 %s，待补条件 %s；未派发", generated, skipped)
    return {"ready": generated, "skipped": skipped}
