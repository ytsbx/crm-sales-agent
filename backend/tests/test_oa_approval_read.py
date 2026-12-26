import time
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from base64 import urlsafe_b64encode
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import httpx2
import jwt
import pytest
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import deps
from app.core.config import settings as cfg
from app.core.database import get_db
from app.main import app
from app.modules.auth.model import LoginSession, SESSION_REVOKED
from app.modules.auth.session import issue_session_token, open_session
from app.modules.oa import approval_read, oidc
from app.modules.oa.approval_read_state import ApprovalReadState
from app.modules.user.model import User
from tests.conftest import SyncSessionAsAsync, make_engine

pytestmark = pytest.mark.anyio
BASE = "/api/v1/oa/approval-read"
ISSUER = "https://oa.invalid"
OA_BEARER = "test-read-access-token"


@pytest.fixture
async def candidate(monkeypatch):
    tenant, alice, bob = (str(uuid4()) for _ in range(3))
    for setting, value in {
        "oa_oidc_enabled": True,
        "oa_oidc_required": False,
        "oa_oidc_issuer": ISSUER,
        "oa_tenant_id": tenant,
        "oa_oidc_client_id": "crm-login",
        "oa_oidc_client_secret": SecretStr("test-client-secret"),
        "oa_oidc_callback": "https://crm.invalid/sso/callback",
        "oa_sso_service_token": SecretStr("s05-test"),
        "oa_oidc_bindings": {},
        "oa_approval_read_enabled": True,
        "oa_approval_read_client_id": "crm-login",
        "oa_approval_read_client_secret": SecretStr("test-client-secret"),
        "oa_approval_read_encryption_key": SecretStr(Fernet.generate_key().decode()),
        "oa_approval_read_callback": "https://crm.invalid/sso/callback",
    }.items():
        monkeypatch.setattr(cfg, setting, value)

    async def roles(*_):
        return [], set()

    monkeypatch.setattr(deps, "get_user_roles_and_permissions", roles)
    engine = make_engine()
    LoginSession.__table__.create(engine)
    ApprovalReadState.__table__.create(engine)
    with Session(engine) as db:
        db.add_all([User(id=i, name=f"User {i}", username=f"user{i}", password_hash="synthetic",
                         oa_user_id=subject) for i, subject in ((1, alice), (2, bob))])
        db.flush()
        credentials = []
        for user_id, subject in ((1, alice), (1, alice), (2, bob)):
            identity = dict(issuer=ISSUER, tenant_id=tenant, subject=subject,
                            sid=str(uuid4()), client_id="crm-login", auth_version=2)
            row = await open_session(SyncSessionAsAsync(db), user_id, oa_identity=identity)
            credentials.append((row.sid, {"Authorization": "Bearer " + issue_session_token(row, str(user_id))}))
        db.commit()

    async def fresh_session():
        with Session(engine) as db:
            yield SyncSessionAsAsync(db)

    monkeypatch.setitem(app.dependency_overrides, get_db, fresh_session)
    remote = dict(form=str(uuid4()), native=str(uuid4()), crm=str(uuid4()), foreign=str(uuid4()),
                  token_calls=0, read_calls=0, read_status=200, claim_version=1,
                  claim_subject=alice, scope=approval_read.SCOPE)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)

    def record(approval_id):
        stamp = datetime.now(UTC).isoformat()
        return dict(id=approval_id, title="合成审批", template_id=remote["form"], template_code="test-form",
                    template_version=1, status="in_progress", stage="sample", revision=2,
                    submitted_at=stamp, updated_at=stamp,
                    pending_nodes=[dict(stage="sample", name="审核", internal_comment="HIDDEN")],
                    external_ref="HIDDEN")

    async def serve(self, req):
        assert req.url.host == "oa.invalid"
        path = req.url.path
        if path == "/.well-known/openid-configuration":
            return httpx.Response(200, json=dict(issuer=ISSUER, authorization_endpoint=ISSUER + "/authorize",
                                                 token_endpoint=ISSUER + "/token", jwks_uri=ISSUER + "/keys"))
        if path == "/keys":
            return httpx.Response(200, json={"keys": [dict(public, kid="test")]})
        if path == "/api/v1/sso/session-check":
            assert req.headers["authorization"] == "Bearer s05-test"
            return httpx.Response(200, json={"active": True, "current_version": 2})
        assert req.headers["authorization"] == "Bearer " + OA_BEARER
        remote["read_calls"] += 1
        if remote["read_status"] != 200:
            return httpx.Response(remote["read_status"], json={"detail": "HIDDEN"})
        if path == "/api/v1/integrations/approval-forms/":
            form = dict(id=remote["form"], code="test-form", name="表单", version=1,
                        fields=[dict(id="sku", label="产品", type="text", required=True)])
            return httpx.Response(200, json={"results": [form]})
        if path == "/api/v1/integrations/approvals/":
            assert req.url.params["template_code"] == "test-form"
            results = [record(remote["native"]), record(remote["crm"])]
            return httpx.Response(200, json=dict(count=2, next=None, previous=None, results=results))
        assert path.startswith("/api/v1/integrations/approvals/")
        if path.endswith("/comments/"):
            approval_id = path.rstrip("/").rsplit("/", 2)[1]
            if approval_id != remote["crm"]:
                return httpx.Response(404, json={"detail": "HIDDEN"})
            page = req.url.params["page"]
            assert req.url.params["page_size"] == "1"
            comment = dict(id=str(uuid4()), author=str(uuid4()), author_name="报价员",
                           text="出厂单价 12.50 元/件" if page == "1" else "更正为 12.30 元/件",
                           created_at=record(approval_id)["submitted_at"], is_selected_responder=True,
                           mentions=["HIDDEN"])
            return httpx.Response(200, json=dict(count=2, next="https://oa.invalid/NEXT" if page == "1" else None,
                                                 previous=None, results=[comment]))
        identifier = path.rstrip("/").rsplit("/", 1)[1]
        if identifier == remote["foreign"]:
            return httpx.Response(404, json={"detail": "HIDDEN"})
        assert identifier in (remote["native"], remote["crm"])
        detail = dict(record(identifier), fields={"sku": "合成产品"})
        if identifier == remote["crm"]:
            detail["approval_opinion"] = "同意询价"
        return httpx.Response(200, json=detail)

    async def tokens(self, req):
        assert req.url.path == "/token"
        assert req.headers["authorization"].startswith("Basic ")
        form = parse_qs(req.content.decode())
        challenge = urlsafe_b64encode(sha256(form["code_verifier"][0].encode()).digest()).decode().rstrip("=")
        assert challenge == remote["query"]["code_challenge"][0]
        remote["token_calls"] += 1
        now = int(time.time())
        claims = dict(sub=remote["claim_subject"], tenant_id=tenant, sid=str(uuid4()),
                      auth_version=remote["claim_version"], nonce=remote["query"]["nonce"][0],
                      iss=ISSUER, aud=remote.get("app", "crm-login"), iat=now, exp=now + 60)
        return httpx2.Response(200, json=dict(
            access_token=OA_BEARER, token_type="Bearer", scope=remote["scope"], expires_in=3600,
            id_token=jwt.encode(claims, key, algorithm="RS256", headers={"kid": "test"}),
        ))

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", serve)
    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", tokens)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="https://crm.invalid") as browser:
        yield browser, engine, credentials, remote
    engine.dispose()


