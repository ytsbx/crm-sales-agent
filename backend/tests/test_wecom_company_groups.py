"""企微待确认企业组：按公司聚合与整组关联/建档。"""

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select, text

from app.core.audit import AuditLog
from app.core.database import get_db
from app.core.deps import get_current_user
from app.core.errors import register_exception_handlers
from app.core.jsonio import DecimalJSONResponse
from app.modules.customer.model import Contact, Customer
from app.modules.wecom import router as routes
from app.modules.wecom.model import (
    WeComExternalContact,
    WeComFollowRelationship,
    WeComUser,
)
from conftest import SyncSessionAsAsync, follow_customer, make_user


def _prepare(db_session):
    for model in (
        AuditLog,
        WeComExternalContact,
        WeComFollowRelationship,
        WeComUser,
    ):
        model.__table__.create(db_session.get_bind(), checkfirst=True)
    # SQLite 不支持 PostgreSQL 的部分索引；默认建表会把「一个客户一个主联系人」
    # 误做成「一个客户只能有一个联系人」。测试里换成带 WHERE 的部分索引。
    db_session.execute(text("DROP INDEX IF EXISTS uq_contacts_primary_per_customer"))
    db_session.execute(
        text(
            "CREATE UNIQUE INDEX uq_contacts_primary_per_customer "
            "ON contacts(customer_id) WHERE is_primary AND deleted_at IS NULL"
        )
    )


def _app(actor, session):
    app = FastAPI(default_response_class=DecimalJSONResponse)
    register_exception_handlers(app)
    app.include_router(routes.router)
    app.dependency_overrides[get_current_user] = lambda: actor
    app.dependency_overrides[get_db] = lambda: session
    return app


@pytest.mark.anyio
async def test_company_group_lists_same_short_name_contacts_only(db_session):
    _prepare(db_session)
    db_session.add_all(
        [
            WeComExternalContact(
                id=31,
                external_userid="group-31",
                name="杨进勇",
                corp_name="安亚邦",
                normalize_status="pending",
            ),
            WeComExternalContact(
                id=32,
                external_userid="group-32",
                name="李名浩",
                corp_name="安亚邦",
                normalize_status="pending",
            ),
            WeComExternalContact(
                id=33,
                external_userid="personal-33",
                name="个人微信",
                normalize_status="pending",
            ),
        ]
    )
    db_session.commit()
    actor = make_user(101, permissions=("wecom:view",))
    session = SyncSessionAsAsync(db_session)
    app = _app(actor, session)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/integrations/wecom/unbound-company-groups")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["total"] == 1
    group = data["items"][0]
    assert group["label"] == "安亚邦"
    assert group["contact_count"] == 2
    assert {item["id"] for item in group["contacts"]} == {31, 32}
    assert group["hold_reason"] == "只有公司简称且存在同名记录，需人工确认"


@pytest.mark.anyio
async def test_company_group_batch_create_and_bind_are_gone(db_session):
    """整组建档 / 整组关联已停用（2026-12-05）：企微好友统一先生成线索。

    接口保留路由只为给旧调用一个明确的 410，而不是 404。
    """
    _prepare(db_session)
    db_session.add_all([
        WeComExternalContact(id=41, external_userid="group-41", name="杨进勇",
                             corp_name="安亚邦", normalize_status="pending"),
        WeComExternalContact(id=42, external_userid="group-42", name="李名浩",
                             corp_name="安亚邦", normalize_status="pending"),
        Customer(id=11, name="安亚邦（已有）", customer_type="企业", owner_id=101),
    ])
    db_session.flush()
    follow_customer(db_session, 11, 101)
    db_session.commit()
    actor = make_user(
        101, permissions=("wecom:view", "wecom:manage", "customer:create", "customer:update")
    )
    app = _app(actor, SyncSessionAsAsync(db_session))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for path, payload in (
            ("/integrations/wecom/unbound-company-groups/create-customer",
             {"contact_ids": [41, 42], "company_key": "安亚邦", "name": "安亚邦"}),
            ("/integrations/wecom/unbound-company-groups/bind-customer",
             {"contact_ids": [41, 42], "company_key": "安亚邦", "customer_id": 11}),
        ):
            response = await client.post(path, json=payload)
            assert response.status_code == 410, response.text
            assert "线索" in response.text
    assert db_session.query(Customer).count() == 1
