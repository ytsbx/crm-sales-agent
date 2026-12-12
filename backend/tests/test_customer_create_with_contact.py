"""企业客户与首位联系人一并保存，并可用原请求编号核对。"""

import pytest
from sqlalchemy import select
from starlette.requests import Request

from app.core.audit import AuditLog
from app.modules.customer import router as customer_router
from app.modules.customer.model import Contact, Customer
from app.modules.customer.schema import CustomerCreate
from conftest import SyncSessionAsAsync, make_user


@pytest.mark.anyio
async def test_create_customer_with_contact_and_replay(db_session):
    AuditLog.__table__.create(db_session.get_bind())
    session = SyncSessionAsAsync(db_session)
    user = make_user(permissions={"customer:create", "customer:view"})
    request = Request({"type": "http", "headers": [], "client": ("127.0.0.1", 1)})
    payload = CustomerCreate(
        name="测试企业",
        contact={"name": "测试联系人", "mobile": "13800000000"},
        request_key="customer-with-contact",
    )

    created = await customer_router.create_customer(payload, request, user, session)
    replay = await customer_router.create_customer(payload, request, user, session)

    customer = db_session.scalars(select(Customer)).one()
    contact = db_session.scalars(select(Contact)).one()
    assert created["data"]["id"] == replay["data"]["id"] == customer.id
    assert contact.customer_id == customer.id
    assert contact.mobile == payload.contact.mobile
