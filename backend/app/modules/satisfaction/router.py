import re
from datetime import date
from typing import Annotated
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.deps import CurrentUser, get_current_user
from app.core.errors import AppError, ErrorCode
from app.core.response import ok
from app.core.timebase import business_day_start
from app.modules.satisfaction.model import SatisfactionLink, SatisfactionResponse
from app.modules.satisfaction.scoring import GROUPS, RATINGS, TEMPLATE_VERSION, WEIGHTS, grade, score_tenths
from app.modules.user.model import User

router = APIRouter(prefix="/satisfaction", tags=["satisfaction"])
LINK_ROLES = {"salesperson", "sales_manager", "admin"}
Rating = Annotated[int, Field(strict=True, ge=1, le=5)]
ShortText = Annotated[str, StringConstraints(strip_whitespace=True, max_length=150)]
#: 客户名称是问卷第一项，也是唯一强制填写的身份字段；空串/纯空格在入口就拒绝。
RequiredShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=150)]
Comment = Annotated[str, StringConstraints(strip_whitespace=True, max_length=1500)]


class Submission(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: UUID
    template_version: int
    scores: Annotated[list[Rating], Field(min_length=len(WEIGHTS), max_length=len(WEIGHTS))]
    customer_name: RequiredShortText
    wangwang_store: ShortText = ""
    contacted_salesperson: ShortText = ""
    order_number: ShortText = ""
    evaluation_date: date | None = None
    evaluator_contact: ShortText = ""
    best: Comment = ""
    improvement: Comment = ""
    suggestions: Comment = ""
    willingness: Comment = ""


@router.post("/my-link")
async def my_link(
    request: Request,
    user: CurrentUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
):
    if LINK_ROLES.isdisjoint(user.roles):
        raise AppError(ErrorCode.FORBIDDEN, "当前账号没有客户评价链接权限", 403)
    await session.execute(select(User.id).where(User.id == user.id).with_for_update())
    link = await session.get(SatisfactionLink, user.id)
    if link is None:
        link = SatisfactionLink(salesperson_id=user.id, token=uuid4())
        session.add(link)
        await session.commit()
    path = f"/customer-survey/{link.token}"
    origin = public_survey_origin(request.url.hostname)
    return ok({"path": path, "public_url": f"{origin}{path}" if origin else None})


def public_survey_origin(crm_host: str | None) -> str | None:
    try:
        origin = urlsplit(settings.satisfaction_public_origin.strip())
        host = (origin.hostname or "").rstrip(".").lower()
        if (
            origin.scheme == "https"
            and re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*", host)
            and origin.netloc.lower() in {host, f"{host}:443"}
            and origin.path in ("", "/")
            and not origin.query
            and not origin.fragment
        ):
            return f"https://{host}"
    except ValueError:
        pass
    return None


async def survey_owner(session: AsyncSession, token: UUID, *, for_submission: bool = False) -> User:
    stmt = (
        select(User).join(SatisfactionLink, SatisfactionLink.salesperson_id == User.id)
        .where(SatisfactionLink.token == token, User.status == "active")
    )
    if for_submission:
        stmt = stmt.with_for_update(of=SatisfactionLink)
    user = await session.scalar(stmt)
    if user is None:
        raise AppError(ErrorCode.NOT_FOUND, "问卷链接无效或已停用", 404)
    return user


@router.get("/public/{token}")
async def public_form(token: UUID, response: Response, session: AsyncSession = Depends(get_db)):
    await survey_owner(session, token)
    response.headers["Cache-Control"] = "no-store"
    return ok({
        "template_version": TEMPLATE_VERSION,
        "groups": [
            {"title": title, "questions": [{"text": text, "weight": weight} for text, weight in questions]}
            for title, questions in GROUPS
        ],
        "ratings": RATINGS,
    })


@router.post("/public/{token}/responses")
async def submit(token: UUID, body: Submission, session: AsyncSession = Depends(get_db)):
    user = await survey_owner(session, token, for_submission=True)
    answers = body.model_dump(mode="json", exclude={"request_id", "template_version"})
    existing = await session.get(SatisfactionResponse, (body.request_id, user.id))
    if existing:
        if (existing.salesperson_id, existing.template_version, existing.answers) != (
            user.id, body.template_version, answers,
        ):
            raise AppError(ErrorCode.VERSION_CONFLICT, "本次提交内容已变化，请重新打开问卷", 409)
        return ok({})
    if body.template_version != TEMPLATE_VERSION:
        raise AppError(ErrorCode.VERSION_CONFLICT, "问卷已更新，请重新打开后填写", 409)
    session.add(SatisfactionResponse(
        id=body.request_id,
        salesperson_id=user.id,
        salesperson_name=user.name,
        template_version=body.template_version,
        score_tenths=score_tenths(body.scores),
        answers=answers,
    ))
    await session.commit()
    return ok({})


@router.get("/results")
async def results(
    response: Response,
    month: date,
    salesperson_id: int | None = None,
    page: int = Query(1, ge=1),
    user: CurrentUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
    low_score_only: bool = False,
    # 全站分页允许 10/20/50/100；满意度明细为了控制查询量，实际最多取 20 条。
    # 不能继续用 le=20：用户在其他页面记住 50/100 后打开满意度，FastAPI 会在进入
    # 函数前直接 422，列表整块消失。这里先接受请求，再在函数里夹到 20，保证能看。
    page_size: int = Query(20, ge=1, le=100),
):
    page_size = min(page_size, 20)
    personal = "admin" not in user.roles
    if personal and LINK_ROLES.isdisjoint(user.roles):
        raise AppError(ErrorCode.FORBIDDEN, "当前账号没有客户评价查看权限", 403)
    if personal and salesperson_id is not None and salesperson_id != user.id:
        raise AppError(ErrorCode.FORBIDDEN, "只能查看自己的客户评价", 403)
    response.headers["Cache-Control"] = "no-store"
    if not 2000 <= month.year <= 9998 or month.day != 1:
        raise AppError(ErrorCode.PARAM_ERROR, "请选择有效的统计月份", 400)
    next_month = date(month.year + (month.month == 12), month.month % 12 + 1, 1)
    record = SatisfactionResponse
    month_filter = (
        record.created_at >= business_day_start(month.year, month.month),
        record.created_at < business_day_start(next_month.year, next_month.month),
    )
    if personal:
        month_filter += (record.salesperson_id == user.id,)
    count = func.count(record.id)
    summaries = await session.execute(
        select(
            record.salesperson_id, User.name, count, func.avg(record.score_tenths),
            func.sum(case((record.score_tenths >= 800, 1), else_=0)),
            func.sum(case((record.score_tenths < 700, 1), else_=0)),
        )
        .join(User, User.id == record.salesperson_id)
        .where(*month_filter)
        .group_by(record.salesperson_id, User.name)
        .order_by(User.name, record.salesperson_id)
    )
    filters = month_filter
    if salesperson_id is not None:
        filters += (record.salesperson_id == salesperson_id,)
    if low_score_only:
        filters += (record.score_tenths < 700,)
    total = await session.scalar(select(count).where(*filters))
    rows = await session.scalars(
        select(record).where(*filters).order_by(record.created_at.desc(), record.id.desc())
        .offset((page - 1) * page_size).limit(page_size)
    )
    return ok({
        "summary": [
            {
                "salesperson_id": employee_id, "name": name, "count": number,
                "average": round(float(average) / 10, 1),
                "passing": passing, "needs_followup": needs_followup,
            }
            for employee_id, name, number, average, passing, needs_followup in summaries
        ],
        "items": [
            {
                "id": row.id, "name": row.salesperson_name, "created_at": row.created_at,
                "score": row.score_tenths / 10, "grade": grade(row.score_tenths),
                "needs_followup": row.score_tenths < 700, "answers": row.answers,
            }
            for row in rows
        ],
        "questions": [text for _, questions in GROUPS for text, _ in questions],
        "question_groups": [
            {"title": title, "questions": [text for text, _ in questions]}
            for title, questions in GROUPS
        ],
        "total": total, "page_size": page_size,
    })
