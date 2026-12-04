from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.deps import get_current_user
from app.core.errors import register_exception_handlers
from app.core.timebase import now_business
from app.modules.satisfaction.model import SatisfactionLink, SatisfactionResponse
from app.modules.satisfaction.router import router
from app.modules.satisfaction.scoring import WEIGHTS, grade, score_tenths
from app.modules.user.model import Department, User
from conftest import SyncSessionAsAsync, make_engine, make_user


def test_workbook_weights_formula_and_grade_boundaries():
    assert WEIGHTS == (8, 7, 10, 8, 7, 10, 7, 6, 7, 10, 8, 12)
    scores = [4, 4, 3, 4, 3, 4, 5, 4, 5, 4, 3, 3]
    assert score_tenths(scores) == 754
    assert [score_tenths([value] * 12) for value in (1, 5)] == [200, 1000]
    assert [grade(score) for score in (599, 600, 699, 700, 799, 800, 899, 900)] == [
        "很不满意", "不满意", "不满意", "一般", "一般", "满意", "满意", "非常满意",
    ]


@pytest.mark.anyio
async def test_public_submission_attribution_and_admin_only_results(monkeypatch):
    monkeypatch.setattr(settings, "satisfaction_public_origin", "")
    engine = make_engine()
    for model in (Department, User, SatisfactionLink, SatisfactionResponse):
        model.__table__.create(engine, checkfirst=True)
    app = FastAPI()
    app.include_router(router)
    register_exception_handlers(app)
    with Session(engine, expire_on_commit=False) as db:
        db.add_all([
            User(id=user_id, name=name, username=str(user_id), password_hash="unused")
            for user_id, name in ((101, "张三"), (102, "李四"))
        ])
        db.commit()
        session = SyncSessionAsAsync(db)
        app.dependency_overrides[get_db] = lambda: session
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            app.dependency_overrides[get_current_user] = lambda: make_user(101)
            issued = (await client.post("/satisfaction/my-link")).json()["data"]
            link = issued["path"]
            assert issued["public_url"] is None
            for invalid in ("http://survey.example.org", "https://127.0.0.1", "https://test", "https://survey.example.org/path"):
                monkeypatch.setattr(settings, "satisfaction_public_origin", invalid)
                assert (await client.post("/satisfaction/my-link")).json()["data"]["public_url"] is None
            monkeypatch.setattr(settings, "satisfaction_public_origin", "https://survey.example.org/")
            assert (await client.post("/satisfaction/my-link")).json()["data"] == {
                "path": link, "public_url": "https://survey.example.org" + link,
            }
            same_host = await client.post("/satisfaction/my-link", headers={"host": "survey.example.org"})
            assert same_host.json()["data"]["public_url"] is None
            app.dependency_overrides[get_current_user] = lambda: make_user(102)
            other_link = (await client.post("/satisfaction/my-link")).json()["data"]["path"]
            assert other_link != link
            app.dependency_overrides.pop(get_current_user)

            url = "/satisfaction/public/" + link.rsplit("/", 1)[1]
            form_response = await client.get(url)
            assert form_response.headers["cache-control"] == "no-store"
            assert set(form_response.json()["data"]) == {"template_version", "groups", "ratings"}
            assert "张三" not in form_response.text
            assert (await client.get("/satisfaction/public/" + str(uuid4()))).status_code == 404
            responses_url = url + "/responses"
            body = {
                "request_id": str(uuid4()), "template_version": 1, "scores": [5] * 12,
                "customer_name": "测试客户", "order_number": "SO-TEST-001", "evaluation_date": "2026-12-04",
                "wangwang_store": "测试店铺", "contacted_salesperson": "客户填写的对接人",
                "evaluator_contact": "评价测试 0579-88888888", "improvement": "及时同步交期",
            }
            missing_name = {field: value for field, value in body.items() if field != "customer_name"}
            assert (await client.post(responses_url, json=missing_name)).status_code == 400
            assert (await client.post(responses_url, json={**body, "customer_name": "   "})).status_code == 400
            assert (await client.post(responses_url, json={**body, "evaluation_date": "2026-02-30"})).status_code == 400
            assert (await client.post(responses_url, json={**body, "scores": [5] * 11})).status_code == 400
            assert (await client.post(responses_url, json={**body, "scores": [True] * 12})).status_code == 400
            assert (await client.post(responses_url, json={**body, "salesperson_id": 102})).status_code == 400
            assert (await client.post(responses_url, json=body)).status_code == 200
            assert (await client.post(responses_url, json=body)).status_code == 200
            assert (await client.post(responses_url, json={**body, "scores": [3] * 12})).status_code == 409
            minimal = {
                "request_id": str(uuid4()), "template_version": 1, "scores": [3] * 12, "customer_name": "只填写名称",
            }
            assert (await client.post(responses_url, json=minimal)).status_code == 200
            assert (await client.post(responses_url, json=minimal)).status_code == 200

            month = now_business().date().replace(day=1).isoformat()
            params = {"month": month}
            assert (await client.get("/satisfaction/results", params=params)).status_code == 401
            for roles in (("salesperson",), ("sales_manager",)):
                app.dependency_overrides[get_current_user] = lambda: make_user(101, roles=roles)
                assert (await client.get("/satisfaction/results", params=params)).status_code == 403
            app.dependency_overrides[get_current_user] = lambda: make_user(101, roles=("admin",))
            result = (await client.get("/satisfaction/results", params=params)).json()["data"]
            assert result["total"] == 2
            assert result["summary"] == [{
                "salesperson_id": 101, "name": "张三", "count": 2, "average": 80,
                "passing": 1, "needs_followup": 1,
            }]
            complete = next(item for item in result["items"] if item["score"] == 100)
            assert complete["answers"]["improvement"] == "及时同步交期"
            assert complete["answers"]["evaluation_date"] == "2026-12-04"
            assert complete["answers"]["order_number"] == "SO-TEST-001"
            assert complete["answers"]["contacted_salesperson"] == "客户填写的对接人"
            assert complete["name"] == "张三"
            assert len(result["questions"]) == 12
            other = await client.get("/satisfaction/results", params={**params, "salesperson_id": 102})
            assert other.json()["data"]["total"] == 0
            old = await client.get("/satisfaction/results", params={"month": "2020-01-01"})
            assert old.json()["data"]["total"] == 0
            db.get(User, 101).status = "inactive"
            db.commit()
            assert (await client.get(url)).status_code == 404
    engine.dispose()
