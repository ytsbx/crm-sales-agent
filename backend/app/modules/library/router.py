"""培训资料库与资料文件回收站接口。"""

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import write_audit
from app.core.database import get_db
from app.core.deps import CurrentUser, client_ip, require_permission
from app.core.response import ok, page_data
from app.modules.library import service as svc
from app.modules.library.schema import LibraryMaterialCreate
from app.modules.library.shared import manages, router as shared_router

router = APIRouter(tags=["Library"])
router.include_router(shared_router)


def _is_admin(user: CurrentUser) -> bool:
    return "admin" in user.roles


@router.get("/library/materials")
async def list_library_materials(
    _: CurrentUser = Depends(require_permission("order:view")),
    session: AsyncSession = Depends(get_db),
):
    """资料库：培训资料列表。合同模板/月结协议不在这个列表里。"""
    return ok(await svc.list_materials(session))


@router.post("/library/materials")
async def create_library_material(
    payload: LibraryMaterialCreate,
    request: Request,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    """登记一份培训资料。文件先通过 `/files/upload` 上传，这里只登记标题和文件。"""
    template, file_row, created = await svc.create_material(
        session,
        title=payload.title,
        file_id=payload.file_id,
        user_id=user.id,
    )
    if created:
        await write_audit(
            session,
            operator_id=user.id,
            action="create",
            business_type="library_material",
            business_id=template.id,
            after={
                "title": template.name,
                "version": template.version,
                "file_id": file_row.id,
            },
            ip=client_ip(request),
        )
        await session.commit()
    return ok(
        svc.serialize_material(template, file=file_row, uploader_name=user.name),
        "资料已保存" if created else "这份文件已经在资料库里，未重复建版本",
    )


@router.delete("/library/materials/{material_id}")
async def delete_library_material(
    material_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    """把培训资料移入回收站；不物理删除原文件，恢复后还能直接下载。"""
    template = await svc.delete_material(
        session,
        material_id=material_id,
        user_id=user.id,
        is_admin=_is_admin(user),
    )
    await write_audit(
        session,
        operator_id=user.id,
        action="delete",
        business_type="library_material",
        business_id=template.id,
        after={
            "title": template.name,
            "deleted_at": template.deleted_at.isoformat() if template.deleted_at else None,
        },
        ip=client_ip(request),
    )
    await session.commit()
    return ok(None, "已移入回收站")


@router.post("/library/materials/{material_id}/restore")
async def restore_library_material(
    material_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    """从回收站恢复培训资料。"""
    template = await svc.restore_material(
        session,
        material_id=material_id,
        user_id=user.id,
        is_admin=_is_admin(user),
    )
    await write_audit(
        session,
        operator_id=user.id,
        action="restore",
        business_type="library_material",
        business_id=template.id,
        after={"title": template.name, "restored_at": datetime.now(UTC).isoformat()},
        ip=client_ip(request),
    )
    await session.commit()
    return ok(svc.serialize_material(template), "资料已恢复")


@router.get("/recycle-bin/templates")
async def list_recycle_templates(
    keyword: str | None = Query(None, max_length=128),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    user: CurrentUser = Depends(require_permission("order:view", "product:view")),
    session: AsyncSession = Depends(get_db),
):
    """回收站里的资料文件：合同模板、月结协议、培训资料及授权管理的共享资料。"""
    items, total = await svc.recycle_materials(
        session, page=page, page_size=page_size, keyword=keyword,
        internal=_is_admin(user) or user.has("order:view"), shared=await manages(session, user),
    )
    return ok(page_data(items, total, page, page_size))
