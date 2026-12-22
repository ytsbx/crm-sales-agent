import json
import time
from datetime import UTC, datetime
from types import SimpleNamespace as NS
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
from hashlib import sha256

import httpx
import httpx2
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import SecretStr
from sqlalchemy import select

from app.core.config import settings as cfg
from app.core.errors import AppError
from app.modules.oa import evidence, oidc, tasks
from app.modules.task.model import Task, OaTaskEvent
from tests.conftest import SyncSessionAsAsync

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize(
    "case",
    [
        "ok",
        "native",
        "embedded",
        "managed_browser",
        "managed_embedded",
        "managed_unbound",
        "state",
        "nonce",
        "issuer",
        "aud",
        "expired",
        "tenant_id",
        "sub",
        "sid",
        "version",
        "revoked",
        "timeout",
        "signature",
    ],
)
async def test_login(monkeypatch, db_session, case):
    issuer, tenant, subject = "https://oa.invalid", str(uuid4()), str(uuid4())
    managed = case.startswith("managed_")
    embedded = case in {"embedded", "managed_embedded", "managed_unbound"}
    target = "/workbench" if case in {"managed_browser", "managed_unbound"} else "/tasks/7"
    for k, v in dict(
        identity_platform_bindings_enabled=managed,
        oa_oidc_enabled=True,
        oa_oidc_client_id="crm-web-test",
        oa_oidc_issuer=issuer,
        oa_oidc_client_secret=SecretStr("secret"),
        oa_sso_service_token=SecretStr("s05"),
        oa_tenant_id=tenant,
        oa_oidc_callback="https://crm.invalid/sso/callback",
        oa_oidc_bindings={} if case == "native" else {f"{issuer}|{tenant}|{subject}": 123},
    ).items():
        monkeypatch.setattr(cfg, k, v)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)

    def serve(req):
        if req.url.path == "/.well-known/openid-configuration":
            body = dict(
                issuer=issuer,
                authorization_endpoint=issuer + "/authorize",
                token_endpoint=issuer + "/token",
                jwks_uri=issuer + "/keys",
            )
        elif req.url.path == "/token":
            assert req.headers["authorization"].startswith("Basic ")
            assert b"code_verifier=" in req.content
            claims = dict(
                sub=subject,
                sid=str(uuid4()),
                tenant_id=tenant,
                auth_version=1,
                nonce=query["nonce"][0],
                iat=int(time.time()),
                exp=int(time.time()) + 60,
                iss=issuer,
                aud="crm-web-test",
            )
            if case in ("nonce", "issuer", "aud", "tenant_id", "sub", "sid"):
                claims["iss" if case == "issuer" else case] = "wrong"
            if case == "expired":
                claims["exp"] = 1
            signing = (
                key
                if case != "signature"
                else rsa.generate_private_key(public_exponent=65537, key_size=2048)
            )
            body = dict(
                access_token="demo",
                token_type="Bearer",
                id_token=jwt.encode(claims, signing, algorithm="RS256", headers={"kid": "1"}),
            )
        elif req.url.path == "/keys":
            body = dict(keys=[dict(public, kid="1")])
        elif req.url.path == "/api/v1/identity-platform/bindings/resolve/":
            assert managed and req.headers["authorization"] == "Bearer s05"
            assert json.loads(req.content) == {"client_id": "crm-web-test", "subject": subject}
            if case == "managed_unbound":
                return httpx.Response(404, json={"detail": "no new binding"})
            body = {"subject": subject, "account_id": "124", "revision": 3}
        else:
            assert case != "managed_unbound"
            assert req.url.path == "/api/v1/sso/session-check"
            assert req.headers["authorization"] == "Bearer s05"
            assert json.loads(req.content)["subject"] == subject
            if case == "timeout":
                raise httpx.ReadTimeout("timeout")
            body = dict(active=case != "revoked", current_version=2 if case == "version" else 1)
        return httpx.Response(200, json=body)

    async def handle(self, request):
        return serve(request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)

    async def exchange(self, request):
        result = serve(request)
        return httpx2.Response(200, json=result.json())

    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", exchange)
    response = await oidc.start(target, embedded=embedded)
    query = parse_qs(urlsplit(response.headers["location"]).query)
    assert query["code_challenge_method"] == ["S256"]
    request = NS(cookies={oidc.cookie_name(query["state"][0]): response.headers["set-cookie"].split(";")[0].split("=", 1)[1]})
    from app.modules.auth.model import OaOidcUnboundSubject
    from app.modules.user.model import User

    OaOidcUnboundSubject.__table__.create(db_session.get_bind(), checkfirst=True)
    db_session.add(User(id=123, name="OIDC", username="oidc", password_hash="synthetic",
                        oa_user_id=subject if case == "native" or managed else None))
    if managed:
        db_session.add(User(id=124, name="OA 平台", username="managed", password_hash="synthetic"))
    db_session.flush()
    call = oidc.exchange(SyncSessionAsAsync(db_session), request, "code",
                         "wrong" if case == "state" else query["state"][0])
    if case in {"ok", "native", "embedded", "managed_browser", "managed_embedded"}:
        user, identity, path = await call
        assert (user, path) == (124 if managed else 123, target)
        assert identity["subject"] == subject
        assert identity.get("embedded", False) is embedded
        assert identity.get("platform_binding_revision") == (3 if managed else None)
    else:
        with pytest.raises(AppError) as err:
            await call
        assert err.value.http_status == (503 if case == "timeout" else 401)


