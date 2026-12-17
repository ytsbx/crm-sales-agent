"""合同管理专用分页。正式台账、编辑草稿、导出原件各自沿用原权限。"""
from sqlalchemy import and_, func, literal, select, union_all

from app.core.errors import AppError, ErrorCode
from app.modules.company.model import CompanySubject
from app.modules.customer.model import Customer
from app.modules.quote.model import QuoteVersion
from .model import ContractDocument as Doc, ContractDraft as Draft, ContractExport as Export


def linked(field, identity):
    return select(Doc.id).where(
        # 回收站中的正式合同仍保留来源，防止导出记录重新出现或再次发起审批。
        Doc.filled_data[field].as_integer() == identity
    ).exists()


async def bind_export(session, payload, filled):
    key = getattr(payload, "ledger_export_id", None)
    if not key:
        return
    export = await session.get(Export, key, with_for_update=True)
    if (not export or export.deleted_at or export.customer_id != payload.customer_id
            or export.quote_version_id != payload.quote_version_id):
        raise AppError(ErrorCode.PARAM_ERROR, "请核对导出记录的客户和报价版本", 422)
    filled["_ledger_number"] = export.doc_no
    if export.draft_id:
        draft = await session.get(Draft, export.draft_id, with_for_update=True)
        if draft and (draft.customer_id != export.customer_id or (
            not draft.deleted_at and draft.last_exported_at and draft.updated_at > draft.last_exported_at
        )):
            raise AppError(ErrorCode.VERSION_CONFLICT, "草稿已更新，请重新导出", 409)
        latest = await session.scalar(select(Export.id).where(
            Export.draft_id == export.draft_id, Export.customer_id == export.customer_id
        ).order_by(Export.created_at.desc(), Export.id.desc()).limit(1))
        if latest != key or await session.scalar(select(linked("_ledger_draft_id", export.draft_id))):
            raise AppError(ErrorCode.VERSION_CONFLICT, "草稿已更新或已登记，请刷新台账", 409)
        filled["_ledger_draft_id"] = export.draft_id
    if await session.scalar(select(linked("_ledger_export_id", key))):
        raise AppError(ErrorCode.VERSION_CONFLICT, "该导出记录已登记，请刷新台账", 409)
    filled["_ledger_export_id"] = key


async def ledger_page(session, documents, owner_ids, page, size, *, trash=False, keyword=None):
    formal = documents.with_only_columns(
        literal("doc").label("kind"), Doc.id.label("key"), (Doc.deleted_at if trash else Doc.created_at).label("stamp"),
        maintain_column_froms=True,
    )
    # 每份草稿展示最后一次导出，未关联草稿的独立导出按自身 ID 区分。
    ranked = select(
        Export.id, Export.customer_id, Export.draft_id, Export.created_at, Export.deleted_at, Export.file_name, Export.doc_no,
        func.row_number().over(
            partition_by=(Export.customer_id, func.coalesce(Export.draft_id, -Export.id)),
            order_by=(Export.created_at.desc(), Export.id.desc()),
        ).label("rn"),
    ).subquery()
    scope = [Customer.deleted_at.is_(None)]
    if owner_ids is not None:
        scope.append(Customer.owner_id.in_(owner_ids))
    drafts = select(literal("draft"), Draft.id, Draft.deleted_at if trash else Draft.updated_at).join(
        Customer, Customer.id == Draft.customer_id
    ).where(*scope, Draft.deleted_at.is_not(None) if trash else Draft.deleted_at.is_(None), ~linked("_ledger_draft_id", Draft.id),
            ~select(Export.id).where(Export.draft_id == Draft.id, Export.customer_id == Draft.customer_id).exists())
    exports = select(literal("export"), ranked.c.id, ranked.c.deleted_at if trash else ranked.c.created_at).join(
        Customer, Customer.id == ranked.c.customer_id
    ).where(*scope, ranked.c.rn == 1, ranked.c.deleted_at.is_not(None) if trash else ranked.c.deleted_at.is_(None), ~linked("_ledger_export_id", ranked.c.id),
            ~linked("_ledger_draft_id", ranked.c.draft_id))
    if keyword and keyword.strip():
        def matches(column):
            return column.icontains(keyword.strip(), autoescape=True)
        drafts = drafts.where(matches(Customer.name) | matches(Draft.doc_no))
        exports = exports.where(matches(Customer.name) | matches(ranked.c.doc_no) | matches(ranked.c.file_name))
    ledger = union_all(formal, drafts, exports).subquery()
    total = await session.scalar(select(func.count()).select_from(ledger))
    keys = (await session.execute(select(ledger.c.kind, ledger.c.key).order_by(
        ledger.c.stamp.desc(), ledger.c.kind, ledger.c.key.desc()
    ).offset((page-1)*size).limit(size))).all()
    rows = {}
    for kind, model in (("draft", Draft), ("export", Export)):
        ids = [key for tag, key in keys if tag == kind]
        if not ids:
            continue
        stmt = (select(model, Customer.name, CompanySubject.name, QuoteVersion.quote_id)
                .join(Customer, Customer.id == model.customer_id)
                .join(CompanySubject, CompanySubject.id == model.subject_id)
                .outerjoin(QuoteVersion, QuoteVersion.id == model.quote_version_id)
                .where(model.id.in_(ids), *scope))
        if kind == "export":
            stmt = stmt.outerjoin(Draft, and_(
                Draft.id == Export.draft_id, Draft.customer_id == Export.customer_id,
                Draft.deleted_at.is_(None),
            )).add_columns(Draft.id, Draft.updated_at, Draft.last_exported_at)
        else:
            stmt = stmt.add_columns(Draft.id, Draft.updated_at, Draft.last_exported_at)
        for row, name, subject, quote_id, draft_id, updated, last_export in (await session.execute(stmt)).all():
            exported = kind == "export"
            changed = bool(exported and updated and last_export and updated > last_export)
            rows[kind, row.id] = dict(
                id=-2*row.id-int(exported), doc_no=row.doc_no or "待编号", doc_type_label="销售合同",
                title=row.file_name if exported else f"{name} · 销售合同", customer_name=name,
                customer_id=row.customer_id, quote_version_id=row.quote_version_id, quote_id=quote_id,
                status=kind, status_label="待重新导出" if changed else "已导出" if exported else "草稿",
                deleted_at=row.deleted_at, created_at=row.created_at if exported else row.updated_at,
                preparation=dict(draft_id=draft_id, export_id=row.id if exported else None, subject=subject),
            )
    return keys, rows, total