async def start(browser, headers, remote, *, silent=False):
    url = BASE + "/authorize" + ("?silent=true" if silent else "")
    response = await browser.post(url, headers=headers)
    assert response.status_code == 200, response.text
    cookie = response.headers["set-cookie"]
    for part in ("Secure", "HttpOnly", "SameSite=lax", "Path=/"):
        assert part in cookie
    assert response.headers["cache-control"] == "no-store"
    query = parse_qs(urlsplit(response.json()["data"]["authorization_url"]).query)
    assert query["client_id"] == [remote.get("app", "crm-login")]
    assert query["redirect_uri"] == ["https://crm.invalid/sso/callback"]
    assert query["scope"] == ["openid approvals.read"]
    assert query["prompt"] == ["none" if silent else "consent"]
    assert query["code_challenge_method"] == ["S256"]
    remote["query"] = query
    return dict(code="synthetic-oauth-code", state=query["state"][0])


@pytest.mark.parametrize("approval_app", ["crm-login", "crm-approval"])
async def test_existing_oa_session_no_prompt_and_one_time_exchange(candidate, monkeypatch, approval_app):
    browser, _, credentials, remote = candidate
    remote["app"] = approval_app
    monkeypatch.setattr(cfg, "oa_approval_read_client_id", approval_app)
    _, headers = credentials[0]
    params = await start(browser, headers, remote, silent=True)
    assert (await browser.post(BASE + "/exchange", json=params)).status_code == 200
    assert (await browser.get(BASE + "/forms", headers=headers)).status_code == 200
    assert (await browser.post(BASE + "/exchange", json=params)).status_code == 403


async def test_silent_no_oa_session_and_manual_flow_not_replaced(candidate):
    browser, _, credentials, remote = candidate
    _, headers = credentials[0]
    params = await start(browser, headers, remote, silent=True)
    denied = await browser.post(BASE + "/exchange", json={"error": "login_required", "state": params["state"]})
    assert denied.json()["code"] == 40304
    assert (await browser.get(BASE + "/forms", headers=headers)).json()["code"] == 40304
    manual = await start(browser, headers, remote)
    blocked = await browser.post(BASE + "/authorize?silent=true", headers=headers)
    assert blocked.json()["code"] == 40304
    assert (await browser.post(BASE + "/exchange", json=manual)).status_code == 200


