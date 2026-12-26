from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings as cfg
from app.modules.auth.model import LoginSession
from app.modules.auth.session import issue_session_token
from app.modules.oa import delegated_read as delegated, identity_platform
from tests.test_oa_approval_read import BASE, ISSUER, candidate

pytestmark = pytest.mark.anyio


@pytest.fixture
async def setup_access(candidate, monkeypatch, tmp_path):
    browser, engine, credentials, remote = candidate
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = tmp_path / "test.pem"
    pem.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                      serialization.NoEncryption()))
    monkeypatch.setattr(cfg, "oa_delegated_read_enabled", True)
    monkeypatch.setattr(cfg, "identity_platform_bindings_enabled", True)
    monkeypatch.setattr(cfg, "oa_delegated_read_key_file", str(pem))
    sid, headers = credentials[0]
    state = dict(binding=identity_platform.Binding(remote["claim_subject"], 1, 3),
                 method="oa_oidc", requests=[], failures=[], sso=0)
    stamp = datetime.now(UTC).isoformat()
    approval = dict(id=remote["crm"], title="询价", template_id=remote["form"],
                    template_code="key-account-product-inquiry", template_version=2, status="approved",
                    revision=7, round=2, submitted_at=stamp, updated_at=stamp, stage="done", pending_nodes=[],
                    fields={"private": "hidden"}, approval_opinion="同意",
                    approval_decision=dict(actor_name="测试审批员", decided_at=stamp, status="approved",
                                           opinion="同意", actor="hidden"))
    state["approval"] = approval

    async def resolve(**kwargs):
        return state["binding"]

    async def respond(self, request):
        if request.url.path.endswith("/session-check"):
            state["sso"] += 1
            return httpx.Response(200, json={"active": True, "current_version": 2})
        assert request.url.host == "oa.invalid" and request.url.path.startswith(delegated.ROOT)
        assert request.headers["Authorization"] == "Bearer s05-test"
        assert request.headers["X-OA-Client-ID"] == "crm-login"
        claims = jwt.decode(request.headers["X-OA-Employee-Assertion"], key.public_key(),
                            algorithms=["RS256"], audience=ISSUER + delegated.ROOT, issuer="crm-login")
        assert claims["target"] == request.url.raw_path.decode()
        assert claims["method"] == request.method == "GET"
        assert claims["auth_method"] == state["method"]
        assert claims["identity_verified"] is True and claims["binding_revision"] == 3
        assert claims["account_id"] == "1" and claims["sub"] == remote["claim_subject"]
        assert claims["tenant_id"] == cfg.oa_tenant_id
        assert claims["exp"] - claims["iat"] == 60
        assert claims["jti"] == request.headers["X-Request-ID"] and claims["jti"] not in state["requests"]
        state["requests"].append(claims["jti"])
        if state["failures"]:
            status, code = state["failures"].pop(0)
            return httpx.Response(status, json={"code":code,"message":"hidden"})
        if request.url.path == delegated.ROOT:
            return httpx.Response(200, json=dict(count=1, next=None, previous=None, results=[approval]))
        if request.url.path.endswith("/comments/"):
            assert request.url.query == b"page=2&page_size=20"
            return httpx.Response(200, json=dict(next=None, results=[dict(
                id=str(uuid4()), author=str(uuid4()), author_name="测试报价员", text="标准 36\n加大 52", created_at=stamp)]))
        return httpx.Response(200, json=approval)

    monkeypatch.setattr(identity_platform, "resolve", resolve)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)

    async def login(method, verified=True):
        state["method"] = method
        with Session(engine) as db:
            row = db.scalar(select(LoginSession).where(LoginSession.sid == sid))
            row.created_at = datetime.now(UTC) - timedelta(minutes=20)
            if method == "oa_oidc":
                row.oa_identity = {**row.oa_identity, "platform_binding_revision": 3}
            else:
                await delegated.pin_local_binding(row, method, verified=verified)
                assert row.oidc_identity is None
            headers["Authorization"] = "Bearer " + issue_session_token(row, "test")
            db.commit()

    return browser, headers, BASE+"/approvals/"+remote["crm"], login, state


@pytest.mark.parametrize("method", ["oa_oidc", "dingtalk", "password"])
async def test_delegated_flow(setup_access, method):
    client, headers, path, login, state = setup_access
    await login(method)
    async def get(url):
        return await client.get(url, headers=headers)
    assert (await get(BASE+"/approvals?template_code=key-account-product-inquiry")).status_code == 200
    response = await get(path)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert "hidden" not in response.text
    assert response.json()["data"]["approval_decision"]["actor_name"] == "测试审批员"
    assert response.json()["data"]["round"] == 2
    assert (await get(path+"/comments?page=2")).json()["data"]["results"][0]["text"] == "标准 36\n加大 52"
    assert bool(state["sso"]) == (method == "oa_oidc")
    assert (await get(path+"?account_id=2")).status_code == 400
    state["approval"]["id"] = str(uuid4())
    assert (await get(path)).status_code == 503
    n = len(state["requests"])
    state["binding"] = identity_platform.Binding(str(uuid4()), 1, 4)
    assert (await get(path)).status_code in (401,409)
    assert len(state["requests"]) == n