async def test_followup(db_session, monkeypatch):
    monkeypatch.setattr(cfg, "oa_task_source", "urn:tongxu:demo:crm")
    monkeypatch.setattr(cfg, "oa_task_scope", "sales")
    monkeypatch.setattr(cfg, "oa_task_lookup_token", SecretStr("lookup"))
    for table in (Task, OaTaskEvent):
        table.__table__.create(db_session.get_bind(), checkfirst=True)
    task = Task(id=7, task_type="followup", customer_id=9, title="private", owner_id=8, status="pending")
    db_session.add(task)
    db_session.flush()
    task.owner_id = 9
    db_session.flush()
    task.status = "done"
    db_session.flush()
    rows = db_session.scalars(select(OaTaskEvent).order_by(OaTaskEvent.id)).all()
    assert [r.revision for r in rows] == [1, 2, 3]
    assert len({r.body["id"] for r in rows}) == 3
    assert "private" not in json.dumps(rows[-1].body)
    request = NS(headers={"authorization": "Bearer lookup"})
    assert await tasks.lookup(7, request, SyncSessionAsAsync(db_session)) == rows[-1].body["data"]
    assert rows[-1].body["data"]["result_ref"] == "task-7-r3"
    row = rows[0]
    sent = []

    def serve(req):
        if req.method == "POST":
            assert req.headers["Idempotency-Key"] == row.body["id"]
            sent.append(req.content)
            status = "received"
        else:
            if len(sent) == 1:
                return httpx.Response(404)
            status = "applied"
        return httpx.Response(
            200,
            json=dict(
                source=cfg.oa_task_source,
                tenant_id="demo",
                id=row.body["id"],
                processing_status=status,
                receipt_id="receipt",
            ),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        for i in range(3):
            await tasks.transmit(client, row)
    assert len(sent) == 2 and sent[0] == sent[1] and row.state == "applied"
    from scripts.check_oa_task import inspect_task
    report = await inspect_task(SyncSessionAsAsync(db_session), 7)
    assert report["employee_read"] is None and report["crm_status"] == "done"
    assert [r["reassigned"] for r in report["history"]] == [False, True, False]
    assert [r["oa_processing"] for r in report["history"]] == ["applied", None, None]
    assert "private" not in json.dumps(report)

    db_session.rollback()
    assert db_session.scalar(select(OaTaskEvent)) is None


@pytest.mark.parametrize(
    "case", ["whole", "staged", "missing", "duplicate", "wrong", "withdrawn", "stale", "other", "timeout", "version", "expired", "future", "wrong_ref"]
)
async def test_release(monkeypatch, case):
    mode = "whole" if case == "whole" else "staged"
    policy = dict(
        kind="inquiry",
        mode=mode,
        template_version=1,
        stages=[] if mode == "whole" else ["sample", "quotation"],
    )
    template = str(uuid4())
    for k, v in dict(
        oa_base_url="https://oa.invalid",
        oa_approval_evidence_token=SecretStr("demo"),
        oa_tenant_id="demo",
        oa_approval_evidence_templates={template: policy},
        oa_design_bindings={
            "inquiry-5-v2": dict(
                design_id="d",
                design_version=2,
                round_no=1,
                unit="套",
                request_source="crm",
                file_sha256=[sha256(b"design").hexdigest()],
            )
        },
    ).items():
        monkeypatch.setattr(cfg, k, v)
    row = NS(
        oa_type="inquiry",
        inquiry_id=5,
        inquiry_version=2,
        submit_round=3,
        instance_id=str(uuid4()),
        process_code=template,
        oa_evidence=None,
        status="pending",
        idempotency_key="crm-inquiry-5-3",
    )
    payload = {}
    await evidence.prepare(
        None,
        NS(id=5, title="T", description="demo", quantity=2, customer_id=7),
        row,
        payload,
        NS(files={"f": (1, "demo", b"design", None)}),
    )
    assert row.oa_evidence["snapshot"]["round_no"] == 1 and payload["evidence"]["round_no"] == 3
    result = dict(
        **payload["evidence"],
        approval_id=row.instance_id,
        external_ref=row.idempotency_key,
        revision=4,
        mode=mode,
        evidence_ref="demo",
        verified_at=datetime.now(UTC).isoformat(),
        state="approved" if mode == "whole" else "pending",
        stages=[
            dict(stage_code=k, state="approved" if k == "quotation" else "pending")
            for k in policy["stages"]
        ],
    )
    if case == "missing":
        result["stages"].pop()
    if case == "duplicate":
        result["stages"].append(result["stages"][1])
    if case == "wrong":
        result["intent_hash"] = "0" * 64
    if case == "withdrawn":
        result["state"] = "withdrawn"
    if case == "stale":
        result["round_no"] = 1

    if case == "version":
        result["business_version"] += 1
    if case in ("expired", "future"):
        result["verified_at"] = datetime.fromtimestamp(
            time.time() + (180 if case == "future" else -180), UTC
        ).isoformat()
    if case == "wrong_ref":
        result["external_ref"] = "crm-inquiry-5-1"

    async def handle(self, req):
        assert req.url.params["intent_hash"] == payload["evidence"]["intent_hash"]
        if case == "timeout":
            raise httpx.ReadTimeout("timeout")
        return httpx.Response(200, json=result)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    call = evidence.verify(row, "sample" if case == "other" else "quotation")
    if case in ("whole", "staged"):
        assert await call
    else:
        with pytest.raises(AppError):
            await call


@pytest.mark.parametrize("required", [False, True])
async def test_old_login_and_session_cutover(db_session, monkeypatch, required):
    from app.modules.auth.model import LoginSession
    from app.modules.auth.session import open_session, load_active_session
    LoginSession.__table__.create(db_session.get_bind(), checkfirst=True)
    db = SyncSessionAsAsync(db_session)
    old = await open_session(db, 7)
    sid = old.sid
    monkeypatch.setattr(cfg, "oa_oidc_required", required)
    if required:
        with pytest.raises(AppError):
            await open_session(db, 7)
        with pytest.raises(AppError):
            await load_active_session(db, sid, 7)
        assert old.status == "revoked"
    else:
        assert await load_active_session(db, sid, 7) == old


async def test_two_devices(db_session, monkeypatch):
    from app.modules.auth.model import LoginSession
    from app.modules.auth.session import open_session, load_active_session
    LoginSession.__table__.create(db_session.get_bind(), checkfirst=True)
    db = SyncSessionAsAsync(db_session)
    a = await open_session(db, 7, oa_identity={"sid": "a"})
    b = await open_session(db, 7, oa_identity={"sid": "b"})
    revoked = {"a"}

    async def check(session, identity, user_id):
        if identity["sid"] in revoked:
            raise oidc.denied()

    monkeypatch.setattr(oidc, "check_session", check)
    with pytest.raises(AppError):
        await load_active_session(db, a.sid, 7, for_refresh=True)
    assert a.status == "revoked"
    assert await load_active_session(db, b.sid, 7) == b
    revoked.add("b")
    with pytest.raises(AppError):
        await load_active_session(db, b.sid, 7)
    assert b.status == "revoked"


async def test_registered_kind_never_falls_back(monkeypatch):
    monkeypatch.setattr(cfg, "oa_approval_evidence_templates", {"current": {"kind": "sample"}})
    with pytest.raises(AppError):
        await evidence.verify(NS(process_code="old", oa_type="sample", oa_evidence=None), "sample")
    assert not await evidence.verify(NS(process_code="other", oa_type="inquiry", oa_evidence=None), "quotation")


async def test_task_link_rechecks_assignee_even_with_team_scope(db_session, monkeypatch):
    from app.modules.task import router
    task = Task(id=7, task_type="followup", customer_id=9, title="test", owner_id=9, status="pending")

    async def visible(*args):
        return task

    monkeypatch.setattr(router, "_visible_task", visible)
    with pytest.raises(AppError) as exc:
        await router.get_task(7, NS(id=8), SyncSessionAsAsync(db_session), oa_entry=True)
    assert exc.value.http_status == 404


@pytest.mark.parametrize("state", ["doing", "cancelled"])
async def test_lookup_permissions_and_latest_state(db_session, monkeypatch, state):
    from fastapi import HTTPException
    monkeypatch.setattr(cfg, "oa_task_source", "urn:tongxu:demo:crm")
    monkeypatch.setattr(cfg, "oa_task_scope", "sales")
    monkeypatch.setattr(cfg, "oa_task_lookup_token", SecretStr("lookup"))
    for model in (Task, OaTaskEvent):
        model.__table__.create(db_session.get_bind(), checkfirst=True)
    task = Task(id=7, task_type="followup", customer_id=9, title="private", owner_id=8, status="pending")
    db_session.add(task)
    db_session.flush()
    task.status = state
    db_session.flush()
    session = SyncSessionAsAsync(db_session)
    with pytest.raises(HTTPException) as exc:
        await tasks.lookup(7, NS(headers={}), session)
    assert exc.value.status_code == 401
    req = NS(headers={"authorization": "Bearer lookup"})
    data = await tasks.lookup(7, req, session)
    assert (data["revision"], data["status"]) == (2, tasks.STATUSES[state])
    monkeypatch.setattr(cfg, "oa_task_assignees", {8: "changed"})
    with pytest.raises(HTTPException) as exc:
        await tasks.lookup(7, req, session)
    assert exc.value.status_code == 409


@pytest.mark.parametrize("links,label", [
    ({"quote_id": 32}, "报价跟进"),
    ({"source_business_type": "sample", "source_business_id": 21}, "打样跟进"),
])
async def test_existing_followups_keep_one_event_and_legacy_link(db_session, monkeypatch, links, label):
    monkeypatch.setattr(cfg, "oa_task_source", "urn:tongxu:demo:crm")
    monkeypatch.setattr(cfg, "oa_task_scope", "sales")
    monkeypatch.setattr(cfg, "oa_task_lookup_token", SecretStr("lookup"))
    for table in (Task, OaTaskEvent):
        table.__table__.create(db_session.get_bind(), checkfirst=True)
    task = Task(id=7, task_type="followup", customer_id=9, title="private", owner_id=8, status="pending", **links)
    db_session.add(task)
    db_session.flush()
    event = db_session.scalars(select(OaTaskEvent)).one()
    assert event.body["data"]["title"] == label
    assert "private" not in json.dumps(event.body)
    event.body = {**event.body, "data": {**event.body["data"], "title": "客户跟进"}}
    db_session.flush()
    task.title = "other private text"
    db_session.flush()
    assert db_session.scalars(select(OaTaskEvent)).one() is event
    req = NS(headers={"authorization": "Bearer lookup"})
    assert (await tasks.lookup(7, req, SyncSessionAsAsync(db_session)))["title"] == "客户跟进"
    task.status = "cancelled"
    db_session.flush()
    latest = await tasks.lookup(7, req, SyncSessionAsAsync(db_session))
    assert (latest["revision"], latest["status"], latest["title"]) == (2, "cancelled", label)


async def test_worker_checks_receipt_after_timeout_before_reassignment(db_session, monkeypatch):
    from contextlib import asynccontextmanager
    for key, value in dict(oa_task_source="urn:tongxu:demo:crm", oa_task_scope="sales",
                           oa_base_url="https://oa.invalid", oa_task_token=SecretStr("test"),
                           oa_task_lookup_token=SecretStr("test")).items():
        monkeypatch.setattr(cfg, key, value)
    for table in (Task, OaTaskEvent):
        table.__table__.create(db_session.get_bind(), checkfirst=True)
    task = Task(id=7, task_type="followup", customer_id=9, title="private", owner_id=8, status="pending")
    db_session.add(task)
    db_session.flush()
    task.owner_id = 9
    db_session.commit()
    before, after = db_session.scalars(select(OaTaskEvent).order_by(OaTaskEvent.id)).all()
    requests = []

    @asynccontextmanager
    async def isolated():
        yield SyncSessionAsAsync(db_session)

    def serve(req):
        event_id = req.headers.get("Idempotency-Key") or req.url.params["id"]
        requests.append((req.method, event_id))
        if len(requests) == 1:
            raise httpx.ReadTimeout("timeout")
        return httpx.Response(200, json=dict(source=cfg.oa_task_source, tenant_id="demo",
                                              id=event_id, processing_status="applied", receipt_id="ok"))

    client = httpx.AsyncClient
    monkeypatch.setattr(tasks, "SessionLocal", isolated)
    monkeypatch.setattr(tasks.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(serve)))
    await tasks.deliver()
    assert (before.state, after.state) == ("unknown", "queued")
    await tasks.deliver()
    assert (before.state, after.state) == ("applied", "queued")
    await tasks.deliver()
    await tasks.deliver()
    assert requests == [("POST", before.body["id"]), ("GET", before.body["id"]), ("POST", after.body["id"])]
    assert after.state == "applied"


