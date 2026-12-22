"""定制需求的商品编码申请，与询价审批分别记账。"""
from datetime import UTC, datetime

from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Query, Response, UploadFile
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select

from app.core.audit import write_audit
from app.core.database import get_db
from app.core.deps import CurrentUser, ensure_permission, require_permission
from app.core.errors import AppError, ErrorCode
from app.core.response import ok, page_data, paginate
from app.modules.customer.service import get_visible_customer
from app.modules.dingtalk.model import OaInstance
from app.modules.dingtalk.service import get_by_business_key
from app.modules.inquiry import service
from app.modules.inquiry.model import CustomInquiry
from app.modules.oa import client, code_suggestion
from app.modules.oa.product_code_sheet import (Application, MAX_SIZE, MIME, NAMES, TEMPLATES, validate_excel,
                                                suggested_copy, verify_sheet_hint)
from app.modules.oa.service import ApprovalUploads, send_prepared_approval, apply_adopted_receipt, _RESTARTABLE
from app.modules.user.model import User

router = APIRouter(prefix="/product-code-applications", tags=["商品编码申请"])
KIND = "product_code"
CODE = "product-code-application"
SUPPORTED_VERSION = 1


def latest_template(templates):
    return max((t for t in templates if t.get("code") == CODE), key=lambda t: t["version"], default=None)


manage = Depends(require_permission("quote:manage"))


def approval_progress(row):
    """仅展示 OA 明确返回的公开字段，不从处理人变化或更新时间推断审批。"""
    info = row.result if isinstance(row.result, dict) else {}

    def clean(value):
        return value.strip() if isinstance(value, str) else ""

    def timestamp(value):
        try:
            parsed = datetime.fromisoformat(clean(value))
            return parsed.astimezone(UTC) if parsed.tzinfo else None
        except (ValueError, OverflowError):
            return None

    def entries(key):
        values = info.get(key)
        return [v for v in values if isinstance(v, dict)] if isinstance(values, list) else []

    pending = []
    if row.status == "pending":
        seen = set()
        for person in entries("pending_assignees"):
            name = clean(person.get("name"))
            identity = str(person.get("id") or name)
            if name and identity not in seen:
                pending.append(name)
                seen.add(identity)
        if not pending and clean(info.get("assignee_name")):
            pending.append(clean(info["assignee_name"]))

    return dict(owner=clean(info.get("owner_name")), submitted_at=timestamp(info.get("submitted_at")),
                pending=pending, synced_at=row.synced_at,
                returned=info.get("status") == "returned")


def receipt(row, *, detail=False):
    form = row.form_snapshot or {}
    return dict(**({"progress": approval_progress(row)} if detail else {}),
                id=row.id, inquiry_id=row.inquiry_id, status=row.status, instance_id=row.instance_id,
                round=row.submit_round, created_at=row.created_at, error=row.error,
                suggestions=form.get("_suggestions", []), code_type=form.get("code_type"), purpose=form.get("purpose"),
                items=[i["product_name"] for i in form.get("basic_items", [])]
                + [i["primary_product_code"] for i in form.get("combo_items", [])])


@router.get("")
async def records(page: int = Query(1, ge=1), user: CurrentUser = manage, session=Depends(get_db)):
    visible = await service.apply_scope(service.not_deleted(select(CustomInquiry.id)), user, session)
    stmt = select(OaInstance).where(OaInstance.oa_type == KIND, OaInstance.inquiry_id.in_(visible))
    rows, total = await paginate(session, stmt.order_by(OaInstance.id.desc()), page, 20)
    names = dict((await session.execute(select(CustomInquiry.id, CustomInquiry.title).where(
        CustomInquiry.id.in_([r.inquiry_id for r in rows])))).all())
    return ok(page_data([{**receipt(r), "title": names[r.inquiry_id]} for r in rows], total, page, 20))


