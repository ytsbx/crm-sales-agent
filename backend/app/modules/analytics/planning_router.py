from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import CurrentUser, require_permission
from app.core.response import ok
from app.modules.analytics import jst_goals, planning
from app.modules.analytics.planning_schema import GoalSave, PlanAction, PlanGenerate, PlanSave

router = APIRouter(tags=["Sales planning"])


@router.get("/overview")
async def overview(period: str = Query(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$"),
                   include_details: bool = True, detail_user_id: int | None = None,
                   user: CurrentUser = Depends(require_permission("customer:view")),
                   session: AsyncSession = Depends(get_db)):
    return ok(await jst_goals.overview(session, user, period, include_details=include_details,
                                       detail_user_id=detail_user_id))


@router.get("/my-goal")
async def my_goal(period: str = Query(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$"),
                  user: CurrentUser = Depends(require_permission("customer:view")),
                  session: AsyncSession = Depends(get_db)):
    return ok(await jst_goals.person_goal(session, user, period, user.id))


@router.post("/goal")
async def save_goal(payload: GoalSave, user: CurrentUser = Depends(require_permission("customer:view")),
                    session: AsyncSession = Depends(get_db)):
    result = await jst_goals.save_goal(session, user, payload)
    # 先提交目标，再取计划锁；审批派发遵守计划→目标的锁序，避免反向死锁。
    await session.commit()
    if payload.user_id is not None:
        from app.core.errors import AppError
        from app.core.timebase import today_business
        if payload.period == today_business().strftime("%Y-%m"):
            try:
                await planning.generate(session, user, PlanGenerate(owner_id=payload.user_id,
                    week_start=planning.monday(today_business())))
                result["plan_note"] = "本周草稿已备妥，已有计划保留；目标变更需重新审核"
            except AppError as exc:
                await session.rollback()
                result["plan_note"] = f"目标已保存；周计划待补齐条件：{exc.message}"
    await session.commit()
    return ok(result, "聚水潭业绩目标已保存")


@router.get("/weeks")
async def weeks(week_start: date, user: CurrentUser = Depends(require_permission("task:view")),
                session: AsyncSession = Depends(get_db), with_people: bool = False):
    return ok(await planning.get_week(session, user, week_start, with_people=with_people))


@router.post("/weeks/generate")
async def generate(payload: PlanGenerate, user: CurrentUser = Depends(require_permission("task:manage")),
                   session: AsyncSession = Depends(get_db)):
    plan = await planning.generate(session, user, payload)
    await session.commit()
    return ok(await planning.serialize(session, plan, actor=user), "周计划草稿已备妥，已有计划保留")


@router.put("/weeks/{plan_id}")
async def save(plan_id: int, payload: PlanSave, user: CurrentUser = Depends(require_permission("task:manage")),
               session: AsyncSession = Depends(get_db)):
    plan = await planning.save(session, user, plan_id, payload)
    await session.commit()
    return ok(await planning.serialize(session, plan, actor=user), "计划已保存")


@router.post("/weeks/{plan_id}/{verb}")
async def action(plan_id: int, verb: Literal["submit", "return", "issue", "revise"], payload: PlanAction,
                 user: CurrentUser = Depends(require_permission("task:manage")),
                 session: AsyncSession = Depends(get_db)):
    plan = await planning.action(session, user, plan_id, verb, payload)
    await session.commit()
    return ok(await planning.serialize(session, plan, actor=user), "计划操作成功")