async def test_independent_login_tabs(monkeypatch):
    from http.cookies import SimpleCookie
    issuer = "https://oa.invalid"
    for k, v in dict(oa_oidc_enabled=True, oa_oidc_issuer=issuer, oa_oidc_client_id="crm",
                     oa_oidc_client_secret=SecretStr("test"), oa_oidc_callback="https://crm.invalid/sso/callback").items():
        monkeypatch.setattr(cfg, k, v)

    async def discover():
        return {"authorization_endpoint": issuer + "/authorize"}

    monkeypatch.setattr(oidc, "discovery", discover)
    cookies = {}
    states = []
    for path, prompt in [("/quotes", "login"), ("/products", ""), ("/tasks/7", "none")]:
        response = await oidc.start(path, prompt=prompt)
        query = parse_qs(urlsplit(response.headers["location"]).query)
        assert query.get("prompt", [""]) == [prompt]
        state = query["state"][0]
        states.append(state)
        name = oidc.cookie_name(state)
        cookie = SimpleCookie(response.headers["set-cookie"])[name]
        assert cookie["secure"] and cookie["httponly"]
        assert oidc._flows[state]["verifier"] not in cookie.value
        cookies[name] = cookie.value
    req = NS(cookies=cookies)
    with pytest.raises(AppError):
        oidc.consume_flow(NS(cookies={}), states[0])
    assert oidc.consume_flow(req, states[1])["next"] == "/products"
    assert oidc.consume_flow(req, states[0])["next"] == "/quotes"
    with pytest.raises(AppError):
        oidc.consume_flow(req, states[0])
    oidc._flows[states[2]]["expires"] = 0
    with pytest.raises(AppError):
        oidc.consume_flow(req, states[2])
    oidc._flows.pop(states[2], None)


