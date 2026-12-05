import pytest
from starlette.requests import Request

from app.core.audit import AuditLog
from app.core.errors import AppError
from app.modules.customer.model import Contact, Customer
from app.modules.lead.model import Lead
from app.modules.lead.router import convert_lead
from app.modules.lead.schema import LeadConvert
from conftest import SyncSessionAsAsync, make_user


@pytest.mark.anyio
@pytest.mark.parametrize(
    "customer_type, customer_name, contact_name",
    [("企业", "晨光包装", "待补姓名"), ("个人", "张女士", "张女士")],
)
async def test_lead_conversion_uses_confirmed_customer_details(
    db_session, customer_type, customer_name, contact_name
):
    AuditLog.__table__.create(db_session.get_bind(), checkfirst=True)
    # 转客户前要查重，查重读 dedup_scoring 配置；这个用例只建了部分表，
    # 不补 system_settings 会在"查重"这一步报 no such table。
    from app.modules.settings.model import SystemSetting

    SystemSetting.__table__.create(db_session.get_bind(), checkfirst=True)
    lead = Lead(id=1, name="周转箱采购需求", mobile="13800000000")
    db_session.add(lead)
    db_session.commit()
    request = Request({"type": "http", "headers": []})
    user = make_user(101, permissions={"lead:convert"})
    session = SyncSessionAsAsync(db_session)
    from app.modules.lead.followers import add_lead_followers

    await add_lead_followers(session, lead.id, [101], source="creator")
    db_session.commit()

    for incomplete in (
        LeadConvert(customer_type=customer_type, customer_name="  "),
        LeadConvert(customer_name=customer_name),
    ):
        with pytest.raises(AppError) as error:
            await convert_lead(lead.id, incomplete, request, user, session)
        assert error.value.http_status == 422
        assert lead.converted_customer_id is None
        assert db_session.query(Customer).count() == 0

    result = await convert_lead(
        lead.id, LeadConvert(customer_type=customer_type, customer_name=f" {customer_name} "),
        request, user, session,
    )
    customer = db_session.get(Customer, result["data"]["customer_id"])
    assert (customer.name, customer.customer_type) == (customer_name, customer_type)
    if customer_type == "个人":
        # 个人客户就是本人：不建联系人，手机号记在客户档案上（2026-12-05）
        assert result["data"]["contact_id"] is None
        assert db_session.query(Contact).count() == 0
        assert customer.phone == lead.mobile
    else:
        contact = db_session.get(Contact, result["data"]["contact_id"])
        assert (contact.name, contact.mobile) == (contact_name, lead.mobile)
    assert lead.name == "周转箱采购需求"
    assert lead.converted_customer_id == customer.id
