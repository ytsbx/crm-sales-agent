from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest

from app.core.database import get_db
from app.core.deps import get_current_user
from app.modules.customer.model import CustomerFollower
from app.modules.oa import employee_view as view
from app.modules.quote.model import Quote, QuoteVersion, QuoteItem
from app.modules.user.model import User
from conftest import make_user
from test_shipment_board import board, NOW, _seed


@pytest.mark.anyio
async def test_employee_live_scope(board, monkeypatch):
    db, session = board
    for model in (User, CustomerFollower, Quote, QuoteVersion, QuoteItem):
        model.__table__.create(db.get_bind(), checkfirst=True)
    app = FastAPI()
    app.include_router(view.router)
    user = make_user(101, permissions=("order:view", "quote:view", "customer:view"))
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db] = lambda: session
    for key, value in dict(oa_oidc_enabled=True, oa_tenant_id="demo", oa_employee_view_enabled=False,
                           identity_platform_bindings_enabled=False).items():
        monkeypatch.setattr(view.settings, key, value)
    user.sid = "demo"
    path = "/oa/employee"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        async def read():
            return await http.get(path+"/overview")
        assert (await read()).status_code == 403
        monkeypatch.setattr(view.settings, "oa_employee_view_enabled", True)
        assert (await read()).status_code == 403
        user.oa_identity = {"tenant_id": "wrong", "subject": "demo", "platform_binding_revision": 1}
        assert (await read()).status_code == 403
        monkeypatch.setattr(view.settings, "identity_platform_bindings_enabled", True)
        assert (await read()).status_code == 403
        user.oa_identity["tenant_id"] = "demo"
        del user.oa_identity["platform_binding_revision"]
        assert (await read()).status_code == 403
        user.oa_identity["platform_binding_revision"] = 1
        assert (await read()).json()["data"]["orders"]["items"] == []
        for i, owner in enumerate((101,102,102),1):
            await _seed(db, session, i, owner=owner, o_id=800+i)
            db.add(Quote(id=i, quote_no=f"Q{i}", customer_id=i, current_version_id=i, owner_id=owner,
                         status="draft" if i==3 else "accepted"))
            db.add(QuoteVersion(id=i, quote_id=i, version_no=1, created_by=owner, created_at=NOW,
                                approval_status="not_submitted" if i==3 else "approved"))
        db.commit()
        result = await read()
        assert "no-store" in result.headers["cache-control"]
        rows = result.json()["data"]
        assert [r["order_no"] for r in rows["orders"]["items"]] == ["801"]
        assert [r["quote_no"] for r in rows["quotes"]["items"]] == ["Q1"]
        assert "unit_cost" not in result.text and "receiver" not in result.text
        url = path+"/quotes/1/comparison?base=1&current=2"
        assert (await http.get(url)).status_code == 403
        user.data_scope = "all"
        rows = (await read()).json()["data"]
        assert len(rows["orders"]["items"]) == 3
        assert len(rows["quotes"]["items"]) == 2
        period = path+"/sales-net?start=2026-12-08&end=2026-12-09"
        monkeypatch.setattr(view, "today_business", lambda: NOW.date())
        assert (await http.get(period)).json()["data"]["value"] is not None
        user.permissions = set()
        rows = (await read()).json()["data"]
        assert "orders" not in rows and "quotes" not in rows and not rows["can_sales"]
        assert (await http.get(period)).status_code == 403
        assert (await http.get(path+"/orders/801/shipment")).status_code == 403
        user.oa_identity = None
        assert (await read()).status_code == 403


