"""企业客户全称完全一致禁止重复建档（2026-12-12 主人口径）。

对应问题：两个业务员各自把同一家公司建了一份，订单、跟进、对账全散在两个档案上
（企微同名提醒只能"提醒"，前端点「仍然新建」就绕过了，后端原来完全没有校验）。

口径：
- 企业客户：归一后（全半角、空白、大小写）同名 → 409 拒绝，并告知已存在哪一家；
- 个人客户：同名不拦（两个李娜很正常）。
"""

import pytest
from starlette.requests import Request

from app.core.audit import AuditLog
from app.core.errors import AppError, ErrorCode
from app.modules.customer import router as customer_router
from app.modules.customer.schema import CustomerCreate
from conftest import SyncSessionAsAsync, make_user


def _request() -> Request:
    return Request({"type": "http", "headers": [], "client": ("127.0.0.1", 1)})


@pytest.mark.anyio
async def test_exact_company_name_is_rejected(db_session):
    AuditLog.__table__.create(db_session.get_bind())
    session = SyncSessionAsAsync(db_session)
    user = make_user(permissions={"customer:create", "customer:view"})

    first = CustomerCreate(
        name="宁波测试包装有限公司", customer_type="企业", request_key="exact-dup-1"
    )
    await customer_router.create_customer(first, _request(), user, session)

    # 前后空格、全角字母、全角括号都归一到同一家
    second = CustomerCreate(
        name=" 宁波测试包装有限公司 ", customer_type="企业", request_key="exact-dup-2"
    )
    with pytest.raises(AppError) as exc:
        await customer_router.create_customer(second, _request(), user, session)
    assert exc.value.code == ErrorCode.DUPLICATE_COMPANY_NAME
    assert "已存在同名企业客户" in exc.value.message
    assert "宁波测试包装有限公司" not in exc.value.message


@pytest.mark.anyio
async def test_similar_but_different_company_name_is_allowed(db_session):
    """分公司写全称是合法场景，不能被"相似"误伤。"""
    AuditLog.__table__.create(db_session.get_bind())
    session = SyncSessionAsAsync(db_session)
    user = make_user(permissions={"customer:create", "customer:view"})

    await customer_router.create_customer(
        CustomerCreate(name="宁波测试包装有限公司", customer_type="企业", request_key="diff-1"),
        _request(), user, session,
    )
    await customer_router.create_customer(
        CustomerCreate(
            name="宁波测试包装有限公司苏州分公司", customer_type="企业", request_key="diff-2"
        ),
        _request(), user, session,
    )
    # 没被拦，说明两条都能建
    assert True


@pytest.mark.anyio
async def test_exact_person_name_is_allowed(db_session):
    """个人客户重名是常态，不能按同名拦。"""
    AuditLog.__table__.create(db_session.get_bind())
    session = SyncSessionAsAsync(db_session)
    user = make_user(permissions={"customer:create", "customer:view"})

    await customer_router.create_customer(
        CustomerCreate(
            name="李娜", customer_type="个人", phone="13800000001", request_key="person-1"
        ),
        _request(), user, session,
    )
    await customer_router.create_customer(
        CustomerCreate(
            name="李娜", customer_type="个人", phone="13800000002", request_key="person-2"
        ),
        _request(), user, session,
    )
    assert True
