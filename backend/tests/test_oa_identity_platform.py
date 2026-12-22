import hashlib
import hmac
import json
import time
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import settings
from app.core.errors import AppError
from app.modules.auth import router as auth
from app.modules.auth.model import LoginSession
from app.modules.auth.session import issue_session_token, load_active_session, open_session
from app.modules.dingtalk import router as admin
from app.modules.oa import client, identity_platform, oidc
from app.modules.user.model import Department, User
from fastapi import Request, Response
from tests.conftest import SyncSessionAsAsync

pytestmark = pytest.mark.anyio


def signed_request(purpose, timestamp):
    signature = hmac.new(b"synthetic-directory", f"{purpose}\n{timestamp}".encode(), hashlib.sha256).hexdigest()
    return Request({"type": "http", "headers": [(b"x-crm-timestamp", timestamp.encode()),
                                                (b"x-crm-signature", signature.encode())]})


@pytest.mark.parametrize("managed", [False, True])
async def test_service_directory_signature_and_projection(db_session, monkeypatch, managed):
    monkeypatch.setattr(settings, "identity_platform_bindings_enabled", managed)
    monkeypatch.setattr(settings, "oa_integration_secret", "synthetic-directory")
    subject = str(uuid4())
    db_session.add(Department(id=1, name="销售"))
    db_session.flush()
    db_session.add_all([
        User(id=17, name="合成甲", username="one", password_hash="secret", oa_user_id=subject,
             department_id=1, mobile="private"),
        User(id=18, name="合成乙", username="two", password_hash="secret", status="disabled"),
    ])
    db_session.flush()
    db = SyncSessionAsAsync(db_session)
    now = int(time.time())
    response = Response()
    result = await auth.oa_identity_accounts(signed_request("oa-crm-identity-accounts-v1", str(now)), response, db)
    assert response.headers["cache-control"] == "no-store"
    assert result["data"]["accounts"] == [
        {"id": "17", "name": "合成甲", "username": "one", "department": "销售",
         "active": True},
        {"id": "18", "name": "合成乙", "username": "two", "department": "",
         "active": False},
    ]
    assert db_session.get(User, 17).oa_user_id == subject
    for request in (signed_request("oa-crm-members-v1", str(now)),
                    signed_request("oa-crm-identity-accounts-v1", str(now - 91))):
        with pytest.raises(AppError) as rejection:
            await auth.oa_identity_accounts(request, Response(), db)
        assert rejection.value.http_status == 401


@pytest.fixture
def platform(db_session, monkeypatch):
    subject, historical, tenant = (str(uuid4()) for _ in range(3))
    issuer = "https://identity.invalid"
    for key, value in {
        "identity_platform_bindings_enabled": True, "oa_oidc_enabled": True, "oa_oidc_required": False,
        "oa_oidc_client_id": "crm-login", "oa_oidc_issuer": issuer, "oa_tenant_id": tenant,
        "oa_sso_service_token": SecretStr("synthetic-oidc-service"),
        "oa_oidc_bindings": {f"{issuer}|{tenant}|{subject}": 18},
    }.items():
        monkeypatch.setattr(settings, key, value)
    LoginSession.__table__.create(db_session.get_bind(), checkfirst=True)
    db_session.add_all([
        User(id=17, name="合成甲", username="one", password_hash="synthetic", oa_user_id=historical),
        User(id=18, name="合成乙", username="two", password_hash="synthetic", oa_user_id=subject),
    ])
    db_session.commit()
    value = {"subject": subject, "account_id": "17", "revision": 2}
    state = {"code": 200, "binding": value, "session_active": True, "calls": []}

    async def serve(_, request):
        assert request.url.host == "identity.invalid"
        assert request.headers["authorization"] == "Bearer synthetic-oidc-service"
        assert request.headers["x-request-id"]
        body = json.loads(request.content)
        assert body["client_id"] == "crm-login"
        state["calls"].append((request.url.path, body))
        if request.url.path == "/api/v1/sso/session-check":
            assert body["subject"] == subject and body["tenant_id"] == tenant
            return httpx.Response(200, json={"active": state["session_active"], "current_version": 7})
        assert request.url.path == "/api/v1/identity-platform/bindings/resolve/"
        return httpx.Response(state["code"], json=state["binding"])

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", serve)
    identity = dict(issuer=issuer, tenant_id=tenant, client_id="crm-login", subject=subject,
                    auth_version=7, sid=str(uuid4()))
    return SyncSessionAsAsync(db_session), identity, state


