"""CRM 定制询价 → 自研 OA（首段：CRM 提报 + 办理人指定报价方案）。"""
from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import and_, case, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import AppError, ErrorCode
from app.modules.dingtalk.model import OaInstance
from app.modules.file.model import BusinessFile, FileRecord
from app.modules.file.storage import absolute_path
from app.modules.inquiry.model import CustomInquiry
from app.modules.oa import client
from app.modules.oa.service import ApprovalUploads, _map_status, review_stuck_submission, send_prepared_approval

PROVIDER = "self_oa"
OA_TYPE = "inquiry"

#: 只包含销售在 CRM 提报页要填的字段；其余由 OA 办理人/审批人处理。
OA_FIELDS = [
    {"id": "quote_owner", "label": "对接报价员", "type": "text", "required": True},
    {"id": "product_reference", "label": "产品名称/编号", "type": "text", "required": True},
    {"id": "quote_scope", "label": "报价员负责范围", "type": "text", "required": True},
    {"id": "reply_date", "label": "期望回复时间", "type": "date", "required": True},
    {"id": "provide_sample", "label": "是否提供样品", "type": "choice", "required": True, "options": ["是", "否"]},
    {"id": "customer_contact", "label": "客户名称、联系人、联系方式", "type": "text", "required": True},
    {"id": "product_model", "label": "产品型号及规格", "type": "text", "required": True},
    {"id": "delivery_date", "label": "大货交付时间", "type": "text", "required": False},
    {"id": "special_note", "label": "特别说明", "type": "text", "required": False, "multiline": True},
    {"id": "attachments", "label": "附件", "type": "attachment", "required": False},
]


NATIVE_INQUIRY_CODE = "key-account-product-inquiry"
#: 天初《产品询价申请》销售段的字段与顺序。线上模板读不到时（OA 未启动、账号没映射、
#: 模板暂时不可用），CRM 新建/编辑表单也照这一组展示，不能退回只剩 7 个 CRM 字段。
SALES_TEMPLATE_FIELDS = [
    {"id": "instructions", "label": "特别注意", "type": "description",
     "hint": "所有产品信息及特殊要求均需在此审批流程中体现。额外增加的特殊要求可在审批评论中沟通。"},
    {"id": "reporter", "label": "提报人", "type": "user", "required": True},
    {"id": "product_name", "label": "产品名称", "type": "text", "required": True},
    {"id": "report_department", "label": "提报部门", "type": "department", "required": True},
    {"id": "quoter", "label": "对接报价员", "type": "user", "required": True},
    {"id": "quote_scope", "label": "报价员负责范围", "type": "text", "required": True},
    {"id": "reply_date", "label": "期望回复时间", "type": "date", "required": True},
    {"id": "provide_sample", "label": "是否提供样品", "type": "choice", "required": True, "options": ["是", "否"]},
    {"id": "delivery_time", "label": "大货交付时间", "type": "text", "required": False},
    {"id": "customer", "label": "客户名称、联系人、联系方式", "type": "text", "required": True},
    {"id": "product_reference", "label": "产品名称/编号", "type": "text", "required": True},
    {"id": "specification", "label": "产品型号及规格", "type": "text", "required": True},
    {"id": "quantity", "label": "预估订购数量", "type": "number", "required": True},
    {"id": "requirements", "label": "材质及工艺要求", "type": "text", "required": True, "multiline": True,
     "hint": "尺寸规格、包装要求、印刷要求"},
    {"id": "reference_images", "label": "产品参考图片（高清图片及细节图）", "type": "image",
     "required": True, "max_files": 9, "help_text": "最多选择 9 张"},
    {"id": "notes", "label": "特别说明", "type": "text", "required": False, "multiline": True},
    {"id": "attachments", "label": "附件", "type": "attachment", "required": False},
]


def fallback_entry_fields() -> list[dict]:
    """静态模板里由 CRM 提交表单填写的那些格（id 已换成前端识别的名字）。"""
    return native_entry_fields({"fields": SALES_TEMPLATE_FIELDS})