async def test_signed_in_after_silent_login_required(candidate):
    browser, _, credentials, remote = candidate
    _, headers = credentials[0]
    first = await start(browser, headers, remote, silent=True)
    denied = await browser.post(BASE + "/exchange", json={"state": first["state"], "error": "login_required"})
    assert denied.status_code == 403
    assert remote["token_calls"] == 0
    second = await start(browser, headers, remote, silent=True)
    assert (await browser.post(BASE + "/exchange", json=second)).status_code == 200
    assert (await browser.get(BASE + "/approvals/" + remote["crm"], headers=headers)).status_code == 200


async def test_silent_other_employee_cannot_grant(candidate):
    browser, _, credentials, remote = candidate
    _, headers = credentials[0]
    params = await start(browser, headers, remote, silent=True)
    remote["claim_subject"] = str(uuid4())
    assert (await browser.post(BASE + "/exchange", json=params)).status_code == 403
    assert (await browser.get(BASE + "/forms", headers=headers)).json()["code"] == 40304


async def test_shared_flow_and_employee_projection(candidate):
    browser, engine, credentials, remote = candidate
    sid, headers = credentials[0]
    url = BASE + "/forms"
    assert (await browser.get(url)).status_code == 401
    assert (await browser.get(url, headers=headers)).json()["code"] == 40304
    params = await start(browser, headers, remote)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="https://crm.invalid") as other:
        assert (await other.get(BASE + "/callback", params=params)).status_code == 403
    assert remote["token_calls"] == 0
    invalid = await browser.get(BASE + "/callback", params={**params, "code": "sensitive" * 300})
    assert invalid.status_code == 400 and "sensitive" not in invalid.text
    callback = await browser.get(BASE + "/callback", params=params)
    assert callback.status_code == 200, callback.text
    assert callback.json()["data"] == {"authorized": True}
    assert callback.headers["referrer-policy"] == "no-referrer"
    assert (await browser.get(BASE + "/callback", params=params)).status_code == 403
    assert remote["token_calls"] == 1
    with Session(engine) as db:
        row = db.get(ApprovalReadState, sid)
        assert row.flow_payload is None
        assert OA_BEARER not in row.grant_payload
        assert row.grant_expires_at.replace(tzinfo=UTC) <= datetime.now(UTC) + timedelta(seconds=600)
    directory = await browser.get(url, headers=headers)
    assert directory.json()["data"]["results"][0]["fields"][0]["id"] == "sku"
    for _, other_headers in credentials[1:]:
        assert (await browser.get(url, headers=other_headers)).json()["code"] == 40304
    listing = await browser.get(BASE + "/approvals?template_code=test-form", headers=headers)
    assert [r["id"] for r in listing.json()["data"]["results"]] == [remote["native"], remote["crm"]]
    assert "HIDDEN" not in listing.text
    for source in ("native", "crm"):
        detail = await browser.get(BASE + "/approvals/" + remote[source], headers=headers)
        assert detail.json()["data"]["fields"] == {"sku": "合成产品"}
        assert OA_BEARER not in detail.text and "HIDDEN" not in detail.text
    assert (await browser.get(BASE + "/approvals/" + remote["foreign"], headers=headers)).status_code == 404
    assert (await browser.get(url + "?employee=2", headers=headers)).status_code == 400
    remote["read_status"] = 503
    assert (await browser.get(url, headers=headers)).status_code == 503
    remote["read_status"] = 401
    assert (await browser.get(url, headers=headers)).json()["code"] == 40304
    previous_calls = remote["read_calls"]
    assert (await browser.get(url, headers=headers)).json()["code"] == 40304
    assert remote["read_calls"] == previous_calls


async def test_shared_sso_callback_exchange(candidate):
    browser, _, credentials, remote = candidate
    _, headers = credentials[0]
    params = await start(browser, headers, remote)
    assert params["state"].startswith(approval_read.APPROVAL_STATE_PREFIX)
    response = await browser.post(BASE + "/exchange", json=params)
    assert response.status_code == 200, response.text
    assert response.json()["data"] == {"authorized": True}
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert (await browser.post(BASE + "/exchange", json=params)).status_code == 403
    listing = await browser.get(BASE + "/approvals?template_code=test-form", headers=headers)
    assert listing.status_code == 200
    assert [r["id"] for r in listing.json()["data"]["results"]] == [remote["native"], remote["crm"]]


async def test_separate_approval_callback_is_rejected(candidate, monkeypatch):
    browser, _, credentials, remote = candidate
    _, headers = credentials[0]
    monkeypatch.setattr(cfg, "oa_approval_read_callback", "https://crm.invalid" + BASE + "/callback")
    response = await browser.post(BASE + "/authorize", headers=headers)
    assert response.status_code == 503