async def test_platform_session_revisions_and_old_local_ids_are_not_authority(db_session, platform):
    db, identity, state = platform
    assert await oidc.check_session(db, identity, establish=True) == 17
    assert identity["platform_binding_revision"] == 2
    assert [path for path, _ in state["calls"]] == [
        "/api/v1/identity-platform/bindings/resolve/", "/api/v1/sso/session-check",
    ]
    user = db_session.get(User, 17)
    actor = SimpleNamespace(id=17, oa_identity=identity)
    assert str(await client.resolve_applicant(user, actor=actor)) == identity["subject"]
    assert state["calls"][-1][1] == {"client_id": "crm-login", "account_id": "17"}
    assert await client.owns_approval(user, SimpleNamespace(created_by=17, originator_user_id=user.oa_user_id),
                                      actor=actor) is False

    row = await open_session(db, 17, oa_identity=identity)
    token_id = issue_session_token(row, "合成甲")
    assert token_id
    sid, jti = row.sid, row.token_id
    await db.commit()
    assert (await load_active_session(db, sid, 17, token_id=jti)).sid == sid
    state["code"] = 503
    with pytest.raises(AppError) as unavailable:
        await load_active_session(db, sid, 17, token_id=jti)
    assert unavailable.value.http_status == 503
    assert row.status == "active"
    state["code"] = 200
    state["binding"]["revision"] = 3
    with pytest.raises(AppError) as raced:
        await client.resolve_applicant(user, actor=actor)
    assert raced.value.http_status == 401
    with pytest.raises(AppError) as stale:
        await load_active_session(db, sid, 17, token_id=jti)
    assert stale.value.http_status == 401 and row.status == "revoked"
    state["code"] = 404
    assert await client.resolve_applicant(user) is None
    with pytest.raises(AppError) as unbound:
        await oidc.check_session(db, identity, establish=True)
    assert unbound.value.http_status == 401


async def test_department_authority_follows_live_binding(db_session, platform):
    from app.modules.user.service import update_user

    db, _, state = platform
    account = db_session.get(User, 17)
    db_session.add(Department(id=4, name="CRM 销售"))
    db_session.flush()
    with pytest.raises(AppError, match="部门以天初 OA 为准"):
        await update_user(db, account, {"department_id": 4})
    state["code"] = 404
    await update_user(db, account, {"department_id": 4})
    assert account.department_id == 4


async def test_invalid_binding_responses_fail_closed(platform):
    _, identity, state = platform
    correct = state["binding"].copy()
    for invalid in ({"account_id": "017"}, {"subject": str(uuid4())}, {"revision": False}, {"revision": 0}):
        state["binding"] = {**correct, **invalid}
        with pytest.raises(AppError) as err:
            await identity_platform.resolve(subject=identity["subject"])
        assert err.value.http_status == 503


async def test_managed_mode_rejects_local_write_and_legacy_ticket(platform):
    db, _, _ = platform
    request = Request({"type": "http", "headers": []})
    actor = SimpleNamespace(id=17)
    for operation in (
        lambda: admin.set_oa_binding(17, admin.OaUserBinding(oa_user_id=None), request, actor, db),
        lambda: admin.provision_oa_user(
            admin.OaUserCreate(oa_user_id=uuid4(), username="new", password="synthetic"), request, actor, db),
        lambda: auth.oa_exchange(SimpleNamespace(ticket="legacy"), request, db),
        lambda: admin.sync_dingtalk_users(request, actor, db),
    ):
        with pytest.raises(AppError) as error:
            await operation()
        assert error.value.http_status in (401, 403)
    with pytest.raises(AppError) as old_oa_signin:
        await auth.dingtalk_oa_authorize(request, "a" * 43)
    assert old_oa_signin.value.http_status == 410
    finish = await auth._oa_dingtalk_callback("oa-bind." + "a" * 43 + ".old", "browser", "code", db)
    assert finish.status_code == 303


