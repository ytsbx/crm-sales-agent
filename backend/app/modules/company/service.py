"""我方签约主体档案的读写。

三条口径写在前面，后面每个函数都按它做：

1. **一个名字只有一条**：同名再建直接拒（`DUPLICATE`），否则下拉里两条一模一样的
   全称，选谁都是猜。
2. **默认主体唯一**：设默认时先把别人摘掉，再设自己；两步在同一个事务里，
   靠部分唯一索引兜并发。
3. **不硬删除**：合同快照里已经写了主体全称，档案行删掉就查不到出处。
   不用了就 `status=disabled`，历史仍然可查。
"""

from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError, ErrorCode
from app.modules.company.model import SUBJECT_STATUS_LABEL, CompanySubject


async def list_subjects(
    session: AsyncSession, *, include_disabled: bool = False
) -> list[CompanySubject]:
    """列表：默认主体排最前，其余按名称。

    排序为什么把默认放最前：合同页打开时下拉第一项就是它，业务员不用再翻。
    """
    stmt = select(CompanySubject)
    if not include_disabled:
        stmt = stmt.where(CompanySubject.status == "active")
    stmt = stmt.order_by(CompanySubject.is_default.desc(), CompanySubject.name.asc())
    return list((await session.execute(stmt)).scalars().all())


async def get_subject(session: AsyncSession, subject_id: int) -> CompanySubject:
    row = await session.get(CompanySubject, subject_id)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "签约主体不存在", 404)
    return row


async def get_default(session: AsyncSession) -> CompanySubject | None:
    """取默认主体；一条都没有时返回 None（不报错）。

    为什么返回 None 而不是报错：合同页要先能正常打开，缺档案应该是
    "提示去设置里补"，不该把整个页面打成 500。
    """
    return (
        await session.execute(
            select(CompanySubject).where(CompanySubject.is_default.is_(True)).limit(1)
        )
    ).scalar_one_or_none()


async def create_subject(
    session: AsyncSession, *, data: dict, operator_id: int | None
) -> CompanySubject:
    name = (data.get("name") or "").strip()
    if not name:
        raise AppError(ErrorCode.REQUIRED_FIELD_MISSING, "公司全称不能为空", 422)

    exists = (
        await session.execute(
            select(CompanySubject.id).where(func.lower(CompanySubject.name) == name.lower())
        )
    ).first()
    if exists:
        raise AppError(ErrorCode.DUPLICATE, "这个公司全称已经在档案里了", 409)

    credit_code = (data.get("credit_code") or "").strip() or None
    if credit_code:
        clash = (
            await session.execute(
                select(CompanySubject.id).where(CompanySubject.credit_code == credit_code)
            )
        ).first()
        if clash:
            raise AppError(ErrorCode.DUPLICATE, "这个统一社会信用代码已经被别的档案占用", 409)

    # 第一条档案自动成为默认：否则业务员第一次进合同页会看到空下拉，
    # 得先去设置里点一下"设默认"才能用。
    has_any = (await session.execute(select(CompanySubject.id).limit(1))).first()
    is_default = bool(data.get("is_default")) or has_any is None
    if is_default:
        await _clear_default(session)

    row = CompanySubject(
        name=name,
        short_name=(data.get("short_name") or "").strip() or None,
        credit_code=credit_code,
        address=(data.get("address") or "").strip() or None,
        phone=(data.get("phone") or "").strip() or None,
        legal_person=(data.get("legal_person") or "").strip() or None,
        bank_name=(data.get("bank_name") or "").strip() or None,
        bank_account=(data.get("bank_account") or "").strip() or None,
        is_default=is_default,
        status="active",
        remark=(data.get("remark") or "").strip() or None,
        created_by=operator_id,
    )
    session.add(row)
    await session.flush()
    return row


async def update_subject(
    session: AsyncSession, *, row: CompanySubject, data: dict
) -> CompanySubject:
    """改档案。只处理显式传进来的字段。"""
    if "name" in data and data["name"] is not None:
        name = str(data["name"]).strip()
        if not name:
            raise AppError(ErrorCode.REQUIRED_FIELD_MISSING, "公司全称不能为空", 422)
        clash = (
            await session.execute(
                select(CompanySubject.id).where(
                    func.lower(CompanySubject.name) == name.lower(),
                    CompanySubject.id != row.id,
                )
            )
        ).first()
        if clash:
            raise AppError(ErrorCode.DUPLICATE, "这个公司全称已经在档案里了", 409)
        row.name = name

    if "credit_code" in data:
        credit_code = (data["credit_code"] or "").strip() or None
        if credit_code:
            clash = (
                await session.execute(
                    select(CompanySubject.id).where(
                        CompanySubject.credit_code == credit_code,
                        CompanySubject.id != row.id,
                    )
                )
            ).first()
            if clash:
                raise AppError(ErrorCode.DUPLICATE, "这个统一社会信用代码已经被别的档案占用", 409)
        row.credit_code = credit_code

    if "status" in data and data["status"] is not None:
        status = str(data["status"])
        if status not in SUBJECT_STATUS_LABEL:
            raise AppError(ErrorCode.PARAM_ERROR, "主体状态只能是 active 或 disabled", 422)
        if status == "disabled" and row.is_default:
            # 停用默认主体会让"没选时用默认"这条规则突然失效，
            # 强制先把别的设成默认，避免合同页打开就是错的主体。
            raise AppError(
                ErrorCode.STATUS_NOT_ALLOWED,
                "这是默认主体，请先把其他主体设为默认，再停用它",
                409,
            )
        row.status = status

    if "is_default" in data and data["is_default"] is not None:
        if data["is_default"]:
            await set_default(session, row=row)
        elif row.is_default:
            raise AppError(
                ErrorCode.STATUS_NOT_ALLOWED, "至少要保留一个默认主体，请直接设另一个为默认", 409
            )

    for field in ("short_name", "address", "phone", "legal_person", "bank_name", "bank_account", "remark"):
        if field in data:
            value = data[field]
            setattr(row, field, (str(value).strip() or None) if value is not None else None)

    await session.flush()
    return row


async def set_default(session: AsyncSession, *, row: CompanySubject) -> CompanySubject:
    """把某条设为默认。先摘旧默认，再设新的——同一事务内完成。"""
    await _clear_default(session, keep_id=row.id)
    row.is_default = True
    if row.status != "active":
        # 停用的主体不能当默认：否则合同页默认选中的是一条"已停用"。
        row.status = "active"
    row.updated_at = datetime.now(UTC)
    await session.flush()
    return row


async def _clear_default(session: AsyncSession, *, keep_id: int | None = None) -> None:
    stmt = select(CompanySubject).where(CompanySubject.is_default.is_(True))
    if keep_id is not None:
        stmt = stmt.where(CompanySubject.id != keep_id)
    for other in (await session.execute(stmt)).scalars().all():
        other.is_default = False
    await session.flush()
