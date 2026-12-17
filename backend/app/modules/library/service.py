"""培训资料库业务逻辑。

培训资料**复用** `contract_templates` 这张“资料文件”表，`doc_type='training'`
与合同模板/月结协议区分；没有另开表，是因为这张表本来就承载“一份资料 + 原文件 +
版本”的结构，再建一张同形表只会多一套迁移和回收站逻辑。合同资料库的列表默认排除
`training`，资料库页面只查 `training`，两边在界面上仍然是两个独立入口。

删除是软删：只置 `deleted_at`，原文件与 `business_files` 挂载都保留。回收站恢复时
把 `deleted_at` 清空即可，不会出现“恢复了但原文件被清理掉”的空记录。
"""

from types import SimpleNamespace

from sqlalchemy import func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.response import paginate
from app.modules.contract import service as contract_service
from app.modules.contract.model import ContractTemplate
from app.modules.file.model import BusinessFile, FileRecord
from app.modules.user.model import User

TRAINING_DOC_TYPE = "training"


def serialize_material(
    template: ContractTemplate,
    *,
    file: FileRecord | None = None,
    uploader_name: str | None = None,
) -> dict:
    """培训资料对前端的样子。

    复用合同资料的序列化，再补上“标题 / 上传人 / 当前用户能不能恢复”这几个
    培训资料页和回收站需要的字段；不复制一套文件字段，避免两边字段名漂开。
    """
    data = contract_service.serialize_template(template, file=file)
    data.update(
        {
            "title": template.name,
            "uploaded_by": template.created_by,
            "uploader_name": uploader_name,
        }
    )
    return data


async def _file_map(session: AsyncSession, ids: list[int]) -> dict[int, FileRecord]:
    """一次取回这一页资料的原文件，避免逐行 N+1。

    同一资料历史上可能挂过多次文件；按 `business_files.id desc` 取最新一条，
    与合同资料库的读取口径保持一致。
    """
    if not ids:
        return {}
    links = (
        await session.execute(
            select(BusinessFile.business_id, FileRecord)
            .join(FileRecord, FileRecord.id == BusinessFile.file_id)
            .where(
                BusinessFile.business_type == contract_service.TEMPLATE_FILE_BUSINESS_TYPE,
                BusinessFile.business_id.in_(ids),
            )
            .order_by(BusinessFile.id.desc())
        )
    ).all()
    out: dict[int, FileRecord] = {}
    for business_id, file_row in links:
        out.setdefault(business_id, file_row)
    return out


async def _uploader_names(session: AsyncSession, ids: list[int | None]) -> dict[int, str]:
    cleaned = sorted({i for i in ids if i})
    if not cleaned:
        return {}
    rows = (
        await session.execute(select(User.id, User.name).where(User.id.in_(cleaned)))
    ).all()
    return {int(user_id): name for user_id, name in rows}


async def list_materials(session: AsyncSession, *, keyword: str | None = None,
                         page: int | None = None, page_size: int = 5) -> list[dict]:
    """资料库里的培训资料（不含回收站里的）。"""
    stmt = (select(ContractTemplate)
            .where(
                ContractTemplate.doc_type == TRAINING_DOC_TYPE,
                ContractTemplate.deleted_at.is_(None),
            )
            .order_by(ContractTemplate.created_at.desc(), ContractTemplate.id.desc()))
    if keyword:
        stmt = stmt.where(ContractTemplate.name.icontains(keyword.strip(), autoescape=True))
    if page is not None:
        stmt = stmt.offset((page - 1) * page_size).limit(page_size)
    rows = (await session.execute(stmt)).scalars().all()
    files = await _file_map(session, [row.id for row in rows])
    names = await _uploader_names(session, [row.created_by for row in rows])
    return [
        serialize_material(
            row,
            file=files.get(row.id),
            uploader_name=names.get(row.created_by) if row.created_by else None,
        )
        for row in rows
    ]