@router.get("/{inquiry_id}")
async def current(inquiry_id: int, user: CurrentUser = manage, session=Depends(get_db), record_id: int | None = None):
    inquiry = await service.get_visible_or_404(session, user, inquiry_id)
    if record_id is not None:
        record = (await session.execute(select(OaInstance).where(
            OaInstance.inquiry_id == inquiry_id, OaInstance.oa_type == KIND, OaInstance.id == record_id))).scalar_one_or_none()
        if record is None:
            raise AppError(ErrorCode.NOT_FOUND, "编码申请不存在", 404)
        return ok(dict(title=inquiry.title, latest=receipt(record, detail=True), current=False))
    customer = None
    if inquiry.customer_id:
        try:
            ensure_permission(user, "customer:view")
            customer = await get_visible_customer(session, user, inquiry.customer_id)
        except AppError as exc:
            if exc.http_status not in (403, 404):
                raise
    row = await get_by_business_key(session, inquiry_id=inquiry_id, inquiry_version=inquiry.version, oa_type=KIND)
    return ok(dict(title=inquiry.title, customer_id=customer.id if customer else None, customer=customer.name if customer else "",
                   latest=receipt(row, detail=True) if row else None, current=inquiry.superseded_at is None and inquiry.status != "archived"))


class AutoReference(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    size: str = Field(min_length=1, max_length=200)
    customized: bool
    exclude: list[Annotated[str, Field(max_length=64)]] = Field(default_factory=list, max_length=30)


class ComboReference(BaseModel):
    main_code: str = Field(min_length=1, max_length=200)
    exclude: list[Annotated[str, Field(max_length=64)]] = Field(default_factory=list, max_length=30)


@router.post("/{inquiry_id}/recommend-combo")
async def auto_combo(inquiry_id: int, payload: ComboReference, user: CurrentUser = manage, session=Depends(get_db)):
    await service.get_visible_or_404(session, user, inquiry_id)
    return ok(await code_suggestion.automatic_combo(session, payload.main_code.strip(), payload.exclude))


@router.get("/{inquiry_id}/code-available")
async def code_available(inquiry_id: int, code: Annotated[str, Query(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")],
                         user: CurrentUser = manage, session=Depends(get_db)):
    await service.get_visible_or_404(session, user, inquiry_id)
    return ok(dict(available=code.upper() not in await code_suggestion.taken_codes(session)))


@router.post("/{inquiry_id}/recommend")
async def auto_recommend(inquiry_id: int, payload: AutoReference, user: CurrentUser = manage, session=Depends(get_db)):
    await service.get_visible_or_404(session, user, inquiry_id)
    return ok(await code_suggestion.automatic_reference(
        session, payload.name, payload.size, payload.customized, payload.exclude))


@router.get("/{inquiry_id}/recommend")
async def recommend(inquiry_id: int, reference_id: int, kind: Literal["basic", "combo"],
                    user: CurrentUser = manage, session=Depends(get_db), exclude: str = ""):
    await service.get_visible_or_404(session, user, inquiry_id)
    code = (await code_suggestion.references(session, [reference_id], kind == "combo")).get(reference_id)
    if not code:
        raise AppError(ErrorCode.PARAM_ERROR, "请选择同类型且已启用的参考商品", 422)
    hint = await code_suggestion.recommend_series(session, code, kind == "combo", exclude[:1950].split(","))
    return ok(dict(reference_code=code, **hint))


@router.get("/templates/{kind}")
async def download_template(kind: Literal["basic", "combo"], user: CurrentUser = manage,
                            code: Annotated[str | None, Query(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")] = None,
                            session=Depends(get_db)):
    path = TEMPLATES / f"{kind}.xlsx"
    if not path.is_file():
        raise AppError(ErrorCode.NOT_FOUND, "编码申请模板不存在，请联系管理员", 404)
    content, name = path.read_bytes(), NAMES[kind]
    if code:
        if code.upper() in await code_suggestion.taken_codes(session):
            raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "编码已被使用，请修改后重新确认", 409)
        content = suggested_copy(content, code)
        name = name.replace(".xlsx", f"-建议{code}.xlsx")
    return Response(content, media_type=MIME, headers={
        "Cache-Control": "private, no-store",
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}",
    })


async def application_template(user, session):
    if not client.configured():
        raise AppError(ErrorCode.PARAM_ERROR, "天初 OA 尚未配置", 422)
    try:
        identity = await client.resolve_applicant(await session.get(User, user.id), actor=user)
        if not identity:
            raise AppError(ErrorCode.FORBIDDEN, "请先绑定天初 OA 账号", 403)
        templates = await client.list_templates(identity)
    except client.OaError as exc:
        raise AppError(ErrorCode.EXTERNAL_ERROR, "无法读取天初 OA 商品编码申请模板，请稍后重试", 502) from exc
    template = latest_template(templates)
    if not template or template["version"] != SUPPORTED_VERSION:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "OA 商品编码申请模板不可用或版本已变化，请联系管理员", 409)
    person = template.get("applicant") or {}
    if not person.get("id") or not person.get("department_id"):
        raise AppError(ErrorCode.PARAM_ERROR, "请先在 OA 完善申请人和部门", 422)
    return identity, template


async def form_options(identity, template):
    person = template["applicant"]
    if not person.get("name") or not person.get("department_name"):
        raise AppError(ErrorCode.PARAM_ERROR, "OA 未返回申请人或部门名称，请核对账号资料", 422)
    warning = None
    try:
        directory = await client.list_directory(identity)
    except client.OaError:
        directory = {}
        warning = "OA 通讯录暂不可用，当前只能使用本人的姓名和部门。"
    departments = {d["id"]: d["name"] for d in directory.get("departments", [])
                   if not d.get("restricted") and d.get("id") and d.get("name")}
    departments[person["department_id"]] = person["department_name"]
    allowed = {p["id"] for p in template.get("people", [])}
    people = {p["id"]: dict(id=p["id"], name=p["name"], department_id=p.get("department_id"))
              for p in directory.get("users", []) if p.get("id") in allowed
              and p.get("name") and p.get("department_id") in departments}
    people[person["id"]] = dict(id=person["id"], name=person["name"], department_id=person["department_id"])
    return dict(warning=warning, applicant=person["id"], department=person["department_id"], people=list(people.values()),
                departments=[dict(id=k, name=v) for k, v in departments.items()])


@router.get("/{inquiry_id}/options")
async def options(inquiry_id: int, response: Response, user: CurrentUser = manage, session=Depends(get_db)):
    await service.get_visible_or_404(session, user, inquiry_id)
    identity, template = await application_template(user, session)
    response.headers["Cache-Control"] = "private, no-store"
    return ok(await form_options(identity, template))


async def build_payload(form, identity, template, reference, inquiry, uploads, files):
    person = template["applicant"]
    fields = dict(applicant=form.applicant or person["id"], department=form.department or person["department_id"],
                  purpose=form.purpose, code_type=form.code_type)
    if form.purpose == "销售发货用":
        fields["sales_customer"] = form.sales_customer
    ids = []
    for key, rows, column in (("basic_items", form.basic_items, "files"),
                              ("combo_items", form.combo_items, "details")):
        for item in rows:
            file = files[len(ids)]
            content = await file.read(MAX_SIZE + 1)
            validate_excel(file.filename or "", content)
            verify_sheet_hint(content, item.suggestion.code if item.suggestion else None)
            attachment = await uploads.stage(identity, file.filename, content, MIME)
            ids.append(attachment["id"])
            fields.setdefault(key, []).append({**item.model_dump(exclude={"suggestion"}), column: [ids[-1]]})
    return dict(external_ref=reference, **client.applicant_fields(identity), template_id=template["id"],
                title=f"商品编码申请 · {inquiry.title}"[:150], reason=f"定制需求 {inquiry.inquiry_no or inquiry.id}",
                amount="0", fields=fields, attachment_ids=ids)


@router.post("/{inquiry_id}")
async def submit(inquiry_id: int, files: list[UploadFile], metadata: str = Form(...),
                 user: CurrentUser = manage, session=Depends(get_db)):
    try:
        form = Application.model_validate_json(metadata)
    except ValidationError as exc:
        raise AppError(ErrorCode.PARAM_ERROR, "请核对编码类型、用途和商品明细，重量需为正数且最多六位小数", 422) from exc
    if len(files) != len(form.basic_items) + len(form.combo_items):
        raise AppError(ErrorCode.PARAM_ERROR, "每条编码明细都需要上传对应的 Excel 文件", 422)
    await service.get_visible_or_404(session, user, inquiry_id)
    identity, template = await application_template(user, session)
    person = template["applicant"]
    if form.applicant or form.department:
        if not form.applicant or not form.department:
            raise AppError(ErrorCode.PARAM_ERROR, "请选择申请人和归属部门", 422)
        if (form.applicant, form.department) != (person["id"], person["department_id"]):
            choices = await form_options(identity, template)
            if (not any(p["id"] == form.applicant for p in choices["people"])
                    or not any(d["id"] == form.department for d in choices["departments"])):
                raise AppError(ErrorCode.PARAM_ERROR, "申请人或部门已不可选，请重新打开申请", 422)
    selected = None
    if form.purpose == "销售发货用" and form.customer_id:
        ensure_permission(user, "customer:view")
        selected = await get_visible_customer(session, user, form.customer_id)
        form.sales_customer = selected.name
    elif form.purpose == "销售发货用" and form.applicant:
        raise AppError(ErrorCode.PARAM_ERROR, "请从客户中心选择销售客户", 422)
    await session.get(CustomInquiry, inquiry_id, with_for_update=True, populate_existing=True)
    inquiry = await service.get_visible_or_404(session, user, inquiry_id)
    if inquiry.superseded_at or inquiry.status == "archived":
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "请在最新版需求申请编码", 409)
    last = await get_by_business_key(session, inquiry_id=inquiry_id, inquiry_version=inquiry.version, oa_type=KIND)
    if last and last.status not in _RESTARTABLE:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "已有编码申请，请先查看审批进度", 409)
    number = last.submit_round + 1 if last else 1
    ref = client.approval_external_ref(KIND, inquiry_id, number)
    hints = await code_suggestion.check_suggestions(session, form)
    uploads = ApprovalUploads()
    payload = await build_payload(form, identity, template, ref, inquiry, uploads, files)
    if hints:
        payload["reason"] += "\n建议编码（待审核）\n" + "\n".join(
            f'{h["line"]} {h["code"]}' for h in hints)
    now = datetime.now(UTC)
    row = OaInstance(form_snapshot={"_suggestions": hints} if hints else None,
                     customer_id=selected.id if selected else inquiry.customer_id, inquiry_id=inquiry_id, inquiry_version=inquiry.version,
                     oa_type=KIND, provider="self_oa", idempotency_key=ref, submit_round=number,
                     process_code=CODE, originator_user_id=str(identity), status="submitting",
                     attempt_count=1, created_by=user.id, created_at=now, last_attempt_at=now)
    session.add(row)
    await session.flush()
    _, row, summary = await send_prepared_approval(session, inquiry, row, payload, uploads, actor=user)
    try:
        await apply_adopted_receipt(session, row, summary)
    except AppError as exc:
        row.status = "needs_review"
        row.error = exc.message
        await session.commit()
        raise
    await write_audit(session, operator_id=user.id, action="submit_product_code", business_type="inquiry",
                      business_id=inquiry_id, after={"oa_id": row.id, "round": number})
    result = receipt(row)
    await session.commit()
    return ok(result)
