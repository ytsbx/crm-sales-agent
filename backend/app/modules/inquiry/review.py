"""天初 OA 询价进度及历史 CRM 审批。新单只从 OA 入口提交。"""
from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.core.audit import write_audit
from app.core.database import get_db
from app.core.deps import CurrentUser, require_permission, client_ip
from app.core.errors import AppError, ErrorCode
from app.core.response import ok
from app.modules.dingtalk.model import OaInstance
from app.modules.file.model import BusinessFile, FileRecord
from app.modules.inquiry import service
from app.modules.inquiry.model import CustomInquiry
from app.modules.oa.inquiry import latest_inquiry_row
from app.modules.user.model import User

router = APIRouter()
# 固定身份来自已核对的产品询价模板，不能按可编辑显示名授权。
REVIEWERS = {"6f8cc62d-2a0e-46f9-abbf-37345c0a10f0": "周星聿",
             "11f5e0ac-dcf6-46d8-ab1f-db894eb651e4": "刘帅帅"}
QUOTERS = {"0603211a-0d06-460e-aa8a-bcc851ab6124": "子木",
           "cab0ecc5-508e-4e6b-9c86-e7b668f1b3d7": "宋桂香"}


async def oa_subject(session, user):
    account = await session.get(User, user.id)
    if not account or account.status != 'active':
        return None
    from app.core.config import settings
    subject = ((getattr(user, 'oa_identity', None) or {}).get('subject')
               if settings.identity_platform_bindings_enabled else account.oa_user_id)
    return str(subject) if subject else None


async def reviewer(session, user):
    return REVIEWERS.get(await oa_subject(session,user))


def assigned_to(row, subject):
    if row.provider == "crm":
        return subject in REVIEWERS
    return bool(subject and any(isinstance(person, dict) and person.get("id") == subject
                for person in (row.result or {}).get("pending_assignees") or []))


def conflict(message):
    return AppError(ErrorCode.STATUS_NOT_ALLOWED, message, 409)


async def locked(session, user, identity):
    row = await service.get_visible_or_404(session, user, identity)
    await session.execute(select(CustomInquiry.id).where(CustomInquiry.id == (row.root_id or row.id)).with_for_update())
    await session.execute(select(CustomInquiry).where(CustomInquiry.id == identity).with_for_update().execution_options(populate_existing=True))
    await service.get_visible_or_404(session, user, identity)
    if row.deleted_at or row.superseded_at or row.status == 'archived':
        raise conflict('请在当前有效版本提交或处理审批')
    return row


async def frozen(session, identity):
    latest = await latest_inquiry_row(session, identity)
    return bool(latest and latest.provider in ('crm','self_oa') and latest.status in ('pending','approved','submitting','needs_review'))


async def images(session, identity):
    return list((await session.scalars(select(BusinessFile.file_id).join(
        FileRecord, FileRecord.id == BusinessFile.file_id).where(
        BusinessFile.business_type == 'inquiry', BusinessFile.business_id == identity,
        BusinessFile.category.is_distinct_from('oa_attachment'), FileRecord.mime_type.like('image/%'),
        FileRecord.size > 0).order_by(BusinessFile.file_id)) ).all())


def validate(row, photo_ids):
    draft = (row.extra or {}).get('oa_draft') or {}
    fields = draft.get('fields') or {}
    owner = draft.get('quote_owner_user_id')
    if not row.customer_id:
        raise conflict('请选择客户')
    if not (row.title or '').strip() or not (row.description or '').strip() or not row.quantity or row.quantity <= 0:
        raise conflict('请补充产品名称、材质与规格描述和数量')
    if not 1 <= len(photo_ids) <= 9:
        raise conflict('请上传 1 至 9 张产品图案')
    try:
        reply = date.fromisoformat((fields.get('reply_date') or '')[:10])
    except ValueError:
        raise conflict('请选择期望回复日期')
    if owner not in QUOTERS or not (fields.get('quote_scope') or '').strip() or fields.get('provide_sample') not in ('是','否'):
        raise conflict('请选择对接报价员、填写负责范围并确认是否提供样品')
    return dict(title=row.title, description=row.description, quantity=str(row.quantity),
                photo_ids=photo_ids, reply_date=reply.isoformat(), quoter=QUOTERS[owner],
                quote_scope=fields['quote_scope'], provide_sample=fields['provide_sample'])


