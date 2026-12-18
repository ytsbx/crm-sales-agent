"""B21-13：手动打样创建同请求键幂等（双击/弱网重试不重复建）。"""
import asyncio

from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import Session
from starlette.requests import Request

from app.core.audit import AuditLog
from app.modules.approval.model import ApprovalDefinition, ApprovalInstance
from app.modules.product.model import Sku
import pytest
from pydantic import ValidationError
from app.modules.customer.model import Customer, CustomerFollower
from app.modules.sample import router as sample_router
from app.modules.sample.model import SampleItem, SampleRequest, SampleShipment
from app.modules.sample.schema import SampleCreate
from app.modules.user.model import Permission, Role, User, role_permissions, user_roles
from tests.conftest import (
    SyncSessionAsAsync,
    _register_sqlite_bigint_as_integer,
    make_user,
)


def test_manual_sample_create_same_request_key_is_idempotent(monkeypatch):
    from unittest.mock import AsyncMock
    monkeypatch.setattr(sample_router.notification_service, "dispatch_after_commit", AsyncMock())
    _register_sqlite_bigint_as_integer()
    engine = create_engine("sqlite+pysqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def _prep(dbapi_connection, _record):  # noqa: ARG001
        dbapi_connection.isolation_level = None
        dbapi_connection.create_function("LEAST", 2, lambda a, b: min(a, b), deterministic=True)
        dbapi_connection.create_function("GREATEST", 2, lambda a, b: max(a, b), deterministic=True)

    @event.listens_for(engine, "begin")
    def _begin(conn):
        conn.exec_driver_sql("BEGIN")

    for table in (
        User.__table__, Customer.__table__, CustomerFollower.__table__, SampleRequest.__table__, SampleItem.__table__,
        SampleShipment.__table__, ApprovalInstance.__table__, AuditLog.__table__,
        Role.__table__, Permission.__table__,
        user_roles, role_permissions,
    ):
        table.create(engine, checkfirst=True)

    manager = make_user(101, permissions=("sample:manage", "sample:view"))
    request = Request({"type": "http", "headers": []})
    with Session(engine, expire_on_commit=False) as raw:
        raw.add_all([
            User(id=101, name="负责人", username="owner", password_hash="fixture"),
            Customer(id=1, name="客户", owner_id=101),
        ])
        raw.flush()
        # 兼容桥已按 owner_id 自动补了跟进人，不再重复插。
        raw.commit()
        session = SyncSessionAsAsync(raw)

        async def _run():
            first = await sample_router.create_sample(
                SampleCreate(customer_id=1, request_key="idem-key-1", items=[]), request, manager, session
            )
            second = await sample_router.create_sample(
                SampleCreate(customer_id=1, request_key="idem-key-1"), request, manager, session
            )
            return first, second

        first, second = asyncio.run(_run())
        assert first["data"]["items"] == []
        assert first["data"]["id"] == second["data"]["id"]
        assert raw.scalar(select(func.count()).select_from(SampleRequest)) == 1
        raw.commit()
        for model in (Sku, ApprovalDefinition):
            model.__table__.create(engine, checkfirst=True)
        raw.add_all([Sku(id=i, product_id=1, sku_code=f"SKU-{i}", name=f"商品{i}") for i in (1, 2)])
        raw.commit()
        direct = SampleCreate(customer_id=1, request_key="stock-shipment",
            items=[{"sku_id": 1, "quantity": 2}, {"sku_id": 2, "quantity": 1}],
            direct_shipment={"recipient": "测试收件人", "payer": "company", "shipping_fee": "12.50"})
        for _ in range(2):
            result = asyncio.run(sample_router.create_sample(direct, request, manager, session))["data"]
            assert result["status_label"] == "待寄样审批"
            assert not result["is_custom"] and result["made_at"] is None
            assert result["source_context"] == {"type": "direct_shipment"}
            assert result["ship_approval"]["shipping_fee"] == "12.50"
            assert len(result["items"]) == 2
        assert raw.query(ApprovalInstance).one().business_id == result["id"]
        assert raw.query(SampleRequest).count() == 2
    engine.dispose()


@pytest.mark.parametrize("items", [[], [{"item_name":"手写新品"}], [{"sku_id":1, "inquiry_id":5}],
                                    [{"sku_id":1, "quantity":0}]])
def test_stock_shipment_requires_existing_sku(items):
    with pytest.raises(ValidationError):
        SampleCreate(customer_id=1, items=items, direct_shipment={"recipient":"测试", "payer":"customer"})
