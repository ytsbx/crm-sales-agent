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
    for key, value in dict(oa_oidc_enabled=True, oa_tenant_id="demo", oa_employee_view_enabled=False).items():
        monkeypatch.setattr(view.settings, key, value)
    user.sid = "demo"
    path = "/oa/employee"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        async def read():
            return await http.get(path+"/overview")
        assert (await read()).status_code == 403
        monkeypatch.setattr(view.settings, "oa_employee_view_enabled", True)
        assert (await read()).status_code == 403
        user.oa_identity = {"tenant_id":"wrong", "subject":"demo"}
        assert (await read()).status_code == 403
        user.oa_identity["tenant_id"] = "demo"
        monkeypatch.setattr(view.settings, "identity_platform_bindings_enabled", True)
        for invalid in (None, True, 0, "1"):
            user.oa_identity["platform_binding_revision"] = invalid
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
        for number, expected in (("Q1", ["Q1"]), ("Q2", []), ("Q%", [])):
            filtered = await http.get(path+"/overview", params={"quote_no": number})
            assert [r["quote_no"] for r in filtered.json()["data"]["quotes"]["items"]] == expected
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
    from app.modules.oa import oidc
    from app.modules.auth.model import LoginSession
    from app.modules.auth.session import open_session, issue_session_token
    from app.modules.user.model import Role, Permission, role_permissions, user_roles
    from app.core.errors import register_exception_handlers
    db, session = board
    for table in (User.__table__, Role.__table__, Permission.__table__, role_permissions,
                  user_roles, LoginSession.__table__):
        table.create(db.get_bind(), checkfirst=True)
    subject = str(uuid4())
    actor = User(id=101, username="demo", password_hash="x", name="demo", oa_user_id=subject, status="active")
    role = Role(id=2, name="demo", code="salesperson", status="active", data_scope="self")
    db.add_all([actor, role, Permission(id=1, name="demo", code="order:view")])
    db.execute(user_roles.insert().values(user_id=101, role_id=2))
    db.execute(role_permissions.insert().values(role_id=2, permission_id=1))
    await _seed(db, session, 1, owner=101, o_id=801)
    await _seed(db, session, 2, owner=102, o_id=802)
    for name, value in dict(oa_employee_view_enabled=True, oa_oidc_enabled=True,
                            oa_tenant_id="demo", oa_oidc_client_id="test", oa_oidc_bindings={},
                            identity_platform_bindings_enabled=False, oa_oidc_issuer="https://oa.invalid").items():
        monkeypatch.setattr(view.settings, name, value)
    checked = []
    async def check(proof):
        checked.append(proof["subject"])
    monkeypatch.setattr(oidc, "verify_remote_session", check)
    identity = dict(tenant_id="demo", subject=subject, client_id="test", issuer="https://oa.invalid",
                    sid="demo", auth_version=1)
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
        assert (await http.get(path)).status_code == 403
        from types import SimpleNamespace
        link = SimpleNamespace(account_id=101, revision=1)
        async def resolve(**kwargs):
            assert kwargs == {"subject": subject}
            return link
        monkeypatch.setattr(oidc.identity_platform, "resolve", resolve)
        monkeypatch.setattr(view.settings, "identity_platform_bindings_enabled", True)
        assert (await http.get(path)).status_code == 401
        identity["platform_binding_revision"] = 1
        login = await open_session(session, 101, oa_identity=identity)
        http.headers["Authorization"] = "Bearer " + issue_session_token(login, "demo")
        db.commit()
        async def down(proof):
            raise oidc.unavailable()
        monkeypatch.setattr(oidc, "verify_remote_session", down)
        assert (await http.get(path)).status_code == 503
        monkeypatch.setattr(oidc, "verify_remote_session", check)
        checked.clear()
        assert (await http.get(path+"?user_id=102")).json()["data"]["orders"]["items"][0]["order_no"] == "801"
        role.data_scope = "all"
        db.commit()
        assert len((await http.get(path)).json()["data"]["orders"]["items"]) == 2
        role.status = "disabled"
        db.commit()
        assert "orders" not in (await http.get(path)).json()["data"]
        assert checked == [subject]*3
        link = None
        db.commit()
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
    assert result["data"][0]["base_lines"] == ["1"]
    assert result["data"][0]["current_lines"] == ["2"]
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