@router.post('/custom-inquiries/{identity}/review')
async def retired_submission(identity: int, user: CurrentUser = Depends(require_permission('quote:manage'))):
    raise conflict("询价已切换至天初 OA，请刷新后从定制需求提交")


class Decision(BaseModel):
    review_id: int
    action: Literal['approved','rejected']
    comment: str = Field(default='',max_length=500)


@router.post('/custom-inquiries/{identity}/decision')
async def decide(identity: int, payload: Decision, request: Request,
                 user: CurrentUser = Depends(require_permission('quote:view')), session=Depends(get_db)):
    name = await reviewer(session,user)
    if not name:
        raise AppError(ErrorCode.DATA_SCOPE_DENIED,'仅指定审批人可处理此询价',403)
    row = await locked(session,user,identity)
    entry = await latest_inquiry_row(session, identity, for_update=True)
    if not entry or entry.id != payload.review_id or entry.provider != 'crm' or entry.status != 'pending' or entry.inquiry_version != row.version:
        raise conflict('审批已处理或版本已变更，请刷新后查看')
    if payload.action == 'rejected' and not payload.comment.strip():
        raise conflict('请填写驳回原因')
    if payload.action == 'approved':
        snapshot = validate(row, await images(session,identity))
        if entry.customer_id != row.customer_id or any(entry.form_snapshot.get(k) != v for k,v in snapshot.items()):
            raise conflict('询价信息已变化，请驳回后重新提交')
    entry.status = payload.action
    entry.updated_at = service.now()
    entry.result = {'reviewer':name,'comment':payload.comment.strip(),'time':entry.updated_at.isoformat()}
    await write_audit(session,operator_id=user.id,action=payload.action,business_type='custom_inquiry',
                      business_id=identity,after={'crm_review':entry.id,**entry.result},ip=client_ip(request))
    await session.commit()
    return ok(None)


@router.get('/inquiry-review/list')
async def inbox(view: Literal['pending','mine','approved','rejected'], user: CurrentUser = Depends(require_permission('quote:view')), session=Depends(get_db)):
    from app.modules.customer.model import Customer
    subject = await oa_subject(session,user)
    allowed = subject in REVIEWERS
    if view == 'pending' and not subject:
        return ok([])
    visible = await service.apply_scope(service.not_deleted(select(CustomInquiry.id)), user, session)
    query = select(OaInstance, Customer.name).outerjoin(Customer, Customer.id == OaInstance.customer_id).where(
        OaInstance.provider.in_(['crm','self_oa']), OaInstance.oa_type == 'inquiry',
        OaInstance.inquiry_id.in_(visible))
    if view != 'mine':
        query = query.where(OaInstance.status == view)
    if view == 'mine' or (view != 'pending' and not allowed):
        query = query.where(OaInstance.created_by == user.id)
    records = await session.execute(query.order_by(OaInstance.id.desc()))
    return ok([dict(id=r.id, inquiry_id=r.inquiry_id, customer=customer, status=r.status,
                    version=r.inquiry_version, provider=r.provider,
                    details=r.form_snapshot if r.provider == 'crm' else oa_details(r),
                    result=r.result if r.provider == 'crm' else {'comment': (r.result or {}).get('approval_opinion')},
                    created_at=r.created_at, can_review=bool(r.provider == 'crm' and allowed and r.status == 'pending'))
               for r,customer in records if view != 'pending' or assigned_to(r, subject)])

def oa_details(row):
    snapshot = row.form_snapshot or {}
    result = row.result or {}
    pending = [item["name"] for item in result.get("pending_assignees") or []
               if isinstance(item, dict) and isinstance(item.get("name"), str)]
    return dict(title=snapshot.get("product_name") or result.get("title") or "定制询价",
                description=snapshot.get("requirements") or snapshot.get("specification"),
                quantity=snapshot.get("quantity"), applicant=result.get("owner_name"),
                reply_date=snapshot.get("reply_date"), provide_sample=snapshot.get("provide_sample"),
                quote_scope=snapshot.get("quote_scope"), pending="、".join(pending))