@pytest.mark.parametrize("case", ["employee", "scope", "malformed_version"])
async def test_reject_mismatched_authorization(candidate, case):
    browser, _, credentials, remote = candidate
    _, headers = credentials[0]
    params = await start(browser, headers, remote)
    if case == "employee":
        remote["claim_subject"] = str(uuid4())
    elif case == "scope":
        remote["scope"] = "openid"
    else:
        remote["claim_version"] = 0
    assert (await browser.get(BASE + "/callback", params=params)).json()["code"] == 40304
    assert (await browser.get(BASE + "/forms", headers=headers)).json()["code"] == 40304


async def test_expiry_and_crm_revocation(candidate, monkeypatch):
    browser, engine, credentials, remote = candidate
    sid, headers = credentials[0]
    url = BASE + "/forms"
    monkeypatch.setattr(cfg, "oa_approval_read_enabled", False)
    assert (await browser.get(url, headers=headers)).status_code == 503
    monkeypatch.setattr(cfg, "oa_approval_read_enabled", True)
    params = await start(browser, headers, remote)
    assert (await browser.get(BASE + "/callback", params=params)).status_code == 200
    with Session(engine) as db:
        db.get(ApprovalReadState, sid).grant_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        db.commit()
    assert (await browser.get(url, headers=headers)).json()["code"] == 40304
    params = await start(browser, headers, remote)
    with Session(engine) as db:
        login = db.scalar(select(LoginSession).where(LoginSession.sid == sid))
        login.status = SESSION_REVOKED
        db.commit()
    assert (await browser.get(BASE + "/callback", params=params)).status_code == 401
    assert (await browser.get(url, headers=headers)).status_code == 401
    assert remote["read_calls"] == 0


async def test_reads_opinion_and_paginated_comments_with_employee_grant(candidate):
    browser, _, credentials, remote = candidate
    _, headers = credentials[0]
    path = BASE + "/approvals/" + remote["crm"]
    comments = path + "/comments"
    assert (await browser.get(comments, headers=headers)).json()["code"] == 40304
    params = await start(browser, headers, remote)
    assert (await browser.get(BASE + "/callback", params=params)).status_code == 200
    detail = (await browser.get(path, headers=headers)).json()["data"]
    assert detail["approval_opinion"] == "同意询价"
    for page, price in [(1, "12.50"), (2, "12.30")]:
        response = await browser.get(comments, headers=headers, params={"page": page, "page_size": 1})
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["has_next"] is (page == 1)
        assert price in data["results"][0]["text"]
        assert data["results"][0]["is_selected_responder"] is True
        assert all(value not in response.text for value in ("HIDDEN", OA_BEARER, "oa.invalid"))
    assert (await browser.get(comments + "?employee=2", headers=headers)).status_code == 400
    assert (await browser.get(BASE + "/approvals/" + remote["foreign"] + "/comments",
                              headers=headers)).status_code == 404


@pytest.mark.parametrize("mismatch", [False, True])
async def test_bound_non_oidc_login_reads_only_as_bound_employee(candidate, monkeypatch, mismatch):
    from app.modules.oa import identity_platform
    browser, engine, credentials, remote = candidate
    sid, headers = credentials[0]
    with Session(engine) as db:
        db.scalar(select(LoginSession).where(LoginSession.sid == sid)).oa_identity = None
        db.commit()
    monkeypatch.setattr(cfg, "identity_platform_bindings_enabled", True)
    binding = None

    async def resolve(*, account_id):
        assert account_id == 1
        return binding

    monkeypatch.setattr(identity_platform, "resolve", resolve)
    path = BASE + "/approvals/" + remote["crm"]
    assert (await browser.get(path, headers=headers)).json()["code"] == 40304
    assert (await browser.post(BASE + "/authorize", headers=headers)).status_code == 403
    subject = str(uuid4()) if mismatch else remote["claim_subject"]
    binding = identity_platform.Binding(subject, 1, 3)
    params = await start(browser, headers, remote)
    callback = await browser.get(BASE + "/callback", params=params, headers={"Accept": "text/html"})
    if mismatch:
        assert callback.status_code == 403 and remote["read_calls"] == 0
        return
    assert callback.status_code == 200 and "授权成功" in callback.text and OA_BEARER not in callback.text
    assert (await browser.get(path, headers=headers)).json()["data"]["approval_opinion"] == "同意询价"
    assert (await browser.get(path + "/comments", headers=headers, params={"page_size": 1})).status_code == 200
    binding = identity_platform.Binding(subject, 1, 4)
    assert (await browser.get(path, headers=headers)).json()["code"] == 40304
    binding = None
    assert (await browser.get(path, headers=headers)).status_code == 403
