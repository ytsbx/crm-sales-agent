"""合同/月结协议接口：模板维护（管理）、生成/签署/作废与台账（销售/主管）。"""

import logging
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import write_audit
from app.core.data_scope import ensure_in_scope, scoped_owner_ids
from app.core.database import get_db
from app.core.deps import CurrentUser, client_ip, require_permission
from app.core.draft_visibility import ensure_draft_access
from app.core.errors import AppError, ErrorCode
from app.core.response import ok, page_data
from app.modules.contract import service as svc
from app.modules.contract.schema import (
    ContractDocxDraft,
    ContractOaStart,
    DocumentCreate,
    DocumentSign,
    DocumentVoid,
    MediaLinkCreate,
    TemplateFileCreate,
)
from app.modules.dingtalk import service as dingtalk_service
from app.modules.dingtalk.model import OaInstance

router = APIRouter(tags=["Contract"])


@router.post("/contract-documents/{doc_id}/oa-approval")
async def start_oa_contract_approval(
    doc_id: int,
    payload: ContractOaStart,
    request: Request,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    """发起自研 OA 合同审批；审批在 OA 完成，CRM 负责同步与回签。"""
    from app.modules.oa import service as oa_service

    prepared_template = None
    if payload.extra_fields or payload.expected_template_version is not None:
        from app.modules.oa.contract_form import active_template
        from app.modules.user.model import User

        draft = await svc.get_doc_or_404(session, doc_id)
        await _ensure_doc_in_scope(session, user, draft)
        if draft.status != "draft":
            raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "只有待签草稿合同可以发起审批", 422)
        account = await session.get(User, user.id)
        prepared_template = await active_template(account, actor=user)
    doc = await svc.get_doc_or_404(session, doc_id, for_update=True, protect_transfer=True)
    await _ensure_doc_in_scope(session, user, doc)
    if doc.status != "draft":
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "只有待签草稿合同可以发起审批", 422)
    row, message = await oa_service.start_contract_approval(
        session, user, doc,
        our_company=payload.our_company,
        counterparty_name=payload.counterparty_name,
        extra_fields=payload.extra_fields,
        prepared_template=prepared_template,
        expected_template_version=payload.expected_template_version,
    )
    await write_audit(
        session,
        operator_id=user.id,
        action="start_contract_oa",
        business_type="contract",
        business_id=doc.id,
        after={"oa_instance_id": row.id, "instance_id": row.instance_id, "status": row.status},
        ip=client_ip(request),
    )
    await session.commit()
    return ok(oa_service.serialize(row), message)


@router.post("/contract-documents/{doc_id}/oa-withdraw")
async def withdraw_contract_oa_approval(
    doc_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    """撤回仍在天初 OA 流转中的合同审批；已完成的审批不能从 CRM 撤回。"""
    from app.modules.dingtalk.model import OaInstance

    doc = await svc.get_doc_or_404(session, doc_id, for_update=True)
    await _ensure_doc_in_scope(session, user, doc)
    row = (
        await session.execute(
            select(OaInstance)
            .where(OaInstance.inquiry_id == doc.id, OaInstance.oa_type == "contract")
            .order_by(OaInstance.submit_round.desc())
            .limit(1)
            .with_for_update()
        )
    ).scalars().first()
    if row is None or not row.instance_id:
        raise AppError(ErrorCode.NOT_FOUND, "这份合同还没有可撤回的 OA 审批", 404)
    if row.status != "pending":
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, f"当前 OA 审批状态为「{row.status}」，不能撤回", 422)
    if getattr(row, "provider", "dingtalk") == "self_oa":
        from app.modules.oa import client as oa_client
        from app.modules.oa import service as oa_service
        from app.modules.user.model import User
        actor = await session.get(User, user.id)
        if not await oa_client.owns_approval(actor, row, actor=user):
            raise AppError(ErrorCode.FORBIDDEN, "请由该 OA 审批的发起人先撤回，确认后再作废合同", 403)
        row = await oa_service.withdraw_contract_row(session, row, "CRM 撤回合同审批")
        await _ensure_doc_in_scope(session, user, doc)
        await write_audit(
            session, operator_id=user.id, action="withdraw_contract_oa", business_type="contract",
            business_id=doc.id,
            after={"oa_instance_id": row.id, "instance_id": row.instance_id, "status": row.status},
            ip=client_ip(request),
        )
        await session.commit()
        return ok(oa_service.serialize(row), "已撤回 OA 合同审批")
    # 历史钉钉审批记录不再调外部；旧钉钉审批入口已于 2026-11-25 删除。
    raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "历史钉钉审批仅供查看，请核对原审批结果", 422)


@router.get("/contract-templates")
async def list_templates(
    user: CurrentUser = Depends(require_permission("order:view")),
    session: AsyncSession = Depends(get_db),
):
    return ok(await svc.list_templates(session))


