"""Exercise the main app with scoped configuration and synthetic CRM rows."""

from contextlib import asynccontextmanager

from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
import pytest

from app.core.config import Settings
from app.modules.oa import archive_access, metric_router
from app.modules.oa.result_archive import history
from app.modules.user.model import Permission, Role, User, role_permissions, user_roles
from scripts.publish_oa_archive import MetricPublication, publish
from test_shipment_board import DAY8, DAY9, NOW, _seed, board


@pytest.mark.anyio
async def test_configured_main_app_archive(board, monkeypatch):
    from app.core import database
    from app.main import app

    db, session = board
    for table in (history, Role.__table__, Permission.__table__, role_permissions, user_roles):
        table.create(db.get_bind(), checkfirst=True)
    reader = User(id=8, username="demo-reader", name="示例", password_hash="fixture", status="active")
    role = Role(id=3, code="admin", name="测试角色", data_scope="all", status="active")
    db.add_all([reader, role, Permission(id=1, code="customer:view", name="示例查看"),
                Permission(id=2, code="order:view", name="订单查看")])
    db.execute(user_roles.insert().values(user_id=8, role_id=3))
    db.execute(role_permissions.insert(), [dict(role_id=3, permission_id=i) for i in (1, 2)])
    await _seed(db, session, 1, owner=8, pay_amount="100")

    @asynccontextmanager
    async def sessions():
        yield session

    token = "synthetic-archive-test-token-0000001"
    scope = dict(metrics=dict(entity_ref="company", period_start=DAY8.date(),
                 period_end=DAY9.date(), rule_version=1, purpose="display"),
                 metric_reader_id=8, orders=["900"], order_reader_id=8)
    config = Settings(oa_archive_enabled=True, oa_tenant_id="demo", oa_archive_token=SecretStr(token),
                      oa_archive_scope=scope)
    grant = archive_access.configured_grant(config)
    parameters = grant.metrics.model_dump(mode="json")
    headers = {"X-Request-ID": "demo", "Authorization": "Bearer " + token}
    monkeypatch.setattr(database, "SessionLocal", sessions)
    monkeypatch.setitem(app.dependency_overrides, metric_router.metric_access, metric_router.metric_access)
    monkeypatch.setattr(app.state, "oa_archive", None, raising=False)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers=headers) as client:
        metric = "/integration/v1/metrics/sales_net"
        order = "/integration/v1/commercial-fulfillments/900?from_revision=0"
        quote = "/integration/v1/quote-comparisons/Q1?base_version=1&current_version=2&purpose=display"
        assert (await client.get(metric, params=parameters)).status_code == 403
        assert (await client.get(order)).json()["error_code"] == "CAPABILITY_DISABLED"
        assert (await client.get(quote)).json()["error_code"] == "CAPABILITY_DISABLED"
        archive_access.configure_archive_access(app, config)
        assert (await client.get(metric, params=parameters)).status_code == 404
        assert (await client.get(order)).json()["error_code"] == "EVIDENCE_REQUIRED"
        assert (await client.get(order, headers={"Authorization": "Bearer wrong"})).status_code == 401
        result = await publish(session, grant, MetricPublication(as_of=NOW, evidence_refs=("DEMO-JST-1",)))
        db.commit()
        response = await client.get(metric, params=parameters)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert response.json() == result.model_dump(mode="json")
        assert result.value == "100.0000"
        assert (await client.get(metric, params={**parameters, "purpose": "payroll"})).status_code == 403
        role.data_scope = "self"
        db.commit()
        assert (await client.get(metric, params=parameters)).status_code == 403
        assert (await client.get(order)).status_code == 403


def test_config_rejects_task_credentials_and_unbound_scope():
    token = SecretStr("synthetic-shared-service-token-01234")
    config = Settings(oa_archive_enabled=True, oa_tenant_id="demo", oa_archive_token=token,
                      oa_task_lookup_token=token, oa_archive_scope={"orders": ["900"]})
    with pytest.raises(RuntimeError, match="独立"):
        archive_access.configured_grant(config)
    config.oa_task_lookup_token = SecretStr("")
    with pytest.raises(RuntimeError, match="授权范围"):
        archive_access.configured_grant(config)