@pytest.mark.anyio
async def test_employee_customer_source_and_permissions(board, monkeypatch):
    from app.modules.customer.model import Customer
    from app.modules.shipment.model import JstFreightBill
    from app.core.errors import register_exception_handlers
    from decimal import Decimal

    db, session = board
    for model in (User, CustomerFollower, Customer, JstFreightBill):
        model.__table__.create(db.get_bind(), checkfirst=True)
    from app.modules.order.jst_order_store import JstOrder
    from app.modules.order.jst_after_sales import import_after_sales
    from app.modules.order.jst_order_read import parse_after_sale_page
    db.add(JstOrder(order_id=901, ordered_at=NOW, synced_at=NOW,
                    payload=dict(amount="100", currency="CNY", status="Sent")))
    db.add_all([Customer(id=71, owner_id=101, name="A"), Customer(id=72, owner_id=102, name="B")])
    for i, owner, customer in [(1, 101, 71), (2, 101, 71), (3, 102, 72), (4, 101, None)]:
        ship = await _seed(db, session, i, owner=owner, o_id=901 if i <= 2 else 900+i)
        ship.customer_id = customer
    case = dict(o_id=901, as_id=123, type="普通退货", good_status="SELLER_RECEIVED",
                status="Confirmed", refund=45, items=[dict(sku_id="SKU-1", qty=0, r_qty=1)])
    cases = parse_after_sale_page(dict(code=0, page_index=1, has_next=False, datas=[case]), 1)
    await import_after_sales(session, cases["items"], captured_at=NOW)
    db.commit()
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(view.router)
    user = make_user(101, permissions=("order:view", "customer:view"))
    user.sid = "demo"
    user.oa_identity = dict(subject="x", tenant_id="demo", platform_binding_revision=3)
    app.dependency_overrides[get_db] = lambda: session
    app.dependency_overrides[get_current_user] = lambda: user
    for key, value in dict(oa_oidc_enabled=True, oa_employee_view_enabled=True, oa_tenant_id="demo",
                           identity_platform_bindings_enabled=True).items():
        monkeypatch.setattr(view.settings, key, value)
    monkeypatch.setattr(view, "today_business", lambda: NOW.date())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        url = "/oa/employee/customers"
        dates = "?start=2026-12-08&end=2026-12-09"
        data = (await http.get(url+dates)).json()["data"]
        assert [r["customer_id"] for r in data["items"]] == ["71"]
        assert data["unassigned"] is not None
        assert data["items"][0]["gross"] is None
        assert Decimal(data["refund_total"]) == 45
        assert Decimal(data["net_sales"]) == 55 + Decimal(data["unassigned"])
        detail = url+"/71/orders"+dates
        rows = (await http.get(detail)).json()["data"]["items"]
        assert [r["order_id"] for r in rows] == ["901", "901"]
        assert all("gross" in r and "cost" not in r and "freight" not in r for r in rows)
        assert sum(Decimal(r["net_sales"]) for r in rows) == Decimal(data["items"][0]["net_sales"]) == 55
        assert sum(Decimal(r["refund"]) for r in rows) == 45
        assert (await http.get(url+"/72/orders"+dates)).status_code == 404
        assert (await http.get(url+"?start=2026-12-08")).status_code == 422
        user.permissions = {"order:view", "customer:view", "price:manage"}
        assert "gross" in (await http.get(detail)).json()["data"]["items"][0]
        user.permissions = {"order:view"}
        assert (await http.get(detail)).status_code == 403


@pytest.mark.anyio
async def test_employee_routes_reject_service_credentials_without_caching(monkeypatch):
    from app.main import app
    from pydantic import SecretStr

    monkeypatch.setattr(view.settings, "oa_archive_token", SecretStr("test-archive"))
    monkeypatch.setattr(view.settings, "oa_employee_view_enabled", True)
    monkeypatch.setattr(view.settings, "identity_platform_bindings_enabled", True)

    async def isolated():
        yield None

    monkeypatch.setitem(app.dependency_overrides, get_db, isolated)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                           headers={"Authorization": "Bearer test-archive"}) as http:
        for path in ("overview", "sales-net", "customers", "customers/71/orders",
                     "quotes/1/comparison?base=1&current=2", "orders/801/shipment"):
            result = await http.get(view.settings.api_prefix+"/oa/employee/"+path)
            assert result.status_code == 401
            assert "no-store" in result.headers["cache-control"]
            assert result.headers["referrer-policy"] == "no-referrer"