@router.post("/contract-templates")
async def save_template_file(
    payload: TemplateFileCreate,
    request: Request,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    """资料库：保存一版标准合同/月结协议原文件（只存档，不参与系统生成）。

    系统模板生成已删除：这里不收正文，落库的模板 `enabled=False`，
    生成入口仍然只接受上传的合同原文件。
    """
    if payload.doc_type not in {"contract", "monthly"}:
        raise AppError(ErrorCode.PARAM_ERROR, "合同资料库只接受销售合同或月结协议", 422)
    template, file_row, created = await svc.create_file_template(
        session, payload=payload, user_id=user.id
    )
    if created:
        await write_audit(
            session,
            operator_id=user.id,
            action="create",
            business_type="contract_template",
            business_id=template.id,
            after={
                "doc_type": template.doc_type,
                "name": template.name,
                "version": template.version,
                "file_id": file_row.id,
            },
            ip=client_ip(request),
        )
        await session.commit()
    return ok(
        svc.serialize_template(template, file=file_row),
        "资料已保存" if created else "这份文件已经在资料库里，未重复建版本",
    )


@router.delete("/contract-templates/{template_id}")
async def delete_template(
    template_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    """把合同模板/月结协议移入回收站；不物理删除原文件。"""
    template = await svc.soft_delete_template(
        session,
        template_id,
        user_id=user.id,
        is_admin="admin" in user.roles,
        doc_types={"contract", "monthly"},
    )
    await write_audit(
        session,
        operator_id=user.id,
        action="delete",
        business_type="contract_template",
        business_id=template.id,
        after={
            "doc_type": template.doc_type,
            "name": template.name,
            "deleted_at": template.deleted_at.isoformat() if template.deleted_at else None,
        },
        ip=client_ip(request),
    )
    await session.commit()
    return ok(None, "已移入回收站")


@router.post("/contract-templates/{template_id}/restore")
async def restore_template(
    template_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    """从回收站恢复合同模板/月结协议。"""
    template = await svc.restore_template(
        session,
        template_id,
        user_id=user.id,
        is_admin="admin" in user.roles,
        doc_types={"contract", "monthly"},
    )
    await write_audit(
        session,
        operator_id=user.id,
        action="restore",
        business_type="contract_template",
        business_id=template.id,
        after={"doc_type": template.doc_type, "name": template.name},
        ip=client_ip(request),
    )
    await session.commit()
    return ok(svc.serialize_template(template), "资料已恢复")


@router.get("/contract-documents")
async def list_documents(
    customer_id: int | None = Query(None),
    status: str | None = Query(None),
    # 业务详情页用：订单/报价详情页只看"这一单相关的合同"，不拉整个台账
    order_id: int | None = Query(None),
    quote_id: int | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    user: CurrentUser = Depends(require_permission("order:view")),
    session: AsyncSession = Depends(get_db),
    include_preparation: bool = False,
):
    owner_ids = await scoped_owner_ids(session, user)
    items, total = await svc.list_documents(
        session,
        include_preparation=include_preparation is True and user.has("order:manage"),
        owner_ids=owner_ids,
        viewer_id=user.id,
        customer_id=customer_id,
        status=status,
        order_id=order_id,
        quote_id=quote_id,
        page=page,
        page_size=page_size,
    )
    return ok(page_data(items, total, page, page_size))


logger = logging.getLogger(__name__)


@router.post("/contract-documents")
async def generate_document(
    payload: DocumentCreate,
    request: Request,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    if payload.source_type != "customer_drafted" or not payload.original_file_id or payload.template_id is not None:
        raise AppError(ErrorCode.PARAM_ERROR, "系统模板生成已停用，请上传合同 Word 或 PDF 原文件", 422)
    if not (payload.title or "").strip():
        raise AppError(ErrorCode.PARAM_ERROR, "请填写合同名称", 422)
    if payload.parent_id is not None or payload.supersede_parent:
        raise AppError(ErrorCode.PARAM_ERROR, "请将补充或续签合同作为新合同原文件上传", 422)
    return await create_document_record(payload, request, user, session)


async def create_document_record(payload: DocumentCreate, request: Request, user: CurrentUser, session: AsyncSession):
    """创建与归档共用实现；历史模板仅供内部迁移和隔离回归夹具使用，不挂 HTTP 路由。"""
    from app.modules.customer import service as customer_service
    from app.modules.order.model import SalesOrder
    from app.modules.quote.model import Quote

    # 补充协议 / 续签是**管理动作**：勾了 supersede 会结束原协议的全部待办，
    # 并把 `_superseded_by` 写进**已签**文档——效果接近作废，而作废已经限定主管。
    # 不设这道门，业务员用"续签"就能绕过"已签作废要主管"这条约束（已确认口径）。
    if payload.parent_id is not None and not _is_manager(user):
        raise AppError(ErrorCode.FORBIDDEN, "补充协议 / 续签需要主管权限", 403)

    customer = await customer_service.get_visible_customer(session, user, payload.customer_id)
    from app.modules.customer.visibility import assert_customer_ready_for_business

    await assert_customer_ready_for_business(session, customer, action="签合同")
    if payload.order_id is not None:
        order = await session.get(SalesOrder, payload.order_id)
        if order is None:
            raise AppError(ErrorCode.NOT_FOUND, "订单不存在", 404)
        if order.customer_id != customer.id:
            raise AppError(ErrorCode.PARAM_ERROR, "所选订单不属于该客户", 422)
        await ensure_in_scope(session, user, owner_id=order.owner_id, label="订单")
    if payload.quote_id is not None:
        quote = await session.get(Quote, payload.quote_id)
        if quote is None:
            raise AppError(ErrorCode.NOT_FOUND, "报价单不存在", 404)
        if quote.customer_id != customer.id:
            raise AppError(ErrorCode.PARAM_ERROR, "所选报价不属于该客户", 422)
        if not await ensure_draft_access(session, Quote, quote.id, user.id):
            await ensure_in_scope(session, user, owner_id=quote.owner_id, label="报价单")
    if payload.order_id is not None and payload.quote_id is not None:
        if order.quote_id is not None and order.quote_id != quote.id:
            raise AppError(ErrorCode.PARAM_ERROR, "所选报价与订单不匹配", 422)
    if payload.ledger_export_id:
        await ensure_in_scope(session, user, owner_id=customer.owner_id, label="合同导出记录")
    if payload.original_file_id:
        from app.modules.contract.support import verify_original
        await verify_original(session, user, payload.original_file_id)
    from app.modules.file.service import lock_file_row
    attachment_ids = set()
    for key in ("additional_files", "contract_attachments"):
        value = payload.extra_fields.get(key, [])
        if not isinstance(value, list) or len(value) > 30 or any(type(item) is not int for item in value):
            raise AppError(ErrorCode.PARAM_ERROR, "合同附属文件选择无效，最多 30 个", 422)
        attachment_ids.update(value)
    for file_id in sorted(attachment_ids - {payload.original_file_id}):
        record = await lock_file_row(session, file_id)
        if record is None or record.uploaded_by != user.id:
            raise AppError(ErrorCode.FORBIDDEN, "无权使用该合同附属文件", 403)
    doc, replayed = await svc.generate_document(session, payload=payload, user_id=user.id)
    if replayed:
        # 重复请求（重试 / 连点两次）：既不建新单，也不再写一条审计 ——
        # 审计里出现两条「生成」会让人以为真生成了两份。
        return ok(
            svc.serialize_document(doc, customer_name=customer.name),
            "这份合同刚才已经生成过了，返回的是同一份",
        )
    from app.modules.file.model import BusinessFile
    session.add(BusinessFile(business_type="contract", business_id=doc.id,
                             file_id=payload.original_file_id, category="contract_original"))
    for file_id in sorted(attachment_ids - {payload.original_file_id}):
        session.add(BusinessFile(business_type="contract", business_id=doc.id,
                                 file_id=file_id, category="additional_files"))
    await write_audit(
        session,
        operator_id=user.id,
        action="upload",
        business_type="contract",
        business_id=doc.id,
        after={"doc_no": doc.doc_no, "customer_id": doc.customer_id,
               "order_id": doc.order_id, "quote_id": doc.quote_id,
               "quote_version_id": doc.quote_version_id,
               "contract_origin": payload.contract_origin},
        ip=client_ip(request),
    )
    await session.commit()

    result = svc.serialize_document(doc, customer_name=customer.name)
    return ok(result, "合同已上传，审批通过后将生成回签待办")


@router.get("/contract-documents/oa-field-options")
async def contract_oa_field_options(
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    """上传合同弹窗用的天初 OA 合同模板字段（只要定义，不需要合同 id）。

    读不到模板时返回空字段和原因，不挡上传：文件分类等字段可以在发起审批时再补。
    """
    from app.modules.oa import client as oa_client
    from app.modules.oa.contract_form import active_template, form_fields
    from app.modules.user.model import User

    account = await session.get(User, user.id)
    try:
        template = await active_template(account, actor=user)
    except AppError as exc:
        return ok({"fields": [], "message": exc.message})
    return ok({**oa_client.template_metadata(template), "fields": form_fields(template),
               "people": template.get("people", []),
               "defaults": {f["id"]: f["default"] for f in template["fields"] if "default" in f}})


@router.get("/contract-documents/{doc_id}")
async def get_document(
    doc_id: int,
    user: CurrentUser = Depends(require_permission("order:view")),
    session: AsyncSession = Depends(get_db),
):
    doc = await svc.get_doc_or_404(session, doc_id)
    await _ensure_doc_in_scope(session, user, doc)
    from app.modules.customer.model import Customer

    customer = await session.get(Customer, doc.customer_id)
    result = svc.serialize_document(doc, customer_name=customer.name if customer else None)
    # 关系链两头都给：往上是"基于哪一份"（补充协议 / 续签），往下是"被哪几份补充过"。
    # 父文档用普通 get 而不是 get_doc_or_404：父件被软删时不该让子件详情也打不开。
    if doc.parent_id:
        from app.modules.contract.model import ContractDocument

        parent = await session.get(ContractDocument, doc.parent_id)
        result["parent_doc_no"] = parent.doc_no if parent else None
    result["amendments"] = await svc.list_amendments(session, doc.id, viewer_id=user.id)
    # 签署原件清单：已签状态下前端要有"看签回来的那一份"的入口。
    # 不给的话，用户点「下载」拿到的是生成稿，却以为拿的是签署件。
    result["signed_files"] = await svc.list_signed_files(session, doc.id)
    # 签署回传的外部文件（视频在 NAS，CRM 只存链接）：详情页要能直接列出并打开。
    result["media_links"] = await svc.list_media_links(session, doc.id)
    # 列表接口用聚合给这个数；详情这里直接数明细，两个入口对同一份合同必须同值。
    result["media_link_count"] = len(result["media_links"])
    # **OA 行的活数据**（2026-10-16 加）：`filled_data._dingtalk_oa` 只是快照，
    # 里面没有行 id、也没有 `allowed_actions` —— 而"结果待人工核对"时的
    # 认领/重发/作废三个按钮**必须**按服务端给的动作清单渲染（前端自己判状态
    # 就是重复建实例的入口）。这里把最新一轮整行给出，口径与合同详情一致。
    latest_oa = (
        await session.execute(
            select(OaInstance)
            .where(OaInstance.inquiry_id == doc.id, OaInstance.oa_type == "contract")
            .order_by(OaInstance.submit_round.desc(), OaInstance.id.desc())
            .limit(1)
        )
    ).scalars().first()
    if latest_oa is not None:
        result["dingtalk_oa_row"] = dingtalk_service.serialize(latest_oa)
    if result.get("dingtalk_oa"):
        from app.modules.contract.support import named_history
        result["dingtalk_oa"] = await named_history(session, result["dingtalk_oa"])
    return ok(result)


@router.post("/contract-documents/{doc_id}/sign")
async def sign_document(
    doc_id: int,
    payload: DocumentSign,
    request: Request,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    doc = await svc.get_doc_or_404(session, doc_id, for_update=True, protect_transfer=True)
    await _ensure_doc_in_scope(session, user, doc)
    from app.modules.file.access import can_access_file

    if not await can_access_file(session, user, payload.file_id):
        raise AppError(ErrorCode.DATA_SCOPE_DENIED, "无权将该文件登记为此合同的签署件", 403)
    before_status = doc.status
    # B07-15/B07-03：签署审计要能回答"签的是哪一版、多少钱、走的哪条 OA"。
    # 金额统一读合同冻结快照；老合同才回退实时，且回退顺序也统一为报价版本优先。
    from app.modules.oa import service as oa_service
    from app.modules.contract.amounts import contract_amount

    sign_amount = await contract_amount(session, doc)
    sign_oa = await oa_service.latest_contract_row(session, doc.id)
    await svc.sign_document(
        session, doc, file_id=payload.file_id, note=payload.note, reuse_reason=payload.reuse_reason,
    )
    # 接入客户时间线与通知（审查第 9 条）：审计回答"谁动了这个接口"，
    # 客户时间线回答"这个客户身上发生了什么"——两者用途不同，只写审计不够。
    # 复用打样/订单在用的同一套机制（写客户留痕 + 排主管通知），不另起一套。
    await _record_contract_event(
        session,
        doc,
        user=user,
        action="sign",
        title="合同已签署",
        content=f"合同 {doc.doc_no}（{doc.title}）已登记签署",
    )
    await write_audit(
        session,
        operator_id=user.id,
        action="sign",
        business_type="contract",
        business_id=doc.id,
        before={"status": before_status},
        after={
            "doc_no": doc.doc_no, "file_id": payload.file_id,
            "amount": sign_amount, "quote_version_id": doc.quote_version_id,
            "oa_instance_id": sign_oa.id if sign_oa else None,
            **({"reuse_reason": doc.filled_data["_signed_file_reuse_reason"]}
               if (doc.filled_data or {}).get("_signed_file_reuse_reason") else {}),
        },
        ip=client_ip(request),
    )
    await session.commit()
    return ok(svc.serialize_document(doc), "已登记签署")


@router.get("/contract-documents/{doc_id}/media-links")
async def list_media_links(
    doc_id: int,
    user: CurrentUser = Depends(require_permission("order:view")),
    session: AsyncSession = Depends(get_db),
):
    doc = await svc.get_doc_or_404(session, doc_id)
    await _ensure_doc_in_scope(session, user, doc)
    return ok(await svc.list_media_links(session, doc.id))


@router.post("/contract-documents/{doc_id}/media-links")
async def add_media_link(
    doc_id: int,
    payload: MediaLinkCreate,
    request: Request,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    """登记签署回传的视频链接（文件在 NAS/网盘，CRM 只存位置）。"""
    doc = await svc.get_doc_or_404(session, doc_id)
    await _ensure_doc_in_scope(session, user, doc)
    row = await svc.add_media_link(session, doc.id, payload, user.id)
    await write_audit(
        session, operator_id=user.id, action="add_media_link", business_type="contract",
        business_id=doc.id, after={"title": payload.title, "url": payload.url},
        ip=client_ip(request),
    )
    await session.commit()
    return ok(row)


@router.delete("/contract-media-links/{link_id}")
async def delete_media_link(
    link_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    from app.modules.contract.model import ContractMediaLink

    row = await session.get(ContractMediaLink, link_id)
    if row is None or row.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "这条链接不存在", 404)
    doc = await svc.get_doc_or_404(session, row.document_id)
    await _ensure_doc_in_scope(session, user, doc)
    await svc.delete_media_link(session, link_id)
    await write_audit(
        session, operator_id=user.id, action="delete_media_link", business_type="contract",
        business_id=doc.id, before={"title": row.title, "url": row.url},
        ip=client_ip(request),
    )
    await session.commit()
    return ok({"id": link_id})


@router.get("/contract-documents/{doc_id}/download")
async def download_document(
    doc_id: int,
    user: CurrentUser = Depends(require_permission("order:view")),
    session: AsyncSession = Depends(get_db),
):
    """下载合同原件：只返回上传的那份 Word/PDF，不再现场渲染模板稿。

    这是**合同原文件**，不是签署件：签回来的扫描件在详情接口的 `signed_files` 里。
    """
    from fastapi import Response
    from urllib.parse import quote

    from app.modules.contract.support import verified_content
    from app.modules.file.model import FileRecord

    doc = await svc.get_doc_or_404(session, doc_id)
    await _ensure_doc_in_scope(session, user, doc)
    original_id = (doc.filled_data or {}).get("_original_file_id")
    if not original_id:
        raise AppError(
            ErrorCode.NOT_FOUND,
            "这份合同还没有上传原件，请先上传合同 Word 或 PDF",
            410,
        )

    record = await session.get(FileRecord, int(original_id))
    content = verified_content(record)
    await write_audit(
        session,
        operator_id=user.id,
        action="download",
        business_type="contract",
        business_id=doc.id,
        after={"doc_no": doc.doc_no, "source": "customer_original", "file_id": original_id},
    )
    await session.commit()
    return Response(
        content=content,
        media_type=record.mime_type or "application/octet-stream",
        headers={
            # `filename*` 走 RFC 5987 编码：中文文件名直接塞进 `filename=` 会乱码
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(record.file_name)}",
            "X-Contract-Source": "customer_original",
        },
    )


@router.post("/contract-documents/{doc_id}/void")
async def void_document(
    doc_id: int,
    payload: DocumentVoid,
    request: Request,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    doc = await svc.get_doc_or_404(session, doc_id, for_update=True)
    await _ensure_doc_in_scope(session, user, doc)
    # 已签合同的作废要主管点头（业务方 2026-10-05 定）：未签草稿业务员自己处理，
    # 但「已签」是台账上的既成事实，不该随手被改掉。
    if doc.status == "signed" and not _is_manager(user):
        raise AppError(
            ErrorCode.FORBIDDEN,
            "已签署的合同要作废，需要主管权限；未签草稿你自己处理即可",
            403,
        )
    from app.modules.contract.support import withdraw_before_void
    await withdraw_before_void(session, user, doc)
    doc = await svc.get_doc_or_404(session, doc_id)
    await _ensure_doc_in_scope(session, user, doc)
    if doc.status == "signed" and not _is_manager(user):
        raise AppError(ErrorCode.FORBIDDEN, "已签署的合同要作废，需要主管权限", 403)
    before_status = doc.status
    cancelled = await svc.void_document(session, doc, reason=payload.reason)
    await _record_contract_event(
        session,
        doc,
        user=user,
        action="void",
        title="合同已作废",
        content=(
            f"合同 {doc.doc_no}（{doc.title}）已作废，原因：{payload.reason}"
            + (f"；同时结束了 {cancelled} 条在办的到期待办" if cancelled else "")
        ),
    )
    await write_audit(
        session,
        operator_id=user.id,
        action="void",
        business_type="contract",
        business_id=doc.id,
        before={"status": before_status},
        after={"doc_no": doc.doc_no, "reason": payload.reason},
        ip=client_ip(request),
    )
    await session.commit()
    return ok(svc.serialize_document(doc), "文档已作废")


@router.delete("/contract-documents/{doc_id}")
async def delete_document(doc_id: int, request: Request, user: CurrentUser = Depends(require_permission("order:manage")), session: AsyncSession = Depends(get_db)):
    doc = await svc.get_doc_or_404(session, doc_id, for_update=True)
    await _ensure_doc_in_scope(session, user, doc)
    if doc.status == "signed":
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "已签署合同不能删除，请使用作废流程", 422)
    from app.modules.oa.service import latest_contract_row

    approval = await latest_contract_row(session, doc.id)
    if approval is not None and approval.status in ("pending", "submitting", "needs_review"):
        message = (
            "合同审批正在进行，请先撤回审批并确认结果，再删除合同"
            if approval.status == "pending" else
            "合同审批状态尚未确认，请先核对审批进度，再删除合同"
        )
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, message, 409)
    doc.deleted_at = datetime.now(UTC)
    # 合同回签待办的生命周期跟随文档：文档进回收站后，继续显示“去登记回签”
    # 会把用户带到一个不可见的对象，形成任务数与文档数不一致。
    from app.modules.task.model import Task
    await session.execute(
        update(Task)
        .where(
            Task.source_business_type == "contract",
            Task.source_business_id == doc.id,
            Task.source_key == f"contract:signed-upload:{doc.id}",
            Task.status.in_(("pending", "doing")),
        )
        .values(
            status="cancelled",
            completed_at=datetime.now(UTC),
            completion_note="合同已移入回收站，待办自动取消",
        )
    )
    await write_audit(session, operator_id=user.id, action="delete", business_type="contract", business_id=doc.id,
                      after={"doc_no": doc.doc_no, "status": doc.status}, ip=client_ip(request))
    await session.commit()
    return ok(None, "合同已移入回收站")


@router.post("/contract-documents/{doc_id}/restore")
async def restore_document(doc_id: int, request: Request, user: CurrentUser = Depends(require_permission("order:manage")), session: AsyncSession = Depends(get_db)):
    from app.modules.contract.model import ContractDocument
    from app.modules.customer.model import Customer
    doc = (await session.execute(select(ContractDocument).where(ContractDocument.id == doc_id).with_for_update())).scalar_one_or_none()
    if doc is None:
        raise AppError(ErrorCode.NOT_FOUND, "合同不存在", 404)
    await _ensure_doc_in_scope(session, user, doc)
    customer = await session.get(Customer, doc.customer_id)
    if customer is None or customer.deleted_at is not None:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "请先恢复该合同所属客户", 422)
    if doc.deleted_at is not None:
        doc.deleted_at = None
        # 只恢复由“删除合同”自动取消的待办；人工取消或已完成的任务不能被恢复。
        from app.modules.task.model import Task
        await session.execute(
            update(Task)
            .where(
                Task.source_business_type == "contract",
                Task.source_business_id == doc.id,
                Task.source_key == f"contract:signed-upload:{doc.id}",
                Task.status == "cancelled",
                Task.completion_note == "合同已移入回收站，待办自动取消",
            )
            .values(status="pending", completed_at=None, completion_note=None)
        )
        await write_audit(session, operator_id=user.id, action="restore", business_type="contract", business_id=doc.id,
                          after={"doc_no": doc.doc_no}, ip=client_ip(request))
        await session.commit()
    return ok(None, "合同已恢复")


#: 主管口径：与新品洞察 / 案例库评审共用同一套判断（见 product_insight/router.py）。
#: 项目里已经有两份同样的常量，这里是第三份——抽成共享常量要动那两个模块，
#: 不属这一批的范围，先就地写清楚出处，别让它悄悄漂移。
_REVIEWER_ROLES = ("sales_manager", "admin")


def _is_manager(user) -> bool:
    """主管或管理员。用于"已签合同作废"这类需要管理动作的场合。"""
    return any(role in _REVIEWER_ROLES for role in user.roles) or user.has("settings:manage")


async def _record_contract_event(
    session: AsyncSession,
    doc,
    *,
    user,
    action: str,
    title: str,
    content: str,
) -> None:
    """把合同上的一次真实动作写进**客户时间线**并推主管通知。

    审计回答"谁动了这个接口"，客户时间线回答"这个客户身上发生了什么"——
    两者用途不同，只写审计是不够的（审查第 9 条）。

    复用订单/打样在用的那一套（`record_and_notify`），不另起一套事件机制；
    幂等键按「动作:文档id」确定性生成，重放/重试命中同一条——
    客户时间线只留一条、主管只收一次。

    注意：**只有真实业务动作才走这里**。生成草稿不记——草稿不代表签约
    （审查原话："草稿生成不能记成已经签约"）。
    """
    from app.modules.followup import service as followup_service

    await followup_service.record_and_notify(
        session,
        customer_id=doc.customer_id,
        owner_id=None,
        title=title,
        content=content,
        # ⚠️ **必须传 `customer`，不能传 `contract`**（2026-10-14 审查修）。
        #
        # 这两个值会被 `record_and_notify` 原样当成通知的 `source_type/source_id`，
        # 而通知侧靠 `source_type` 做两件事：
        #   ① `notification/service.py` 的 `models` 字典里取来源对象 —— 里面只有
        #      customer/lead/opportunity/quote/order/sample，**没有 contract**
        #      → `source=None` → 每个收件人都被 `continue`，`count=0`，
        #      而事件仍被标 `notification_processed_at`；
        #   ② 收件人权限判据 `viewer.has(f"{source_type}:view")` —— 全仓**没有
        #      `contract:view` 这个权限码**（合同用的是 order:view / order:manage），
        #      所以把 contract 加进字典也照样全被刷掉。
        #
        # 后果：合同签署/作废/续签的"推业务主管"**完全失效且无声无息** ——
        # 业务留痕已先写入，客户时间线看着一切正常，也不会进
        # `delivery_failure_summary` 的 business_pending。
        #
        # 走 `customer` 这条已有通路是对的：客户一定存在、`customer:view` 是真实权限、
        # 数据范围判据（含公海 `owner_id IS NULL`）自动生效，且通知中心可见性与
        # 生成侧共用同一份 `process_notification_filter`。
        # `event_key` 仍用 `contract:{action}:{doc.id}`，幂等不受影响。
        #
        # 注意：本文件另外 5 处 `business_type="contract"` 是 `write_audit` 的参数，
        # 那是**审计**的 business_type（按 doc.id 记流水），语义正确，**不要一起改**。
        business_type="customer",
        business_id=doc.customer_id,
        operator_id=user.id,
        event_key=f"contract:{action}:{doc.id}",
    )


async def _ensure_doc_in_scope(session: AsyncSession, user, doc) -> None:
    """详情/生成稿/签署附件**共用**的归属判据（第三批审查 P2，2026-10-12）。

    规则只留一份，落在 `contract/visibility.py`：客户当前负责人 → 订单负责人
    → 创建人。抽出来的原因：附件走的是通用文件入口，那边原来只认客户当前
    负责人，于是"客户进公海、负责人清空"时详情能看、原件下不了。
    """
    from app.modules.contract.model import ContractDocument
    from app.modules.contract.visibility import contract_scope_owner_id

    if await ensure_draft_access(session, ContractDocument, doc.id, user.id):
        return
    owner_id = await contract_scope_owner_id(session, doc)
    await ensure_in_scope(session, user, owner_id=owner_id, label="合同文档")


@router.get("/contract-documents/{doc_id}/oa-form")
async def contract_oa_form(doc_id: int,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db)):
    from app.modules.oa.contract_form import submission_form
    doc = await svc.get_doc_or_404(session, doc_id)
    await _ensure_doc_in_scope(session, user, doc)
    return ok(await submission_form(session, user, doc))


# ===== 合同 Word 导出（2026-12-05） =====
#
# 只做"预览/导出"：**不落台账、不占合同号**。台账仍走原来的上传原件流程，
# 因为草稿一旦进台账，就得回答"作废走哪条路、快照存哪一版"——那是另一件事，
# 先把"填完就能出 Word"这条链跑通。
#
# 缺字段时不返回半成品：把缺的中文名一次性列给前端（`missing`），
# 业务员照着补，比收到一份印着 {{甲方名称}} 的合同再回头改强。

async def _apply_draft(payload: ContractDocxDraft, session: AsyncSession) -> ContractDocxDraft:
    """打开草稿再出合同时，用草稿里存的值补上请求体没带的项。

    请求体优先：业务员这次改过的值不能被旧草稿盖回去。
    只补标量（编号/日期/报价版本）和 fields；
    明细不在这里补——它要么按 `quote_version_id` 从报价快照带，
    要么由前端把改过的行整单传上来，避免这里再转一次类型。
    """
    if not payload.draft_id:
        return payload

    from app.modules.contract.model import ContractDraft

    draft = await session.get(ContractDraft, payload.draft_id, with_for_update=True)
    if draft is None or draft.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "草稿不存在或已删除", 404)
    if draft.customer_id != payload.customer_id:
        raise AppError(ErrorCode.PARAM_ERROR, "草稿和客户对不上，请重新打开草稿", 422)

    patch: dict = {}
    if not payload.fields:
        patch["fields"] = draft.fields or {}
    if payload.quote_version_id is None:
        patch["quote_version_id"] = draft.quote_version_id
    if not payload.doc_no:
        patch["doc_no"] = draft.doc_no
    if payload.sign_date is None:
        patch["sign_date"] = draft.sign_date
    return payload.model_copy(update=patch) if patch else payload


async def _prepare_docx(
    payload: ContractDocxDraft,
    user: CurrentUser,
    session: AsyncSession,
) -> tuple[dict, list[dict], list[str], dict[str, str]]:
    """把一次导出要的数据备齐；预览和导出共用，避免两条路算出不同金额。"""
    from datetime import date as _date

    from app.modules.company.model import CompanySubject
    from app.modules.contract.docx_service import build_context
    from app.modules.customer.model import Customer
    from app.modules.quote.model import QuoteItem

    customer = await session.get(Customer, payload.customer_id)
    if customer is None:
        raise AppError(ErrorCode.NOT_FOUND, "客户不存在", 404)
    await ensure_in_scope(session, user, owner_id=customer.owner_id, label="客户")

    subject = await session.get(CompanySubject, payload.subject_id)
    if subject is None:
        raise AppError(ErrorCode.NOT_FOUND, "签约主体不存在", 404)

    # 明细来源：显式传了 items 就用它（业务员可能改过价），否则按报价版本快照带。
    raw_items: list[dict] = []
    if payload.items:
        raw_items = [item.model_dump() for item in payload.items]
    elif payload.quote_version_id:
        rows = (
            await session.execute(
                select(QuoteItem)
                .where(QuoteItem.quote_version_id == payload.quote_version_id)
                .order_by(QuoteItem.id)
            )
        ).scalars().all()
        if not rows:
            raise AppError(ErrorCode.PARAM_ERROR, "这张报价版本没有明细，无法带出合同货物", 422)
        raw_items = [
            {
                "产品名称": row.sku_name_snapshot or "定制件",
                "产品编码": row.sku_code_snapshot,
                "规格型号": row.spec_snapshot,
                "不含税单价": str(row.quoted_price or 0),
                "数量": str(row.quantity or 0),
                "产品备注": "",
            }
            for row in rows
        ]
    if not raw_items:
        raise AppError(ErrorCode.REQUIRED_FIELD_MISSING, "至少要有一条产品明细", 422)

    fields = dict(payload.fields)
    if payload.quote_version_id:
        from app.modules.quote.service import get_visible_version
        version = await get_visible_version(session, user, payload.quote_version_id)
        from app.modules.quote.model import Quote
        quote = await session.get(Quote, version.quote_id)
        if quote.customer_id != payload.customer_id:
            raise AppError(ErrorCode.PARAM_ERROR, '合同客户与所选报价不一致', 422)
        if version.currency != 'CNY':
            raise AppError(ErrorCode.PARAM_ERROR, '仅支持人民币报价', 422)
        if version.invoice_type is not None:
            if version.price_includes_tax:
                from app.core.money import line_amount
                from app.modules.quote.tax import goods_tax, net_unit_price
                if not payload.items:
                    for item in raw_items:
                        item['不含税单价'] = str(net_unit_price(Decimal(item['不含税单价']), version.invoice_tax_rate))
                net = sum((line_amount(Decimal(item['数量']), Decimal(item['不含税单价']))
                           for item in raw_items), Decimal(0))
                if net + goods_tax(net, version.invoice_tax_rate) != version.subtotal_amount:
                    raise AppError(ErrorCode.PARAM_ERROR, '合同明细换算后的含税货款与报价不一致，请核对单价和数量', 422)
            fields['税点'] = format(version.invoice_tax_rate or Decimal(0), 'f')
            fields['开票类型'] = version.invoice_type

    return build_context(
        doc_no=(payload.doc_no or "").strip() or "待编号",
        sign_date=payload.sign_date or _date.today(),
        # 客户档案有的就带出来（2026-12-07 改）：
        # 原来只带名称，理由是"税号 87 家全空、带空值像已经填好"。
        # 现在改成"有值就带、空着在核对页标「待填」"—— 地址 59 家其实有，
        # 一律让人重打一遍才是浪费；空的那几家照样看得见是空的。
        customer={
            "name": customer.name,
            "tax_no": customer.tax_no,
            "legal_person": customer.legal_person,
            "address": customer.address,
        },
        subject={
            "name": subject.name,
            "credit_code": subject.credit_code,
            "legal_person": subject.legal_person,
            "phone": subject.phone,
            "address": subject.address,
        },
        raw_items=raw_items,
        fields=fields,
    )


@router.post("/contracts/docx/preview")
async def preview_contract_docx(
    payload: ContractDocxDraft,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    """导出前看一眼：每个变量填了什么、是谁填的、还缺什么。

    前端拿这个渲染"核对清单"，业务员确认后再调 `/contracts/docx` 出文件。
    """
    payload = await _apply_draft(payload, session)
    context, items, missing, sources = await _prepare_docx(payload, user, session)
    return ok(
        {
            "values": context,
            "sources": sources,
            "items": items,
            "missing": missing,
        }
    )


@router.post("/contracts/docx")
async def export_contract_docx(
    payload: ContractDocxDraft,
    request: Request,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    from urllib.parse import quote as _quote

    from fastapi.responses import Response

    from app.core.config import settings
    from app.modules.contract.docx_render import render_contract
    from app.modules.contract.model import ContractDraft, ContractExport
    from app.modules.file import storage
    from app.modules.file.model import FileRecord

    payload = await _apply_draft(payload, session)
    # 兜底：没存过草稿、请求里也没号（例如直接点导出），这里现取一个。
    # 取号和插入在同一个事务，导出失败会一起回滚，不会白占一个号。
    allocated_doc_no = ""
    if not (payload.doc_no or "").strip():
        allocated_doc_no = await _next_contract_no(session)
        payload = payload.model_copy(update={"doc_no": allocated_doc_no})
    context, items, missing, _sources = await _prepare_docx(payload, user, session)
    if missing:
        raise AppError(
            ErrorCode.REQUIRED_FIELD_MISSING,
            "还缺这些必填项：" + "、".join(missing),
            422,
        )

    blob, leftover, hints = render_contract(context, items)
    if leftover:
        raise AppError(
            ErrorCode.PARAM_ERROR,
            "模板里还有没填的地方：" + "、".join(leftover),
            422,
        )

    filename = f"{(payload.doc_no or context['合同编号'])}-{context['甲方名称']}.docx"

    # 归一化金额：context 里是给合同看的千分位字符串（"13,500.00"），
    # 入库要 Numeric 才比得了大小、算得了合计。
    try:
        total_with_tax = Decimal(context.get("合同总价", "0").replace(",", ""))
    except (InvalidOperation, ValueError):
        total_with_tax = None

    # 留底（2026-12-06）：字节先落盘，再登记文件 + 导出行，**同一次提交**。
    # 顺序不能反：先登记后写盘的话，事务提交了文件却可能没写成功，
    # 列表里就会出现一条点开 404 的记录。
    object_key, size, checksum = await storage.save_bytes(blob, ".docx")
    try:
        file_row = FileRecord(
            storage_provider=settings.storage_provider,
            object_key=object_key,
            file_name=filename,
            mime_type=(
                "application/vnd.openxmlformats-officedocument"
                ".wordprocessingml.document"
            ),
            size=size,
            checksum=checksum,
            uploaded_by=user.id,
        )
        session.add(file_row)
        await session.flush()
        session.add(
            ContractExport(
                customer_id=payload.customer_id,
                subject_id=payload.subject_id,
                draft_id=payload.draft_id,
                quote_version_id=payload.quote_version_id,
                doc_no=(payload.doc_no or "").strip() or None,
                sign_date=payload.sign_date,
                file_id=file_row.id,
                file_name=filename,
                total_with_tax=total_with_tax,
                item_count=len(items),
                pending_red_hints=hints,
                created_by=user.id,
                created_at=datetime.now(UTC),
            )
        )
        # 出过文件就在草稿上打个时间戳：列表页据此区分"存了没导"和"导过了"。
        if payload.draft_id:
            draft = await session.get(ContractDraft, payload.draft_id)
            if draft is not None and draft.deleted_at is None:
                # 这次现取的号要落到草稿上，否则下次打开草稿又没号，会再发一个新号
                if not draft.doc_no:
                    draft.doc_no = payload.doc_no
                draft.last_exported_at = draft.updated_at = datetime.now(UTC)
        # 回写客户档案要业务员勾选（2026-12-07）：合同上的送达地址不一定是
        # 客户注册地址，让他自己决定要不要存回，别默认替人做主。
        backfilled = (
            await _backfill_customer_invoice(session, payload, user.id)
            if payload.save_customer_info
            else {}
        )
        subject_filled = (
            await _backfill_subject_info(session, payload, user.id)
            if payload.save_subject_info
            else {}
        )
        await session.commit()
    except BaseException:
        # 没能提交的这份文件不能留在盘上变成孤儿；但**先查库再删**——
        # commit 抛异常不等于没提交（提交成功、回执丢了同样抛），
        # 那时库里有记录、盘上却没文件，比留个孤儿更糟。
        await _discard_uncommitted_export(session, object_key)
        raise

    return Response(
        content=blob,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{_quote(filename)}",
            # 提示前端：还有几处红字要在 Word 里人工确认（不阻断导出）。
            "X-Contract-Hints": str(hints),
            # 这次顺手补进客户档案几项开票信息（0 = 档案本来就齐，或本次没填）
            "X-Backfilled": str(len(backfilled)),
            # 这次顺手补进签约主体档案几项（法人/电话/地址），同样只补空
            "X-Subject-Backfilled": str(len(subject_filled)),
        },
    )


#: 合同上的客户开票信息 → 客户档案字段。
#: 2026-12-07 加了法定代表人：客户表新增 legal_person 列，这一项才能存回去。
CUSTOMER_INVOICE_FIELDS = (
    ("tax_no", "甲方信用代码"),
    ("legal_person", "甲方法定代表人"),
    ("address", "甲方联系地址"),
)


async def _backfill_customer_invoice(session, payload, user_id: int) -> dict[str, str]:
    """把这次合同上填的客户开票信息补进客户档案，**只补空、不覆盖**。

    用户 2026-12-07 口径："只补空，不覆盖"。

    为什么用条件 UPDATE 而不是"读出来判断再赋值"：
    两个业务员同时给同一客户出合同时，读改写会让后写的那份盖掉前一份；
    把"字段为空"写进 WHERE，就由数据库保证只有第一个落地的生效，
    第二个的 rowcount 是 0，什么都不改。

    为什么只在导出时回写、存草稿时不写：
    草稿是"填到一半"的东西，业务员可能填错又改；只有导出这一步代表
    "这份开票信息要拿去对外用了"，这时候落进档案才可信。
    """
    from sqlalchemy import or_, update

    from app.core.audit import write_audit
    from app.modules.customer.model import Customer

    filled: dict[str, str] = {}
    for column, key in CUSTOMER_INVOICE_FIELDS:
        value = (payload.fields.get(key) or "").strip()
        if not value:
            continue
        target = getattr(Customer, column)
        result = await session.execute(
            update(Customer)
            .where(
                Customer.id == payload.customer_id,
                or_(target.is_(None), target == ""),
            )
            .values({column: value})
        )
        if result.rowcount:
            filled[column] = value

    if filled:
        await write_audit(
            session,
            operator_id=user_id,
            action="update",
            business_type="customer",
            business_id=payload.customer_id,
            after={
                "reason": "合同导出时补齐客户开票信息（只补空，不覆盖已有值）",
                "fields": filled,
            },
        )
    return filled


#: 合同上现填的乙方信息 → 签约主体档案字段。只放主体表真有的三列。
SUBJECT_INFO_FIELDS = (
    ("legal_person", "乙方法定代表人"),
    ("phone", "乙方电话"),
    ("address", "乙方地址"),
)


async def _backfill_subject_info(session, payload, user_id: int) -> dict[str, str]:
    """把合同上现填的乙方三项补进签约主体档案，**只补空、不覆盖**。

    为什么不干脆拦住"先去设置页补"：31 家主体里只有天初一家有法人/电话/地址，
    其余 30 家一拦就没法开单。让他现填、填完存回，用一家补一家（2026-12-07 口径）。

    这里同样用条件 UPDATE 而不是读改写：两个业务员同时用同一家主体出合同时，
    "字段为空"由数据库保证只有第一个落地的生效，第二个 rowcount 是 0。
    """
    from sqlalchemy import or_, update

    from app.core.audit import write_audit
    from app.modules.company.model import CompanySubject

    filled: dict[str, str] = {}
    for column, key in SUBJECT_INFO_FIELDS:
        value = (payload.fields.get(key) or "").strip()
        if not value:
            continue
        target = getattr(CompanySubject, column)
        result = await session.execute(
            update(CompanySubject)
            .where(
                CompanySubject.id == payload.subject_id,
                or_(target.is_(None), target == ""),
            )
            .values({column: value, "updated_at": datetime.now(UTC)})
        )
        if result.rowcount:
            filled[column] = value

    if filled:
        await write_audit(
            session,
            operator_id=user_id,
            action="update",
            business_type="company_subject",
            business_id=payload.subject_id,
            after={
                "reason": "合同导出时补齐签约主体信息（只补空，不覆盖已有值）",
                "fields": filled,
            },
        )
    return filled


async def _next_contract_no(session) -> str:
    """合同编号：`CT` + 日期 + 4 位流水（如 CT202612070001），系统自己取。

    为什么不能只调 `numbering.generate_for`：老台账（ContractDocument）和新草稿
    （ContractDraft）共用 `contract` 号段，而 generate_for 的"占用探测"只认一张表。
    只查草稿的话，会发出一个台账已经用掉的号，老台账那条唯一约束就会炸。

    所以这里自己拼：探测两张表都算占用，播种取两边的最大流水。
    计数器本身仍是 `number_sequences` 那一行，行锁保证并发下不会发重号。
    """
    from sqlalchemy import select

    from app.modules.contract.model import ContractDocument, ContractDraft
    from app.modules.settings import numbering
    from app.core.timebase import now_business

    rule = await numbering.get_rule(session, "contract")

    async def taken(_rule, candidate: str) -> bool:
        for model in (ContractDocument, ContractDraft):
            row = (
                await session.execute(
                    select(model.id).where(model.doc_no == candidate).limit(1)
                )
            ).first()
            if row is not None:
                return True
        return False

    moment = now_business()
    seeds = [
        await numbering.period_max_number(
            session, model=model, column=model.doc_no, rule=rule, now=moment
        )
        for model in (ContractDocument, ContractDraft)
    ]
    number = await numbering.next_number(
        session, "contract", now=moment, taken=taken, seed_from=max(seeds, default=0)
    )
    numbering.validate_number_length(number, ContractDraft.doc_no.type.length)
    return number


async def _discard_uncommitted_export(session: AsyncSession, object_key: str) -> None:
    """本次落盘但没能提交的导出文件：确认库里确实没有登记才删。

    与 `file/service.discard_unregistered_upload` 同一条纪律：
    只按本次 object_key 精确删，删之前先查 `files`——查得到说明事务其实提交了，
    这份文件正被某条导出行引用，删掉就是"记录在、文件没了"。
    """
    from app.modules.file import storage
    from app.modules.file.model import FileRecord

    try:
        await session.rollback()
        registered = (
            await session.execute(
                select(FileRecord.id).where(FileRecord.object_key == object_key)
            )
        ).first()
        await session.rollback()
        if registered is None:
            storage.delete_object(object_key)
    except Exception:  # noqa: BLE001 —— 清理失败不能盖掉真正的上报错
        logger.warning("导出留底失败，且临时文件清理失败：%s", object_key, exc_info=True)


def _export_brief(row, customer_name=None, subject_name=None, creator_name=None) -> dict:
    """导出行对外形状：日期/金额一律转字符串，前端不再处理时区与小数位。"""
    return {
        "id": row.id,
        "customer_id": row.customer_id,
        "customer_name": customer_name,
        "subject_id": row.subject_id,
        "subject_name": subject_name,
        "draft_id": row.draft_id,
        "quote_version_id": row.quote_version_id,
        "doc_no": row.doc_no or "待编号",
        "sign_date": row.sign_date.isoformat() if row.sign_date else None,
        "file_name": row.file_name,
        "total_with_tax": f"{row.total_with_tax:.2f}" if row.total_with_tax is not None else None,
        "item_count": row.item_count,
        "pending_red_hints": row.pending_red_hints,
        "created_by": row.created_by,
        "creator_name": creator_name,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


@router.get("/contracts/docx/exports")
async def list_contract_exports(
    customer_id: int | None = Query(None),
    draft_id: int | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    user: CurrentUser = Depends(require_permission("order:view")),
    session: AsyncSession = Depends(get_db),
):
    """系统出过哪些 Word：按客户/草稿翻，找得回上个月那份。

    只读历史，不代表客户收到、也不代表签了——签没签看合同台账。
    """
    from sqlalchemy import func as _func

    from app.modules.company.model import CompanySubject
    from app.modules.contract.model import ContractExport
    from app.modules.customer.model import Customer
    from app.modules.user.model import User

    owner_ids = await scoped_owner_ids(session, user)
    stmt = (
        select(ContractExport, Customer.name, CompanySubject.name, User.name)
        .join(Customer, Customer.id == ContractExport.customer_id)
        .join(CompanySubject, CompanySubject.id == ContractExport.subject_id)
        .outerjoin(User, User.id == ContractExport.created_by)
        .where(ContractExport.deleted_at.is_(None))
        .where(Customer.deleted_at.is_(None))
    )
    if owner_ids is not None:
        stmt = stmt.where(Customer.owner_id.in_(owner_ids))
    if customer_id:
        stmt = stmt.where(ContractExport.customer_id == customer_id)
    if draft_id:
        stmt = stmt.where(ContractExport.draft_id == draft_id)

    total = (
        await session.execute(select(_func.count()).select_from(stmt.subquery()))
    ).scalar_one()
    rows = (
        await session.execute(
            stmt.order_by(ContractExport.created_at.desc(), ContractExport.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all()
    return ok(
        page_data(
            [
                _export_brief(row, customer_name=cname, subject_name=sname, creator_name=uname)
                for row, cname, sname, uname in rows
            ],
            total,
            page,
            page_size,
        )
    )


@router.get("/contracts/docx/exports/{export_id}/download")
async def download_contract_export(
    export_id: int,
    user: CurrentUser = Depends(require_permission("order:view")),
    session: AsyncSession = Depends(get_db),
):
    """按留底记录下载当初那份字节。

    不重新渲染：重新渲染等于"再算一遍"，渲染器或模板一升级，
    同一份合同的字节就变了，和当初发给客户的对不上。
    """
    from urllib.parse import quote as _quote

    from fastapi.responses import Response

    from app.modules.contract.model import ContractExport
    from app.modules.contract.support import verified_content
    from app.modules.customer.model import Customer
    from app.modules.file.model import FileRecord

    row = await session.get(ContractExport, export_id)
    if row is None or row.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "导出记录不存在", 404)
    customer = await session.get(Customer, row.customer_id)
    if customer is None or customer.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "客户不存在", 404)
    await ensure_in_scope(session, user, owner_id=customer.owner_id, label="客户")

    record = await session.get(FileRecord, row.file_id)
    # verified_content 会核对大小与 sha256：盘上那份被改过/截断就拒绝下发，
    # 不能把一份"看着像合同"的损坏件发给客户。
    content = verified_content(record)
    return Response(
        content=content,
        media_type=record.mime_type
        or "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={
            "Content-Disposition": (
                f"attachment; filename*=UTF-8''{_quote(record.file_name)}"
            )
        },
    )


# ===== 合同草稿（2026-12-06） =====
#
# 口径：业务员先在系统里把合同要填的东西填完、存下来，再从草稿出 Word。
# 草稿在合同管理中展示，保存草稿不会触发审批。
# 删除是软删（deleted_at），因为草稿可能是别人正在用的那一份，硬删后排查不了。

def _draft_brief(draft) -> dict:
    """列表/详情共用的返回形状。日期一律转字符串，前端不用再做时区换算。"""
    return {
        "id": draft.id,
        "customer_id": draft.customer_id,
        "subject_id": draft.subject_id,
        "quote_version_id": draft.quote_version_id,
        "doc_no": draft.doc_no,
        "sign_date": draft.sign_date.isoformat() if draft.sign_date else None,
        "fields": draft.fields or {},
        "items": draft.items or [],
        "last_exported_at": (
            draft.last_exported_at.isoformat() if draft.last_exported_at else None
        ),
        "updated_at": draft.updated_at.isoformat() if draft.updated_at else None,
    }


async def _ensure_customer_readable(session, user, customer_id: int):
    """草稿读写都先过客户数据范围，避免业务员看到别人客户的合同底稿。"""
    from app.modules.customer.model import Customer

    customer = await session.get(Customer, customer_id)
    if customer is None or customer.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "客户不存在", 404)
    await ensure_in_scope(session, user, owner_id=customer.owner_id, label="客户")
    return customer


@router.get("/contracts/docx/drafts")
async def list_contract_drafts(
    customer_id: int | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    from sqlalchemy import func as _func

    from app.modules.contract.model import ContractDraft
    from app.modules.customer.model import Customer

    owner_ids = await scoped_owner_ids(session, user)
    stmt = (
        select(ContractDraft, Customer.name)
        .join(Customer, Customer.id == ContractDraft.customer_id)
        .where(ContractDraft.deleted_at.is_(None), Customer.deleted_at.is_(None))
    )
    if owner_ids is not None:
        stmt = stmt.where(Customer.owner_id.in_(owner_ids))
    if customer_id:
        stmt = stmt.where(ContractDraft.customer_id == customer_id)

    # 计数用子查询：直接 count() 会保留 join 的列，和分页口径不一致。
    total = (
        await session.execute(select(_func.count()).select_from(stmt.subquery()))
    ).scalar_one()
    rows = (
        await session.execute(
            stmt.order_by(ContractDraft.updated_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all()
    return ok(
        page_data(
            [{**_draft_brief(d), "customer_name": name} for d, name in rows],
            total,
            page,
            page_size,
        )
    )


@router.get("/contracts/docx/drafts/{draft_id}")
async def get_contract_draft(
    draft_id: int,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    from app.modules.contract.model import ContractDraft

    draft = await session.get(ContractDraft, draft_id)
    if draft is None or draft.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "草稿不存在或已删除", 404)
    await _ensure_customer_readable(session, user, draft.customer_id)
    return ok(_draft_brief(draft))


@router.post("/contracts/docx/drafts")
async def create_contract_draft(
    payload: ContractDocxDraft,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    """新建草稿：允许填一半就存，所以不跑必填校验（校验在导出那一步）。"""
    from app.modules.company.model import CompanySubject
    from app.modules.contract.model import ContractDraft

    await _ensure_customer_readable(session, user, payload.customer_id)
    subject = await session.get(CompanySubject, payload.subject_id)
    if subject is None:
        raise AppError(ErrorCode.NOT_FOUND, "签约主体不存在", 404)

    now = datetime.now(UTC)
    draft = ContractDraft(
        customer_id=payload.customer_id,
        subject_id=payload.subject_id,
        quote_version_id=payload.quote_version_id,
        # 编号系统自己取（2026-12-07）：业务员不再手填，也不会撞号。
        # 同一次事务里取号，草稿存失败时计数器跟着回滚，不留空号。
        doc_no=await _next_contract_no(session),
        sign_date=payload.sign_date,
        fields={k: str(v) for k, v in (payload.fields or {}).items()},
        items=[item.model_dump(mode="json") for item in (payload.items or [])],
        created_by=user.id,
        created_at=now,
        updated_at=now,
    )
    session.add(draft)
    await session.commit()
    await session.refresh(draft)
    return ok(_draft_brief(draft))


@router.put("/contracts/docx/drafts/{draft_id}")
async def update_contract_draft(
    draft_id: int,
    payload: ContractDocxDraft,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    """整份覆盖保存（不是 PATCH）。

    前端是"整张表单点保存"，逐字段合并反而会出现"页面上删掉的字还在库里"。
    """
    from app.modules.company.model import CompanySubject
    from app.modules.contract.model import ContractDraft

    draft = await session.get(ContractDraft, draft_id, with_for_update=True)
    if draft is None or draft.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "草稿不存在或已删除", 404)
    await _ensure_customer_readable(session, user, draft.customer_id)

    # 草稿换了客户也要能存，但新客户同样要过数据范围。
    if payload.customer_id != draft.customer_id:
        await _ensure_customer_readable(session, user, payload.customer_id)
    subject = await session.get(CompanySubject, payload.subject_id)
    if subject is None:
        raise AppError(ErrorCode.NOT_FOUND, "签约主体不存在", 404)

    draft.customer_id = payload.customer_id
    draft.subject_id = payload.subject_id
    draft.quote_version_id = payload.quote_version_id
    # 号发出去就不再改：老草稿没号才补一个（改号会让已经发出去的合同对不上账）
    if not draft.doc_no:
        draft.doc_no = await _next_contract_no(session)
    draft.sign_date = payload.sign_date
    draft.fields = {k: str(v) for k, v in (payload.fields or {}).items()}
    draft.items = [item.model_dump(mode="json") for item in (payload.items or [])]
    draft.updated_at = datetime.now(UTC)
    await session.commit()
    await session.refresh(draft)
    return ok(_draft_brief(draft))


@router.delete("/contracts/docx/drafts/{draft_id}")
async def delete_contract_draft(
    draft_id: int,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    from app.modules.contract.model import ContractDraft

    draft = await session.get(ContractDraft, draft_id, with_for_update=True)
    if draft is None or draft.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "草稿不存在或已删除", 404)
    await _ensure_customer_readable(session, user, draft.customer_id)

    draft.deleted_at = datetime.now(UTC)
    draft.updated_at = datetime.now(UTC)
    await session.commit()
    return ok({"id": draft_id, "deleted": True})


@router.delete("/contracts/preparations/{row_id}")
@router.post("/contracts/preparations/{row_id}/restore")
async def change_preparation(row_id: int, request: Request,
                             user: CurrentUser = Depends(require_permission("order:manage")),
                             session: AsyncSession = Depends(get_db)):
    from .ledger import Draft, Export, linked

    restore = request.method == "POST"
    # 与 ledger_page 的负数行号对应。仅操作选中行，禁止按合同编号查找。
    key, exported = divmod(-row_id, 2)
    if key <= 0:
        raise AppError(ErrorCode.PARAM_ERROR, "合同记录无效", 422)
    row = await session.get(Export if exported else Draft, key, with_for_update=True)
    if not row or (row.deleted_at is not None) != restore:
        raise AppError(ErrorCode.NOT_FOUND, "合同记录不存在或状态已变更", 404)
    await _ensure_customer_readable(session, user, row.customer_id)
    conflict = AppError(ErrorCode.VERSION_CONFLICT, "合同已更新或登记，请刷新列表", 409)
    if exported and await session.scalar(select(linked("_ledger_export_id", key))):
        raise conflict
    draft_id = row.draft_id if exported else key
    stamp = None if restore else datetime.now(UTC)
    if draft_id:
        draft = await session.get(Draft, draft_id, with_for_update=True)
        if await session.scalar(select(linked("_ledger_draft_id", draft_id))):
            raise conflict
        latest = await session.scalar(select(Export.id).where(
            Export.draft_id == draft_id, Export.customer_id == row.customer_id
        ).order_by(Export.created_at.desc(), Export.id.desc()).limit(1))
        if latest != (key if exported else None):
            raise conflict
        # 仅同步同客户、同次删除的底稿，恢复时不复活此前已删除的草稿。
        if draft and draft.customer_id == row.customer_id and draft.deleted_at == row.deleted_at:
            draft.deleted_at = stamp
    row.deleted_at = stamp
    await write_audit(session, operator_id=user.id, action="restore" if restore else "delete",
                      business_type="contract_export" if exported else "contract_draft",
                      business_id=key, ip=client_ip(request))
    await session.commit()
    return ok({"id": row_id})