async def list_deleted_templates(
    session: AsyncSession,
    *,
    page: int,
    page_size: int,
    keyword: str | None = None,
) -> tuple[list[dict], int]:
    """回收站里的资料文件：合同模板、月结协议、培训资料都在这里。

    合同文档（`contract_documents`）另有自己的回收站分区，不混在这张表里。
    """
    stmt = select(ContractTemplate).where(ContractTemplate.deleted_at.is_not(None))
    if keyword:
        like = f"%{keyword.strip()}%"
        stmt = stmt.where(
            ContractTemplate.name.ilike(like)
            | ContractTemplate.doc_type.ilike(like)
        )
    stmt = stmt.order_by(ContractTemplate.deleted_at.desc(), ContractTemplate.id.desc())
    rows, total = await paginate(session, stmt, page, page_size)
    files = await _file_map(session, [row.id for row in rows])
    names = await _uploader_names(session, [row.created_by for row in rows])
    return [
        serialize_material(
            row,
            file=files.get(row.id),
            uploader_name=names.get(row.created_by) if row.created_by else None,
        )
        for row in rows
    ], total


async def create_material(
    session: AsyncSession,
    *,
    title: str,
    file_id: int,
    user_id: int,
) -> tuple[ContractTemplate, FileRecord, bool]:
    """登记一份培训资料；复用合同资料的上传校验、版本与幂等逻辑。"""
    payload = SimpleNamespace(
        doc_type=TRAINING_DOC_TYPE,
        name=title,
        file_id=file_id,
    )
    return await contract_service.create_file_template(
        session, payload=payload, user_id=user_id
    )


async def delete_material(
    session: AsyncSession,
    *,
    material_id: int,
    user_id: int,
    is_admin: bool,
) -> ContractTemplate:
    return await contract_service.soft_delete_template(
        session,
        material_id,
        user_id=user_id,
        is_admin=is_admin,
        doc_types={TRAINING_DOC_TYPE},
    )


async def restore_material(
    session: AsyncSession,
    *,
    material_id: int,
    user_id: int,
    is_admin: bool,
) -> ContractTemplate:
    return await contract_service.restore_template(
        session,
        material_id,
        user_id=user_id,
        is_admin=is_admin,
        doc_types={TRAINING_DOC_TYPE},
    )

async def recycle_materials(session, *, page, page_size, keyword, internal, shared):
    """不同来源的资料按删除时间统一分页，先在数据库侧限定可见范围。"""
    from .shared_model import Edition, Material

    if not shared:
        if not internal:
            return [], 0
        return await list_deleted_templates(session, page=page, page_size=page_size, keyword=keyword)

    stmt = select(Material.id.label("id"), Material.deleted_at.label("removed"),
                  literal(True).label("shared")).where(Material.deleted_at.is_not(None))
    if keyword:
        stmt = stmt.where(Material.title.icontains(keyword.strip(), autoescape=True))
    if internal:
        old = select(ContractTemplate.id, ContractTemplate.deleted_at, literal(False)).where(
            ContractTemplate.deleted_at.is_not(None))
        if keyword:
            old = old.where(ContractTemplate.name.icontains(keyword.strip(), autoescape=True)
                            | ContractTemplate.doc_type.icontains(keyword.strip(), autoescape=True))
        stmt = stmt.union_all(old)
    source = stmt.subquery()
    total = await session.scalar(select(func.count()).select_from(source))
    keys = (await session.execute(select(source).order_by(
        source.c.removed.desc(), source.c.shared.desc(), source.c.id.desc()
    ).offset((page - 1) * page_size).limit(page_size))).all()
    result = {}
    ids = [k.id for k in keys if k.shared]
    if ids:
        for m, e, name in await session.execute(select(Material, Edition, User.name)
                .join(Edition, (Edition.material_id == Material.id) & (Edition.version == Material.version))
                .outerjoin(User, User.id == Edition.uploaded_by)
                .where(Material.id.in_(ids), Material.deleted_at.is_not(None))):
            result[True, m.id] = dict(id=m.id, title=m.title, doc_type="shared",
                doc_type_label="共享资料", version=m.version, uploader_name=name,
                deleted_at=m.deleted_at, file_name=e.file_name)
    old_ids = [k.id for k in keys if not k.shared]
    if old_ids:
        templates = (await session.scalars(select(ContractTemplate).where(
            ContractTemplate.id.in_(old_ids), ContractTemplate.deleted_at.is_not(None)))).all()
        files = await _file_map(session, old_ids)
        names = await _uploader_names(session, [t.created_by for t in templates])
        for t in templates:
            result[False, t.id] = serialize_material(t, file=files.get(t.id), uploader_name=names.get(t.created_by))
    return [result[k.shared, k.id] for k in keys if (k.shared, k.id) in result], total
