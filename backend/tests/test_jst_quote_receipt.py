import pytest
from app.core.audit import AuditLog
from app.modules.order.jst_order_store import JstOrder
from app.modules.order.router import get_jst_order_detail
from app.modules.quote.jst_order_submit import confirmed_order_ids, VERIFIED
from app.modules.quote.router import get_version
from tests.conftest import make_user
from tests.test_quote_sandbox_order import local, source_case, accounts

@pytest.mark.anyio
async def test_quote_to_unshipped_order(local):
    db, session, _ = local
    JstOrder.__table__.create(db.get_bind(), checkfirst=True)
    db.add(AuditLog(business_type="quote", business_id=20, action=VERIFIED, after_data={
        "order_id": "55", "version_id": 20, "customer_id": 1, "shop_id": "123",
        "staff_name": "测试业务员", "so_id": "CRM-Q20-V20", "pay_amount": "32.00",
        "items": [{"sku_id": "QA-1", "name": "测试商品", "qty": 3}],
    }))
    db.commit()
    user = make_user(1, permissions=("quote:view", "order:view"), data_scope="all")
    assert await confirmed_order_ids(session, {20: 19}) == {}
    quote = (await get_version(20, user, session))["data"]
    assert quote["submitted_jst_order_id"] == "55"
    order = (await get_jst_order_detail(55, user, session))["data"]
    assert order["source_quote_id"] == 20 and order["items"][0]["quantity"] == "3"
    assert order["shipments"] == [] and order["amount"] == "32.00"