@pytest.mark.anyio
async def test_real_session_rechecks_oa_and_roles(board, monkeypatch):
    from uuid import uuid4
    from app.modules.oa import identity_platform, oidc
    from app.modules.auth.model import LoginSession
    from app.modules.auth.session import open_session, issue_session_token
    from app.modules.user.model import Role, Permission, role_permissions, user_roles
    from app.core.errors import register_exception_handlers
    db, session = board
    for table in (User.__table__, Role.__table__, Permission.__table__, role_permissions,
                  user_roles, LoginSession.__table__):
        table.create(db.get_bind(), checkfirst=True)
    employee_subject = str(uuid4())
    actor = User(id=101, username="demo", password_hash="x", name="demo", oa_user_id=employee_subject, status="active")
    role = Role(id=2, name="demo", code="salesperson", status="active", data_scope="self")
    db.add_all([actor, role, Permission(id=1, name="demo", code="order:view")])
    db.execute(user_roles.insert().values(user_id=101, role_id=2))
    db.execute(role_permissions.insert().values(role_id=2, permission_id=1))
    await _seed(db, session, 1, owner=101, o_id=801)
    await _seed(db, session, 2, owner=102, o_id=802)
    for name, value in dict(oa_employee_view_enabled=True, oa_oidc_enabled=True,
                            oa_tenant_id="demo", oa_oidc_client_id="test", oa_oidc_bindings={},
                            identity_platform_bindings_enabled=True, oa_oidc_issuer="https://oa.invalid").items():
        monkeypatch.setattr(view.settings, name, value)
    binding = identity_platform.Binding(subject=employee_subject, account_id=101, revision=1)

    async def resolve(*, subject):
        assert subject == employee_subject
        return binding

    monkeypatch.setattr(identity_platform, "resolve", resolve)
    checked = []
    async def check(proof):
        checked.append(proof["subject"])
    monkeypatch.setattr(oidc, "verify_remote_session", check)
    identity = dict(tenant_id="demo", subject=employee_subject, client_id="test", issuer="https://oa.invalid",
                    sid="demo", auth_version=1, platform_binding_revision=1)
    login = await open_session(session, 101, oa_identity=identity)
    token = issue_session_token(login, "demo")
    db.commit()
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(view.router)
    app.dependency_overrides[get_db] = lambda: session
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                           headers={"Authorization":"Bearer "+token}) as http:
        path = "/oa/employee/overview"
        assert (await http.get(path+"?user_id=102")).json()["data"]["orders"]["items"][0]["order_no"] == "801"
        role.data_scope = "all"
        db.commit()
        assert len((await http.get(path)).json()["data"]["orders"]["items"]) == 2
        role.status = "disabled"
        db.commit()
        assert "orders" not in (await http.get(path)).json()["data"]
        assert checked == [employee_subject] * 3
        binding = None
        assert (await http.get(path)).status_code == 401
        assert login.status == "revoked"


@pytest.mark.anyio
async def test_new_version_and_order_without_object_grants(board):
    from app.core.audit import AuditLog
    from app.modules.quote.jst_order_submit import VERIFIED, CANCELLED
    db, session = board
    for model in (CustomerFollower, Quote, QuoteVersion, QuoteItem):
        model.__table__.create(db.get_bind(), checkfirst=True)
    user = make_user(101, permissions=("quote:view","order:view","price:manage"))
    quote = Quote(id=1, quote_no="Q1", customer_id=1, current_version_id=1, owner_id=101, status="accepted")
    db.add(quote)
    for version in (1, 2):
        db.add(QuoteVersion(id=version, quote_id=1, version_no=version, created_at=NOW, approval_status="approved"))
        db.add(QuoteItem(id=version, quote_version_id=version, sku_id=1, sku_code_snapshot="ABC",
                         spec_snapshot="10cm", unit_snapshot="件", cost_present_snapshot=True,
                         cost_complete_snapshot=True, cost_snapshot=12+version))
        quote.current_version_id = version
        db.commit()
        result = await view.quotes(session,user,[101],1,20)
        assert result["items"][0]["version"] == version
    for action, expected in [(VERIFIED,"已下单 · 待出库"),(CANCELLED,"订单已取消")]:
        db.add(AuditLog(business_type="quote", business_id=1, action=action,
                        after_data={"version_id":2, "order_id":"991"}))
        db.commit()
        row = (await view.quotes(session,user,[101],1,20))["items"][0]
        assert row["order_progress"] == expected
    result = await view.compare(1,1,2,user,session)
    assert result["data"][0]["comparison"]["current"]["unit_cost"] == "14.0000"
    assert not result["data"][0]["comparison"]["comparable"]
    user.permissions = {"quote:view"}
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        await view.compare(1,1,2,user,session)
    assert exc.value.status_code == 403
    assert (await view.quotes(session,user,[101],1,20))["items"][0]["order_progress"] is None


@pytest.mark.anyio
async def test_shipment_detail_uses_live_owner_and_lines(board):
    from fastapi import HTTPException
    from app.modules.order.jst_order_read import parse_page
    from app.modules.order.jst_order_store import import_orders
    db, session = board
    raw = dict(o_id=900, shop_id=1, shop_name="线下批发", status="Sent",
               order_date="2026-12-06 10:00:00", items=[dict(oi_id=1, sku_id="X", qty=5, unit="个")])
    records = parse_page(dict(code=0, page_index=1, has_next=False, orders=[raw]), 1)["items"]
    await import_orders(session, records, captured_at=NOW, offline_shop_ids=set())
    user = make_user(101, permissions=("order:view",))
    for i, qty in ((1,2),(2,3)):
        batch = await _seed(db, session, i, owner=101, o_id=900,
                            items=[dict(oi_id=1, ioi_id=i, sku_id="X", qty=qty, unit="个", sale_amount=100)])
        result = await view.shipment(900,user,session)
        assert float(result["data"][0]["shipped"]) == (2 if i==1 else 5)
    batch.sales_owner_id = 102
    db.commit()
    with pytest.raises(HTTPException) as exc:
        await view.shipment(900,user,session)
    assert exc.value.status_code == 404