@pytest.mark.parametrize("required", [False, True])
async def test_managed_identity_keeps_legacy_login_until_cutover(db_session, platform, monkeypatch, required):
    db, _, state = platform
    monkeypatch.setattr(settings, "identity_platform_bindings_enabled", False)
    legacy = await open_session(db, 17)
    issue_session_token(legacy, "合成甲")
    sid, jti = legacy.sid, legacy.token_id
    await db.commit()
    assert (await load_active_session(db, sid, 17, token_id=jti)).sid == sid

    monkeypatch.setattr(settings, "identity_platform_bindings_enabled", True)
    monkeypatch.setattr(settings, "oa_oidc_required", required)
    assert (await auth.oidc_mode())["data"]["required"] is required
    if not required:
        assert (await load_active_session(db, sid, 17, token_id=jti)).sid == sid
        monkeypatch.setattr(settings, "dingtalk_app_key", "test")
        monkeypatch.setattr(settings, "dingtalk_app_secret", "test")
        monkeypatch.setattr(settings, "dingtalk_login_off", False)
        assert settings.dingtalk_login_ready
        assert await open_session(db, 17)
        assert not state["calls"]
        return
    request = Request({"type": "http", "scheme": "https", "path": "/api/v1/auth/dingtalk/callback",
                       "headers": [(b"host", b"crm.invalid")]})
    for endpoint in (
        lambda: auth.login(SimpleNamespace(username="one", password="synthetic"), request, db),
        lambda: auth.dingtalk_authorize(request, Response()),
        lambda: auth.dingtalk_exchange(SimpleNamespace(ticket="legacy"), db),
    ):
        with pytest.raises(AppError) as rejected:
            await endpoint()
        assert rejected.value.http_status == 403
    callback = await auth.dingtalk_callback(request, code="legacy", state="legacy", session=db)
    assert callback.status_code == 303 and callback.headers["location"].startswith("https://crm.invalid/login?")
    with pytest.raises(AppError) as rejected:
        await load_active_session(db, sid, 17, token_id=jti, for_refresh=True)
    assert rejected.value.http_status == 401
    assert db_session.get(LoginSession, legacy.id).status == "revoked"
    assert not state["calls"]


async def test_managed_history_keeps_recorded_names_without_local_dingtalk_lookup(platform):
    from app.modules.contract.support import named_history

    history = {"result": {"payload": {"tasks": [{"userId": "old"}, {"userId": "known", "userName": "记录姓名"}]}}}
    assert await named_history(None, history) == history


def test_required_oa_login_checks_prerequisites():
    from app.core.config import Settings
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="OA_OIDC_ENABLED"):
        Settings(_env_file=None, oa_oidc_enabled=False, oa_oidc_required=True)
    cfg = Settings(_env_file=None, identity_platform_bindings_enabled=True, oa_oidc_required=False)
    assert not cfg.requires_oa_login


async def test_concurrent_oa_verification_shares_only_pending_call():
    import asyncio

    reached = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def fetch():
        calls.append(1)
        reached.set()
        await release.wait()
        raise oidc.unavailable()

    first = asyncio.create_task(identity_platform.share_in_flight(("test-session", "a"), fetch))
    await reached.wait()
    second = asyncio.create_task(identity_platform.share_in_flight(("test-session", "a"), fetch))
    await asyncio.sleep(0)
    release.set()
    outcomes = await asyncio.gather(first, second, return_exceptions=True)
    assert all(x.http_status == 503 for x in outcomes)
    assert len(calls) == 1
    with pytest.raises(AppError):
        await identity_platform.share_in_flight(("test-session", "a"), fetch)
    assert len(calls) == 2


async def test_local_binding_two_devices_and_oa_revocation(platform, monkeypatch):
    db, identity, state = platform
    monkeypatch.setattr(settings, "identity_platform_bindings_enabled", False)
    a = await open_session(db, 18, oa_identity=identity)
    b = await open_session(db, 18, oa_identity=dict(identity, sid=str(uuid4())))
    await db.commit()
    inactive = {identity["sid"]}

    async def check(_, request):
        sid = json.loads(request.content)["sid"]
        return httpx.Response(200, json={"active": sid not in inactive, "current_version": 7})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", check)
    with pytest.raises(AppError):
        await load_active_session(db, a.sid, 18)
    assert a.status == "revoked"
    assert (await load_active_session(db, b.sid, 18)).status == "active"
    inactive.add(b.oa_identity["sid"])
    with pytest.raises(AppError):
        await load_active_session(db, b.sid, 18)
    assert b.status == "revoked"