NATIVE_FIELDS = {
    "title": "product_name",
    "inquiry_no": "product_reference",
    "description": "requirements",
    "customer_contact": "customer",
    "product_model": "specification",
    "delivery_date": "delivery_time",
    "special_note": "notes",
}
CRM_IDENTITY_FIELDS = {"applicant_name", "department", "quote_owner"}


def uses_native_inquiry() -> bool:
    return not settings.oa_inquiry_template_id.strip() and settings.oa_inquiry_template_code.strip() == NATIVE_INQUIRY_CODE


def saved_quote_owner(inquiry) -> str | None:
    draft = (getattr(inquiry, "extra", None) or {}).get("oa_draft")
    if isinstance(draft, dict) and "quote_owner_user_id" in draft:
        selected = draft["quote_owner_user_id"]
        return selected if isinstance(selected, str) else None
    return inquiry.oa_quote_user_id


def native_quoters(template):
    scope = next((field.get("user_scope", []) for field in template["fields"] if field["id"] == "quoter"), [])
    return [person for person in template.get("people", []) if person["id"] in scope]


NATIVE_ENTRY_FIELD_IDS = {
    "quote_scope": "quote_scope", "reply_date": "reply_date", "provide_sample": "provide_sample",
    "product_reference": "product_reference", "specification": "product_model",
    "delivery_time": "delivery_date", "notes": "special_note", "attachments": "attachments",
}


def native_entry_fields(template):
    """Expose OA's editable sales fields through the existing CRM form controls."""
    types = {"text": "TextField", "choice": "DDSelectField", "date": "DDDateField", "attachment": "DDAttachment"}
    field_ids = NATIVE_ENTRY_FIELD_IDS
    return [{**field, "id": field_ids[field["id"]], "type": types[field["type"]],
             "options": field.get("options", [])}
            for field in template["fields"] if field["id"] in field_ids and field["type"] in types]


async def native_submission_identity(user_id, quoter):
    try:
        templates = await client.list_templates(user_id)
    except (client.OaError, client.OaUnknownOutcome) as exc:
        raise AppError(ErrorCode.EXTERNAL_ERROR, "无法读取天初 OA 询价模板或提报账号，请稍后重试", 502) from exc
    template = max((item for item in templates if item["code"] == NATIVE_INQUIRY_CODE),
                   key=lambda item: item["version"], default=None)
    if template is None:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "当前账号无法发起天初 OA 询价，请联系管理员", 422)
    identity = template.get("applicant") or {}
    if not identity.get("id") or not identity.get("department_id"):
        raise AppError(ErrorCode.REQUIRED_FIELD_MISSING, "请先在天初 OA 完善提报人的所属部门", 422)
    if quoter not in {person["id"] for person in native_quoters(template)}:
        raise AppError(ErrorCode.PARAM_ERROR, "请选择天初 OA 模板允许的对接报价员", 422)
    return {**identity, **client.template_metadata(template), "sales_fields": template["fields"]}


def native_inquiry_fields(fields, reporter_fields, quoter, image_ids, attachment_ids):
    """Translate business data using the identity returned by OA, never user-entered names."""
    return {
        **{NATIVE_FIELDS.get(key, key): value for key, value in fields.items() if key not in CRM_IDENTITY_FIELDS},
        **reporter_fields,
        "quoter": quoter,
        "reference_images": image_ids,
        "attachments": attachment_ids,
    }


def oa_template_fields() -> list[dict]:
    kind_map = {"text": "TextField", "choice": "DDSelectField", "date": "DDDateField",
                "attachment": "DDAttachment"}
    return [{**field, "type": kind_map.get(field["type"], field["type"]),
             "options": field.get("options") or []} for field in OA_FIELDS]


def ensure_submission_enabled():
    if not settings.oa_inquiry_submission_enabled:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "询价审批暂未启用，可先保存需求和内部报价草稿", 422)