@pytest.mark.parametrize("status,body", [(200, {"active": True}), (200, {"active": True, "current_version": True}),
                                         (201, {"active": True, "current_version": 1}), (429, {}), (503, {})])
async def test_session_fault_is_not_revocation(monkeypatch, status, body):
    monkeypatch.setattr(cfg, "oa_oidc_issuer", "https://oa.invalid")
    monkeypatch.setattr(cfg, "oa_sso_service_token", SecretStr("test"))

    async def handle(self, request):
        return httpx.Response(status, json=body)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    with pytest.raises(AppError) as error:
        await oidc.verify_remote_session({"auth_version": 1})
    assert error.value.http_status == 503


@pytest.mark.parametrize("raw", [
    b'{"state":"a","state":"b","code":"x"}',
    b'{"state":"a","code":"x","code":"y"}',
    b'{"code":"x"}', b'null', b'invalid',
])
async def test_bad_callback_is_rejected(raw):
    with pytest.raises(AppError) as exc:
        oidc.callback_params(raw)
    assert exc.value.http_status == 401


@pytest.mark.parametrize("body", [
    {"error": "login_required"}, {"error": "consent_required", "code": "unused"}, {"code": ""},
])
async def test_error_callback_consumes_only_its_own_flow(monkeypatch, body):
    state = str(uuid4())
    monkeypatch.setitem(oidc._flows, state, dict(expires=time.monotonic()+60, browser="tab"))
    code, returned = oidc.callback_params(json.dumps(dict(body, state=state)).encode())
    assert code == "" and returned == state
    req = NS(cookies={oidc.cookie_name(state): "tab"})
    with pytest.raises(AppError) as exc:
        await oidc.exchange(None, req, code, returned)
    assert exc.value.http_status == 401
    with pytest.raises(AppError):
        oidc.consume_flow(req, state)


async def test_http_callback_cancel_and_replay(monkeypatch):
    from fastapi import FastAPI
    from app.core.database import get_db
    from app.core.errors import register_exception_handlers
    from app.modules.auth.router import router

    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: None
    state = str(uuid4())
    monkeypatch.setitem(oidc._flows, state, dict(expires=time.monotonic()+60, browser="tab"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://crm.invalid") as client:
        client.cookies.set(oidc.cookie_name(state), "tab")
        path = "/auth/oidc/exchange"
        cancelled = await client.post(path, json={"state": state, "error": "login_required", "code": "unused"})
        assert cancelled.status_code == 401 and state not in oidc._flows
        assert state not in cancelled.text and "unused" not in cancelled.text
        assert (await client.post(path, json={"state": state, "code": "unused"})).status_code == 401
