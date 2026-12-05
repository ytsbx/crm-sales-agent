"""Company-wide WeCom operations require explicit permissions."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from app.core.jsonio import DecimalJSONResponse

from app.core import config
from app.core.audit import AuditLog
from app.core.database import get_db
from app.core.deps import get_current_user
from app.core.errors import register_exception_handlers
from app.modules.customer.model import Contact, Customer
from app.modules.user.model import User
from app.modules.wecom import router as routes
from app.modules.wecom.model import WeComExternalContact
from conftest import SyncSessionAsAsync, make_user


@pytest.mark.anyio
async def test_wecom_customer_actions_follow_crm_permissions_and_scope(db_session):
    """权限判定仍在；但"从企微建客户/关联客户"这条路已停用（410）。

    2026-12-05 口径：企微好友一律先生成线索。所以这里同时验证两件事：
    没有 CRM 权限时先被 403 挡住；有权限也只得到 410，不会真的写客户。
    解除关联（unlink）仍然保留 —— 它是给历史绑定收尾用的。
    """
    for model in (AuditLog, WeComExternalContact, Contact):
        model.__table__.create(db_session.get_bind(), checkfirst=True)
    db_session.add_all([
        Customer(id=11, name="本人的客户", owner_id=101),
        Customer(id=12, name="同事的客户", owner_id=102),
        User(id=102, name="被指派的同事", username="assignee", password_hash="!", status="active"),
        WeComExternalContact(id=21, external_userid="bind-contact", name="要关联的联系人"),
        WeComExternalContact(id=22, external_userid="create-contact", name="待新建的联系人"),
    ])
    db_session.flush()
    from tests.conftest import follow_customer

    follow_customer(db_session, 11, 101)
    follow_customer(db_session, 12, 102)
    db_session.commit()
    actor = make_user(101, permissions=("wecom:view", "wecom:manage"))
    session = SyncSessionAsAsync(db_session)
    app = FastAPI(default_response_class=DecimalJSONResponse)
    register_exception_handlers(app)
    app.include_router(routes.router)
    app.dependency_overrides[get_current_user] = lambda: actor
    app.dependency_overrides[get_db] = lambda: session
    base = "/integrations/wecom/unbound-contacts"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        # 1) 没有 CRM 权限：仍按 403 拒绝（权限判定先于"已停用"）
        assert (await client.get(f"{base}/21/candidates")).status_code == 403
        assert (await client.post(f"{base}/21/bind-customer", json={"customer_id": 11})).status_code == 403
        assert (await client.post(f"{base}/22/create-customer", json={"name": "新客户"})).status_code == 403

        # 2) 有权限也只得到 410：企微不再直接写客户中心
        actor.permissions.add("customer:update")
        bound = await client.post(f"{base}/21/bind-customer", json={"customer_id": 11})
        assert bound.status_code == 410, bound.text
        assert "线索" in bound.text
        actor.permissions.add("customer:create")
        created = await client.post(f"{base}/22/create-customer", json={"name": "新客户"})
        assert created.status_code == 410, created.text
        assert db_session.query(Customer).count() == 2

        # 3) 解除关联保留：手工造一条历史绑定，验证权限与范围
        contact = Contact(customer_id=11, name="历史绑定联系人")
        db_session.add(contact)
        db_session.flush()
        mirror = db_session.get(WeComExternalContact, 21)
        mirror.crm_customer_id = 11
        mirror.crm_contact_id = contact.id
        mirror.normalize_status = "bound"
        db_session.commit()

        linked = "/integrations/wecom/customers/11/linked-contacts"
        outside = "/integrations/wecom/customers/12/linked-contacts"
        params = {"crm_contact_id": contact.id}
        assert (await client.get(linked)).json()["data"] == [
            {"id": 21, "name": "要关联的联系人", "crm_contact_id": contact.id},
        ]
        assert (await client.get(outside)).status_code == 403
        assert (await client.delete(f"{outside}/21", params=params)).status_code == 403
        actor.permissions.remove("customer:update")
        assert (await client.delete(f"{linked}/21", params=params)).status_code == 403
        actor.permissions.add("customer:update")
        actor.permissions.remove("wecom:manage")
        assert (await client.delete(f"{linked}/21", params=params)).status_code == 403
        actor.permissions.add("wecom:manage")
        assert (await client.delete(
            f"{linked}/21", params={"crm_contact_id": contact.id + 1},
        )).status_code == 409
        assert db_session.get(WeComExternalContact, 21).crm_customer_id == 11
        assert (await client.delete(f"{linked}/21", params=params)).status_code == 200
        external = db_session.get(WeComExternalContact, 21)
        assert external.normalize_status == "pending"
        assert external.crm_customer_id is None and external.crm_contact_id is None
        assert external.normalized_at is None and external.normalized_by is None
        assert db_session.get(Contact, contact.id).customer_id == 11
        audit = db_session.query(AuditLog).filter_by(action="wecom_unlink_customer", business_id=21).one()
        assert audit.before_data["crm_contact_id"] == contact.id
        assert audit.after_data["normalize_status"] == "pending"
        assert (await client.get(linked)).json()["data"] == []


@pytest.mark.anyio
async def test_operations_require_separate_permissions_and_transfer_department(monkeypatch):
    app = FastAPI(default_response_class=DecimalJSONResponse)
    register_exception_handlers(app)
    app.include_router(routes.router)
    permissions = {"wecom:view", "wecom:manage", "wecom:transfer_preview"}
    actor = SimpleNamespace(id=1, roles=[], department_id=10, has=permissions.__contains__)
    session = SimpleNamespace(scalars=AsyncMock(return_value=[2]))
    app.dependency_overrides[get_current_user] = lambda: actor
    app.dependency_overrides[get_db] = lambda: session
    preview = AsyncMock(return_value={"sections": []})
    monkeypatch.setattr(routes.svc, "preview_transfer", preview)
    monkeypatch.setattr(config.settings, "wecom_transfer_enabled", True)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post("/integrations/wecom/sync-users")).status_code == 403
        assert (await client.post("/integrations/wecom/sync-follow-relations")).status_code == 403
        body = {"handover_user_id": 2, "takeover_user_id": 3}
        assert (await client.get("/integrations/wecom/transfer-preview", params=body)).status_code == 403
        preview.assert_not_awaited()
        assert (await client.post("/integrations/wecom/transfer", json=body)).status_code == 403

        session.scalars.return_value = [2, 3]
        assert (await client.get("/integrations/wecom/transfer-preview", params=body)).status_code == 200
        preview.assert_awaited_once()
        permissions.add("wecom:transfer")
        outside_department = {**body, "item_assignees": {"customer:9": 4}}
        assert (await client.post("/integrations/wecom/transfer", json=outside_department)).status_code == 403

        permissions.remove("wecom:view")
        assert (await client.get("/integrations/wecom/transfer-preview", params=body)).status_code == 403