@pytest.mark.parametrize("method", ["oa_oidc", "dingtalk", "password"])
async def test_separate_legacy_app_is_not_used_for_discussion(setup_access, monkeypatch, method):
    """线上登录、原个人审批读取是两个应用。代理详情和评论均只用登录应用。"""
    client, headers, path, login, state = setup_access
    monkeypatch.setattr(cfg, "oa_approval_read_client_id", "legacy-personal-read")
    await login(method)
    for url in (path, path + "/comments?page=2"):
        assert (await client.get(url, headers=headers)).status_code == 200
    # OA 撤销应用许可后，不能使用旧应用再授权，也不能沿用刚读过的评论。
    state["failures"] = [(403, "approval_read_forbidden")]
    denied = await client.get(path + "/comments?page=2", headers=headers)
    assert denied.status_code == 403
    assert denied.json()["code"] != 40304 and "标准 36" not in denied.text
    assert len(state["requests"]) == 3


async def test_existing_local_session_needs_fresh_sign_in(candidate, setup_access, monkeypatch):
    """开关启用前的本地会话没有登录时绑定，刷新不能为它补发员工身份。"""
    client, headers, path, _, state = setup_access
    from app.core.audit import AuditLog

    _, engine, credentials, _ = candidate
    AuditLog.__table__.create(engine, checkfirst=True)
    with Session(engine) as db:
        row = db.scalar(select(LoginSession).where(LoginSession.sid == credentials[0][0]))
        row.oa_identity = None
        monkeypatch.setattr(cfg, "oa_delegated_read_enabled", False)
        await delegated.pin_local_binding(row, "password", verified=True)
        assert row.oa_identity is None
        headers["Authorization"] = "Bearer " + issue_session_token(row, "test")
        db.commit()
    monkeypatch.setattr(cfg, "oa_delegated_read_enabled", True)
    refreshed = await client.post("/api/v1/auth/refresh", headers=headers)
    assert refreshed.status_code == 200
    auth = {"Authorization": "Bearer " + refreshed.json()["data"]["access_token"]}
    result = await client.get(path, headers=auth)
    assert result.status_code == 403 and result.json()["code"] != 40304
    assert "重新登录" in result.json()["message"]
    assert not state["requests"]


async def test_shared_password_and_missing_binding(setup_access):
    client, headers, path, login, state = setup_access
    await login("password", False)
    assert (await client.get(path, headers=headers)).status_code == 403
    state["binding"] = None
    await login("dingtalk")
    assert (await client.get(path, headers=headers)).status_code == 403
    assert not state["requests"]


async def test_retry_and_fail_closed(setup_access):
    client, headers, path, login, state = setup_access
    await login("dingtalk")
    for error in [(401,"assertion_expired"), (409,"assertion_replayed")]:
        state["failures"] = [error]
        before = len(state["requests"])
        assert (await client.get(path, headers=headers)).status_code == 200
        assert len(state["requests"]) == before+2
    for status, code in [(401,"invalid_client"), (403,"approval_read_forbidden"),
                         (403,"identity_access_revoked"), (404,"approval_not_found"),
                         (409,"identity_binding_stale"), (503,"delegated_read_unavailable")]:
        state["failures"] = [(status, code)]
        response = await client.get(path, headers=headers)
        assert response.status_code == (503 if status == 401 else status)
        assert "hidden" not in response.text and response.json()["code"] != 40304


@pytest.mark.parametrize("shared", [True, False])
async def test_password_login_refresh_and_rebind(candidate, setup_access, monkeypatch, shared):
    from unittest.mock import AsyncMock
    from app.core.audit import AuditLog
    from app.core.security import hash_password
    from app.modules.contract import service as contracts
    from app.modules.dingtalk.service import SIGNUP_INITIAL_PASSWORD
    from app.modules.user.model import User
    client, _, path, _, state = setup_access
    state["method"] = "password"
    engine = candidate[1]
    AuditLog.__table__.create(engine, checkfirst=True)
    password = SIGNUP_INITIAL_PASSWORD if shared else str(uuid4())
    with Session(engine) as db:
        db.get(User,1).password_hash = hash_password(password)
        db.commit()
    monkeypatch.setattr(contracts, "notify_expiring_monthly", AsyncMock(return_value=False))
    response = await client.post("/api/v1/auth/login", json={"username":"user1","password":password})
    assert response.status_code == 200
    def auth(r):
        return {"Authorization": "Bearer " + r.json()["data"]["access_token"]}
    original = auth(response)
    response = await client.post("/api/v1/auth/refresh", headers=original)
    assert response.status_code == 200
    assert (await client.get(path, headers=original)).status_code == 401
    headers = auth(response)
    assert (await client.get(path, headers=headers)).status_code == (403 if shared else 200)
    state["binding"] = identity_platform.Binding(str(uuid4()), 1, 4)
    response = await client.post("/api/v1/auth/refresh", headers=headers)
    assert response.status_code == 200
    assert (await client.get(path, headers=auth(response))).status_code == (403 if shared else 409)
    assert len(state["requests"]) == (0 if shared else 1)
