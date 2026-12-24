"""定制询价勾选的联系人，仅在新 OA 实例确认后新增。"""
import re

from pydantic import BaseModel, Field
from sqlalchemy import select

from app.core.audit import write_audit
from app.core.deps import client_ip, ensure_permission
from app.core.errors import AppError, ErrorCode
from app.core.similarity import normalize_mobile
from app.modules.contact_util import create_contact_for_customer
from app.modules.customer.model import Contact
from app.modules.customer.service import get_visible_customer, serialize_contact


class InquiryContact(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    mobile: str = Field(min_length=1, max_length=32)


def number_key(value):
    return normalize_mobile(value).replace("(", "").replace(")", "")


async def prepare_contacts(session, user, inquiry, selection):
    ensure_permission(user, "customer:update")
    if not inquiry.customer_id:
        raise AppError(ErrorCode.PARAM_ERROR, "请选择关联客户", 422)
    await get_visible_customer(session, user, inquiry.customer_id)
    requested = {}
    for row in selection:
        digits = number_key(row.mobile)
        name = row.name.strip()
        if not name or re.search(r"[*＊]", name) or not re.fullmatch(r"[+]?[0-9]{5,20}", digits):
            raise AppError(ErrorCode.PARAM_ERROR, "请填写完整的联系人姓名和联系电话", 422)
        requested.setdefault(digits, (name, row.mobile.strip()))
    return requested


async def save_contacts(session, user, customer_id, requested, request):
    """锁定客户后复查，避免多次提交产生重复记录。"""
    await get_visible_customer(session, user, customer_id, for_update=True)
    requested = requested.copy()
    existing = (await session.scalars(select(Contact.mobile).where(
        Contact.customer_id == customer_id, Contact.deleted_at.is_(None)))).all()
    for mobile in existing:
        requested.pop(number_key(mobile), None)
    for name, mobile in requested.values():
        contact = await create_contact_for_customer(session, customer_id=customer_id,
            name=name, mobile=mobile, source="定制询价", is_primary=False)
        await write_audit(session, operator_id=user.id, action="create", business_type="contact",
                          business_id=contact.id, after=serialize_contact(contact), ip=client_ip(request))
    return len(requested)
