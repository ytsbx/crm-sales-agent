"""正式核价路由，隔离库、真实授权依赖、无外发。"""
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from app.core.audit import AuditLog
from app.core.database import get_db
from app.core.deps import get_current_user
from app.core.errors import register_exception_handlers
from app.modules.quote import costing_explain
from app.modules.quote.costing import metadata
from app.modules.quote.costing_router import router
from app.modules.sample.model import SampleRequest, SampleItem
from conftest import make_user
from test_batch7_cost_lifecycle import build, case, USER
from test_costing_trial import BODY


@pytest.mark.anyio
async def test_customer_costing_access_revision_and_ai(case, monkeypatch):
    raw, db, quote, version = case
    metadata.create_all(raw.get_bind())
    line = await build(raw, db, version, cost="complete")
    SampleItem.__table__.create(raw.get_bind(), checkfirst=True)
    raw.add_all([SampleRequest(id=1, owner_id=1, customer_id=quote.customer_id),
                 SampleItem(id=1, sample_request_id=1, item_name="样品", quantity=1)])
    raw.commit()
    original = version.total_amount
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    actor = make_user(1, permissions=(*USER.permissions, "sample:view"), data_scope="all")
    app.dependency_overrides[get_current_user] = lambda: actor
    ai = AsyncMock(return_value="核价差异说明")
    monkeypatch.setattr(costing_explain, "explain", ai)
    path = f"/costing/quote/{version.id}/{line.id}"
    sample = "/costing/sample/1/1"
    save = dict(mode="save", revision=0, data=BODY)
    confirm = dict(mode="confirm", revision=1, data=BODY)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as c:
        assert (await c.get(path)).headers["cache-control"] == "no-store"
        assert (await c.get(sample)).json()["data"]["quantity"] is None
        assert (await c.post(path, json=dict(save, mode="preview"))).status_code == 200
        assert (await c.get(path)).json()["data"]["sheet"] is None
        for patch in (dict(currency="USD"), dict(expected_quantity=100)):
            assert (await c.post(path, json=dict(save, data=BODY | patch))).status_code == 422
        assert (await c.post(path, json=save)).status_code == 200
        assert (await c.post(path, json=save)).status_code == 409
        assert (await c.post(path, json=confirm)).status_code == 200
        assert (await c.post(path+"/explain", json={"revision": 1})).status_code == 409
        ai.assert_not_awaited()
        assert (await c.post(path+"/explain", json={"revision": 2})).status_code == 200
        assert (await c.get(path+"/requirements")).json()["data"]["pending"] == []
        assert (await c.post(sample, json=dict(confirm, revision=0))).json()["data"]["batch"] is None
        assert (await c.post(sample+"/forecast", json={"quantity": 100})).json()["data"]["batch"] == "2100.00"
        assert (await c.get(sample)).json()["data"]["sheet"]["batch"] is None
        actor = make_user(1, permissions=("quote:view", "quote:manage", "sample:view"), data_scope="all")
        for uri in (path, sample):
            assert (await c.get(uri)).status_code == 403
            assert (await c.post(uri, json=save)).status_code == 403
            assert (await c.post(uri+"/explain", json={"revision": 2})).status_code == 403
        assert (await c.get(path+"/requirements")).status_code == 403
        assert (await c.post(sample+"/forecast", json={"quantity": 5})).status_code == 403
        ai.assert_awaited_once()
        assert version.total_amount == original and version.approval_status == "not_submitted"
        assert raw.query(AuditLog).filter_by(business_type="costing_sheet").count() == 3