def _template_id() -> str:
    ensure_submission_enabled()
    template_id = settings.oa_inquiry_template_id.strip() or settings.oa_inquiry_template_code.strip()
    if not template_id:
        raise AppError(ErrorCode.PARAM_ERROR, "还没配置询价 OA 审批模板（OA_INQUIRY_TEMPLATE_ID 或 OA_INQUIRY_TEMPLATE_CODE）", 422)
    return template_id


async def latest_inquiry_row(session: AsyncSession, inquiry_id: int, *, for_update: bool = False) -> OaInstance | None:
    stmt = (select(OaInstance)
            .where(OaInstance.oa_type == OA_TYPE, OaInstance.inquiry_id == inquiry_id)
            .order_by(OaInstance.submit_round.desc(), OaInstance.id.desc()).limit(1))
    if for_update:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    return (await session.execute(stmt)).scalars().first()


async def _department_name(session: AsyncSession, user) -> str:
    from app.modules.user.model import Department
    if not user.department_id:
        return ""
    dept = await session.get(Department, user.department_id)
    return dept.name if dept is not None else ""


async def customer_contact_text(session: AsyncSession, inquiry, *, customer=None) -> str:
    """OA「客户名称、联系人、联系方式」一格：把客户名下联系人一起带上。

    2026-12-08 口径：不再只认「主联系人」。这个标记在界面上已经没有入口，
    新建客户一条都标不上（线上 414 个联系人只有 197 个带标记、其中 192 个没电话），
    只认它会让这一格只剩公司名。

    现在：指定了联系人就用指定的；否则取该客户全部未删除联系人，
    按「有手机号 → 主联系人 → id 靠前」排，最多带 3 个，
    免得 20 个联系人的客户把这一格撑爆。
    """
    from app.modules.customer.model import Contact, Customer

    if customer is None and getattr(inquiry, "customer_id", None):
        customer = await session.get(Customer, inquiry.customer_id)
    if customer is not None and getattr(customer, "deleted_at", None):
        customer = None

    picked: list[Contact] = []
    contact = None
    if getattr(inquiry, "contact_id", None):
        contact = await session.get(Contact, inquiry.contact_id)
    if (contact is not None and getattr(contact, "deleted_at", None) is None
            and getattr(contact, "customer_id", inquiry.customer_id) == inquiry.customer_id):
        picked = [contact]
    elif customer is not None and getattr(customer, "id", None):
        reachable = case(
            (
                or_(
                    and_(Contact.mobile.is_not(None), Contact.mobile != ""),
                ),
                0,
            ),
            else_=1,
        )
        result = await session.execute(
            select(Contact)
            .where(Contact.customer_id == customer.id, Contact.deleted_at.is_(None))
            .order_by(reachable, Contact.is_primary.desc(), Contact.id)
            .limit(3)
        )
        picked = list(result.scalars().all())

    parts = [getattr(customer, "name", "") or ""]
    for item in picked:
        name = (item.name or "").strip()
        phone = (item.mobile or "").strip()
        parts += [name, phone]
    return "、".join(part for part in parts if part)


async def submission_prefill(session: AsyncSession, inquiry, *, include_customer=True) -> dict[str, str]:
    """提交 OA 前的预填值：CRM 库里已有的字段不用再手打一遍（仍可在表单里改）。"""
    if inquiry is None:
        return {}
    values = {
        "customer_contact": await customer_contact_text(session, inquiry) if include_customer else "",
        "product_reference": getattr(inquiry, "inquiry_no", None) or getattr(inquiry, "title", "") or "",
        "special_note": getattr(inquiry, "remark", None) or "",
    }
    return {key: value for key, value in values.items() if value}


