"""我方签约主体档案接口。

权限怎么分：
- **读**：`order:view` 或 `settings:manage`——合同页要能选主体，业务员只有 order:*；
- **写**：`settings:manage`——改抬头、改账号属于管理员动作，和系统设置同一档。
"""

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import write_audit
from app.core.database import get_db
from app.core.deps import CurrentUser, client_ip, require_permission
from app.core.response import ok
from app.modules.company import service as svc
from app.modules.company.model import SUBJECT_STATUS_LABEL
from app.modules.company.schema import (
    CompanySubjectBrief,
    CompanySubjectCreate,
    CompanySubjectOut,
    CompanySubjectUpdate,
)

router = APIRouter(prefix="/company-subjects", tags=["company-subject"])


def _out(row) -> dict:
    data = CompanySubjectOut.model_validate(row).model_dump()
    data["status_label"] = SUBJECT_STATUS_LABEL.get(row.status, row.status)
    return data


@router.get("")
async def list_subjects(
    include_disabled: bool = Query(False, description="是否连已停用的一起返回"),
    user: CurrentUser = Depends(require_permission("order:view", "settings:manage")),
    session: AsyncSession = Depends(get_db),
):
    rows = await svc.list_subjects(session, include_disabled=include_disabled)
    return ok([_out(row) for row in rows])


@router.get("/default")
async def get_default(
    user: CurrentUser = Depends(require_permission("order:view", "settings:manage")),
    session: AsyncSession = Depends(get_db),
):
    """合同页打开时先问一句"默认用哪个"。没有档案时返回 null，前端提示去补。"""
    row = await svc.get_default(session)
    return ok(_out(row) if row else None)


@router.get("/brief")
async def list_brief(
    user: CurrentUser = Depends(require_permission("order:view", "settings:manage")),
    session: AsyncSession = Depends(get_db),
):
    """下拉专用：只要 id / 名称 / 税号。"""
    rows = await svc.list_subjects(session)
    return ok([CompanySubjectBrief.model_validate(row).model_dump() for row in rows])


@router.post("")
async def create_subject(
    payload: CompanySubjectCreate,
    request: Request,
    user: CurrentUser = Depends(require_permission("settings:manage")),
    session: AsyncSession = Depends(get_db),
):
    row = await svc.create_subject(
        session, data=payload.model_dump(exclude_unset=True), operator_id=user.id
    )
    await write_audit(
        session,
        operator_id=user.id,
        action="create",
        business_type="company_subject",
        business_id=row.id,
        after={"name": row.name, "credit_code": row.credit_code, "is_default": row.is_default},
        ip=client_ip(request),
    )
    await session.commit()
    return ok(_out(row), "已新增签约主体")


@router.patch("/{subject_id}")
async def update_subject(
    subject_id: int,
    payload: CompanySubjectUpdate,
    request: Request,
    user: CurrentUser = Depends(require_permission("settings:manage")),
    session: AsyncSession = Depends(get_db),
):
    row = await svc.get_subject(session, subject_id)
    before = {"name": row.name, "status": row.status, "is_default": row.is_default}
    data = payload.model_dump(exclude_unset=True)
    await svc.update_subject(session, row=row, data=data)
    await write_audit(
        session,
        operator_id=user.id,
        action="update",
        business_type="company_subject",
        business_id=row.id,
        before=before,
        after={
            "name": row.name,
            "status": row.status,
            "is_default": row.is_default,
            "fields": sorted(data.keys()),
        },
        ip=client_ip(request),
    )
    await session.commit()
    return ok(_out(row), "已保存")


@router.post("/{subject_id}/default")
async def make_default(
    subject_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("settings:manage")),
    session: AsyncSession = Depends(get_db),
):
    row = await svc.get_subject(session, subject_id)
    await svc.set_default(session, row=row)
    await write_audit(
        session,
        operator_id=user.id,
        action="update",
        business_type="company_subject",
        business_id=row.id,
        after={"is_default": True},
        ip=client_ip(request),
    )
    await session.commit()
    return ok(_out(row), "已设为默认主体")