async def _attachments(session: AsyncSession, user, inquiry: CustomInquiry, file_ids: list[int], *, images: bool = False, max_count: int = 30, uploads=None, applicant=None) -> list[dict]:
    if not file_ids and not images:
        return []
    # B10-02：附件挂载类型与钉钉侧共用同一份配置（`inquiry_file_business_type`），
    # 配置改了这里还写死 "inquiry" 就会看不到附件/图片。
    from app.modules.settings.service import get_setting

    cfg = await get_setting(session, "dingtalk_oa") or {}
    file_business_type = cfg.get("inquiry_file_business_type") or "inquiry"
    stmt = select(FileRecord).join(BusinessFile, BusinessFile.file_id == FileRecord.id).where(
        BusinessFile.business_type == file_business_type, BusinessFile.business_id == inquiry.id)
    if images:
        from sqlalchemy import or_
        stmt = stmt.where(or_(BusinessFile.category.is_(None), BusinessFile.category != "oa_attachment"),
                          FileRecord.mime_type.like("image/%")).order_by(FileRecord.id)
    else:
        stmt = stmt.where(FileRecord.id.in_(file_ids))
    rows = (await session.execute(stmt)).scalars().unique().all()
    if images:
        if not rows:
            raise AppError(ErrorCode.REQUIRED_FIELD_MISSING, "请先上传产品参考图片", 422)
        if len(rows) > max_count:
            raise AppError(ErrorCode.PARAM_ERROR, f"本次最多可提交 {max_count} 张产品参考图片，请移除多余图片", 422)
        if any(row.mime_type not in {"image/png", "image/jpeg"} for row in rows):
            raise AppError(ErrorCode.PARAM_ERROR, "OA 产品参考图片只支持 PNG/JPEG，请转换后重新上传", 422)
        file_ids = [row.id for row in rows]
    by_id = {row.id: row for row in rows}
    if set(by_id) != set(file_ids):
        raise AppError(ErrorCode.PARAM_ERROR, "所选附件不属于这条询价，请重新选择", 422)
    upload = uploads.stage if uploads is not None else client.upload_file
    uploaded = []
    if file_ids and applicant is None:
        applicant = await client.resolve_applicant(user)
    for file_id in file_ids:
        record = by_id[file_id]
        path = absolute_path(record.object_key)
        if not path.is_file() or path.stat().st_size != record.size:
            raise AppError(ErrorCode.PARAM_ERROR, f"附件「{record.file_name}」缺失或不完整，请重新上传", 422)
        uploaded.append(await upload(
            applicant, record.file_name, path if uploads is not None else path.read_bytes(), record.mime_type
        ))
    return uploaded


async def require_submittable(session: AsyncSession, inquiry: CustomInquiry):
    status = getattr(inquiry, "status", "open")
    if status in {"open", "developing"}:
        return
    if status == "converted" and inquiry.superseded_at is None:
        from app.modules.quote.model import Quote, QuoteItem, QuoteVersion

        draft = await session.scalar(
            select(Quote.id)
            .join(QuoteVersion, QuoteVersion.id == Quote.current_version_id)
            .join(QuoteItem, QuoteItem.quote_version_id == QuoteVersion.id)
            .where(QuoteItem.inquiry_id == inquiry.id, Quote.status == "draft",
                   Quote.deleted_at.is_(None), QuoteVersion.sent_at.is_(None))
            .limit(1)
        )
        if draft is not None:
            return
    raise AppError(
        ErrorCode.STATUS_NOT_ALLOWED,
        "待评估、开发中或仍关联内部报价草稿的询价可以提交 OA；请在当前需求版本操作",
        409,
    )


async def start_inquiry_approval(session: AsyncSession, current_user, inquiry: CustomInquiry,
                                  payload, *, on_created=None) -> tuple[OaInstance, str]:
    from app.modules.customer.model import Customer
    from app.modules.user.model import User

    if not client.configured():
        raise AppError(ErrorCode.PARAM_ERROR, "还没配置自研 OA 对接，请联系管理员", 422)
    user = await session.get(User, current_user.id)
    applicant = await client.resolve_applicant(user, actor=current_user)
    if not applicant:
        raise AppError(ErrorCode.PARAM_ERROR, "请联系管理员为当前账号绑定天初 OA 人员后再提交", 422)
    template_id = _template_id()
    native = uses_native_inquiry()

    # Lock the business row as well: two first submissions have no approval row to lock.
    await session.get(CustomInquiry, inquiry.id, with_for_update=True, populate_existing=True)
    if getattr(inquiry, "deleted_at", None) is not None:
        raise AppError(ErrorCode.NOT_FOUND, "询价已移入回收站", 404)
    await require_submittable(session, inquiry)
    latest = await latest_inquiry_row(session, inquiry.id, for_update=True)
    if await review_stuck_submission(session, latest):
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "上一次 OA 发起结果待核对，请先到 OA 核对", 409)
    if latest is not None and latest.provider == "crm":
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "该版本已有 CRM 审批记录，请查看原审批或修订后提交新版", 409)
    if latest is not None and latest.status in {"pending", "submitting"}:
        return latest, "这条询价已有在办 OA 审批，请查看进度，不要重复发起"
    if latest is not None and latest.status == "needs_review":
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "上一次 OA 发起结果待核对，请先到 OA 核对", 409)

    resubmit = bool(getattr(payload, 'resubmit', False))
    if latest is not None and latest.status == 'approved':
        return latest, '这条询价审批已通过，请查看结果；不能重复发起'
    if latest is not None and latest.status in {'rejected', 'withdrawn'} and not resubmit:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, '请从审批记录选择“修改后重新提交”，明确开启新一轮审批', 409)
    if resubmit and (latest is None or latest.status not in {'rejected', 'withdrawn'}):
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, '只有已驳回或已撤回的审批可以重新提交', 409)
    if latest is not None and latest.status in {'failed', 'not_sent', 'skipped'}:
        row = latest
        if settings.identity_platform_bindings_enabled and row.originator_user_id != str(applicant):
            raise AppError(ErrorCode.VERSION_CONFLICT, "原审批使用另一 OA 身份，请先核对原申请", 409)
        row.status = 'submitting'
        row.error = None
        row.attempt_count = int(row.attempt_count or 0) + 1
        row.last_attempt_at = datetime.now(UTC)
        external_ref = row.idempotency_key
    else:
        round_no = (latest.submit_round + 1) if latest is not None else 1
        external_ref = client.approval_external_ref("inquiry", inquiry.id, round_no)
        row = OaInstance(
            customer_id=inquiry.customer_id, inquiry_id=inquiry.id, inquiry_version=int(inquiry.version or 1),
            oa_type=OA_TYPE, provider=PROVIDER, idempotency_key=external_ref, submit_round=round_no,
            process_code=template_id, originator_user_id=str(applicant),
            status="submitting", attempt_count=1, created_by=current_user.id,
            created_at=datetime.now(UTC), last_attempt_at=datetime.now(UTC),
        )
        session.add(row)
    await session.flush()
    uploads = ApprovalUploads()
    extra = {str(k): str(v) for k, v in (getattr(payload, "extra_fields", None) or {}).items()}
    customer = await session.get(Customer, inquiry.customer_id) if inquiry.customer_id else None
    reply = (extra.get("reply_date") or "").strip()
    fields = {
        "title": inquiry.title,
        "inquiry_no": extra.get("product_reference") or inquiry.inquiry_no or "",
        "description": inquiry.description or "",
        "quantity": str(inquiry.quantity) if inquiry.quantity is not None else "",
        "applicant_name": user.name,
        "department": await _department_name(session, user),
        "quote_owner": extra.get("quote_owner") or inquiry.oa_quote_user_name or "待分配",
        "quote_scope": extra.get("quote_scope", ""),
        "reply_date": reply[:10] if reply else "",
        "provide_sample": extra.get("provide_sample", ""),
        "customer_contact": None if native else extra.get("customer_contact") or await customer_contact_text(
            session, inquiry, customer=customer
        ),
        "product_model": extra.get("product_model", ""),
        "delivery_date": extra.get("delivery_date", ""),
        "special_note": extra.get("special_note", ""),
    }
    fields = {key: value for key, value in fields.items() if value not in (None, "")}
    if not fields.get("title"):
        raise AppError(ErrorCode.REQUIRED_FIELD_MISSING, "询价产品名称不能为空", 422)
    required = [("inquiry_no" if field["id"] == "product_reference" else field["id"], field["label"]) for field in OA_FIELDS if field.get("required")]
    required += [("applicant_name", "提报人"), ("department", "提报部门"),
                 ("inquiry_no", "产品名称/编号"), ("description", "材质及工艺要求"), ("quantity", "预估订购数量")]
    quoter = getattr(payload, "quote_owner_user_id", None)
    if native:
        from uuid import UUID
        if quoter is None:
            quoter = saved_quote_owner(inquiry)
        try:
            quoter = str(UUID(quoter or ""))
        except ValueError as exc:
            raise AppError(ErrorCode.PARAM_ERROR, "请选择天初 OA 模板允许的对接报价员", 422) from exc
        identity = await native_submission_identity(applicant, quoter)
        template = {f["id"]: f for f in identity["sales_fields"]}
        # 同一模板编码下兼容旧版和精简版。按本轮真实字段提交，不复制已删除的控件。
        if not {"requirements", "product_name", "quantity", "reference_images", "reply_date",
                "provide_sample", "quoter", "reporter", "report_department"} <= template.keys():
            raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "天初 OA 询价模板字段不完整，请联系管理员核对", 422)
        if not inquiry.customer_id or not customer or getattr(customer, "deleted_at", None):
            raise AppError(ErrorCode.REQUIRED_FIELD_MISSING, "请关联有效客户", 422)
        if "customer" in template:
            contact = (extra["customer_contact"].strip() if "customer_contact" in extra
                       else await customer_contact_text(session, inquiry, customer=customer))
            if not contact and template["customer"].get("required"):
                raise AppError(ErrorCode.REQUIRED_FIELD_MISSING, "请填写客户名称、联系人、联系方式", 422)
            if contact:
                fields["customer_contact"] = contact
        fields.pop("delivery_date", None)
        if not template.get("product_reference", {}).get("required"):
            fields.pop("inquiry_no", None)
        # 表单仅一组提报资料，实际提交身份由 applicant_fields 独立校验。
        reporter_fields = {}
        for key, source, label, default, identifier in (
            ("reporter", "business_reporter", "提报人", identity.get("name") or user.name, identity["id"]),
            ("report_department", "business_department", "提报部门",
             identity.get("department_name") or fields.get("department"), identity["department_id"]),
        ):
            value = extra.get(source, default or "").strip()
            if template[key].get("type") == "text":
                if not value:
                    raise AppError(ErrorCode.REQUIRED_FIELD_MISSING, f"请填写{label}", 422)
                reporter_fields[key] = value
            elif source in extra and value != default:
                raise AppError(ErrorCode.STATUS_NOT_ALLOWED, f"当前 OA 模板不支持修改{label}，请先保存草稿", 422)
            else:
                reporter_fields[key] = identifier
        if "specification" in template:
            fields.setdefault("product_model", inquiry.description or "")
        if not template.get("quote_scope", {}).get("required"):
            fields.pop("quote_scope", None)
        fields = {k:v for k,v in fields.items() if NATIVE_FIELDS.get(k,k) in template}
        required = [("quantity","数量"), ("description","产品材质及规格描述"),
                    ("reply_date","期望回复日期"), ("provide_sample","是否提供样品")]
        if template.get("quote_scope", {}).get("required"):
            required.append(("quote_scope","报价员负责范围"))
        if fields.get("provide_sample") not in ("是", "否"):
            raise AppError(ErrorCode.PARAM_ERROR, "请选择是否提供样品", 422)
        if "attachments" not in template and getattr(payload, "attachment_file_ids", []):
            raise AppError(ErrorCode.PARAM_ERROR, "新版 OA 模板仅支持产品图案，请核对草稿中的旧附件", 422)
    else:
        identity = None
    missing = [label for key, label in required if not str(fields.get(key) or "").strip()]
    if missing:
        raise AppError(ErrorCode.REQUIRED_FIELD_MISSING, "请补齐：" + "、".join(missing), 422)
    precondition = client.template_precondition(
        identity or {}, getattr(payload, "expected_template_version", None),
    )
    selected_files = list(getattr(payload, "attachment_file_ids", []) or [])
    image_ids = [str(item["id"]) for item in await _attachments(
        session, user, inquiry, [], images=True, max_count=min(9 if native else 30, 30-len(set(selected_files))), uploads=uploads, applicant=applicant)]
    file_ids = [str(item["id"]) for item in await _attachments(session, user, inquiry, selected_files, uploads=uploads, applicant=applicant)]
    attachment_ids = list(dict.fromkeys(image_ids + file_ids))
    if native:
        fields = native_inquiry_fields(fields, reporter_fields, quoter, image_ids, file_ids)
        if "attachments" not in template:
            fields.pop("attachments", None)
    else:
        fields["DDPhotoField_1U7CNXCKQNS00"] = image_ids
        fields["attachments"] = file_ids
    reason = f"CRM 定制询价 {inquiry.inquiry_no or inquiry.id}"
    payload_data = {
        "external_ref": external_ref,
        **precondition,
        **client.applicant_fields(applicant),
        ("template_id" if settings.oa_inquiry_template_id.strip() else "template_code"): template_id,
        "title": inquiry.title,
        "reason": reason,
        "amount": str(inquiry.target_price or 0),
        "fields": fields,
        "attachment_ids": attachment_ids,
    }
    inquiry, row, summary = await send_prepared_approval(session, inquiry, row, payload_data, uploads, actor=current_user)

    row.instance_id = str(summary["id"])
    row.status = _map_status(summary.get("status"))
    row.result = summary
    row.synced_at = datetime.now(UTC)
    row.updated_at = row.synced_at
    if inquiry is not None and inquiry.deleted_at is None:
        inquiry.extra = {**(inquiry.extra or {}), "oa_approval": {
            "provider": PROVIDER, "oa_instance_id": row.id, "instance_id": row.instance_id,
            "status": row.status, "synced_at": row.synced_at.isoformat(),
        }}
    await session.flush()
    if (on_created and inquiry is not None and inquiry.deleted_at is None
            and row.status in {"pending", "approved"} and summary.get("id")):
        await on_created(inquiry)
    return row, "已发起 OA 定制询价审批"


async def sync_inquiry_row(session: AsyncSession, row: OaInstance) -> OaInstance | None:
    from app.modules.oa.service import sync_self_oa_row

    return await sync_self_oa_row(session, row)


async def apply_inquiry_summary(session: AsyncSession, row: OaInstance, summary: dict) -> OaInstance:
    row.status = _map_status(summary.get("status"))
    row.result = summary
    row.synced_at = datetime.now(UTC)
    row.updated_at = row.synced_at
    row.error = None
    inquiry = await session.get(CustomInquiry, row.inquiry_id, with_for_update=True)
    if inquiry is not None:
        inquiry.extra = {**(inquiry.extra or {}), "oa_approval": {
            "provider": PROVIDER, "oa_instance_id": row.id, "instance_id": row.instance_id,
            "status": row.status, "synced_at": row.synced_at.isoformat(),
        }}
    await session.flush()
    return row


async def withdraw_inquiry_row(session: AsyncSession, row: OaInstance, note: str) -> OaInstance:
    from app.modules.oa.service import withdraw_self_oa_row

    return await withdraw_self_oa_row(session, row, note)
