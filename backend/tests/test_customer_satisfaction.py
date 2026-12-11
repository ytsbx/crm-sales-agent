from datetime import UTC, datetime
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
            assert same_host.json()["data"]["public_url"] == "https://survey.example.org" + link
            monkeypatch.setattr(settings, "satisfaction_public_origin", "https://crm.mandla.cn")
            crm_link = await client.post("/satisfaction/my-link", headers={"host": "crm.mandla.cn"})
            assert crm_link.json()["data"]["public_url"] == "https://crm.mandla.cn" + link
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
            assert (await client.post(responses_url, json={**body, "customer_name": "名" * 151})).status_code == 400
            assert (await client.post(responses_url, json={**body, "customer_name": None})).status_code == 400
            missing_name = {key: value for key, value in body.items() if key != "customer_name"}
            assert (await client.post(responses_url, json=missing_name)).status_code == 400
            assert (await client.post(responses_url, json={**body, "customer_name": ""})).status_code == 400
            assert (await client.post(responses_url, json={**body, "customer_name": "   "})).status_code == 400
            assert (await client.post(responses_url, json={**body, "evaluation_date": "2026-02-30"})).status_code == 400
            assert (await client.post(responses_url, json={**body, "scores": [5] * 11})).status_code == 400
            assert (await client.post(responses_url, json={**body, "scores": [True] * 12})).status_code == 400
            assert (await client.post(responses_url, json={**body, "salesperson_id": 102})).status_code == 400
            assert (await client.post(responses_url, json=body)).status_code == 200
            assert (await client.post(responses_url, json=body)).status_code == 200
            assert (await client.post(responses_url, json={**body, "scores": [3] * 12})).status_code == 409
            minimal = {
                "request_id": str(uuid4()), "template_version": 1, "scores": [3] * 12,
                "customer_name": "最小客户",
            }
            submission_started = datetime.now(UTC)
            assert (await client.post(responses_url, json=minimal)).status_code == 200
            submission_finished = datetime.now(UTC)
            assert (await client.post(responses_url, json=minimal)).status_code == 200

            month = now_business().date().replace(day=1).isoformat()
            params = {"month": month}
            assert (await client.get("/satisfaction/results", params=params)).status_code == 401
            for roles in (("salesperson",), ("sales_manager",)):
                app.dependency_overrides[get_current_user] = lambda: make_user(101, roles=roles)
                own = await client.get("/satisfaction/results", params=params)
                assert own.status_code == 200
                assert own.json()["data"]["total"] == 2
                assert {row['salesperson_id'] for row in own.json()['data']['summary']} == {101}
            app.dependency_overrides[get_current_user] = lambda: make_user(101, roles=("admin",))
            result = (await client.get("/satisfaction/results", params=params)).json()["data"]
            assert result["total"] == 2
            unnamed = next(item for item in result["items"] if item["score"] == 60)
            assert unnamed["answers"]["customer_name"] == "最小客户"
            assert unnamed["name"] == "张三"
            submitted_at = datetime.fromisoformat(unnamed["created_at"].replace("Z", "+00:00"))
            if submitted_at.tzinfo is None:
                submitted_at = submitted_at.replace(tzinfo=UTC)
            assert submission_started <= submitted_at <= submission_finished
            assert unnamed["answers"]["evaluation_date"] is None
            assert unnamed["answers"]["contacted_salesperson"] == ""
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


@pytest.mark.anyio
async def test_salesperson_results_scope_applies_to_summary_count_pages_and_filters():
    engine = make_engine()
    for model in (Department, User, SatisfactionLink, SatisfactionResponse):
        model.__table__.create(engine, checkfirst=True)
    app = FastAPI()
    app.include_router(router)
    register_exception_handlers(app)
    try:
        with Session(engine, expire_on_commit=False) as db:
            db.add_all([User(id=i, name=name, username=str(i), password_hash='unused')
                        for i, name in [(101, '本人'), (102, '另一位业务员'), (103, '暂无答卷')]])
            for owner, count in [(101, 25), (102, 9)]:
                for i in range(count):
                    db.add(SatisfactionResponse(
                        id=uuid4(), salesperson_id=owner, salesperson_name='本人' if owner == 101 else '另一位业务员',
                        template_version=1, score_tenths=600 if owner == 101 and i % 2 == 0 else 1000,
                        answers={'customer_name': f'{owner}的客户{i}', 'scores': [5] * 12,
                                 'evaluation_date': '2026-11-10'},
                        created_at=datetime(2026, 12, 10, 12, i, tzinfo=UTC),
                    ))
            db.add(SatisfactionResponse(
                id=uuid4(), salesperson_id=101, salesperson_name='本人', template_version=1,
                score_tenths=1000, answers={'customer_name': '上月提交', 'scores': [5] * 12,
                                          'evaluation_date': '2026-12-10'},
                created_at=datetime(2026, 11, 10, 12, tzinfo=UTC),
            ))
            db.commit()
            session = SyncSessionAsAsync(db)
            app.dependency_overrides[get_db] = lambda: session
            params = {'month': '2026-12-01', 'page_size': 5}
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                for roles in [('salesperson',), ('sales_manager',)]:
                    app.dependency_overrides[get_current_user] = lambda: make_user(101, roles=roles, data_scope='all')
                    seen = set()
                    for page in range(1, 6):
                        response = await client.get('/satisfaction/results', params={**params, 'page': page})
                        assert response.status_code == 200
                        assert response.headers['cache-control'] == 'no-store'
                        data = response.json()['data']
                        assert data['total'] == 25 and len(data['items']) == 5
                        assert data['summary'] == [{'salesperson_id': 101, 'name': '本人', 'count': 25,
                                                   'average': 79.2, 'passing': 12, 'needs_followup': 13}]
                        assert all(row['answers']['customer_name'].startswith('101的客户') for row in data['items'])
                        assert not (seen & {row['id'] for row in data['items']})
                        seen.update(row['id'] for row in data['items'])
                    assert len(seen) == 25
                    for other_id in (102, 999):
                        denied = await client.get('/satisfaction/results', params={**params, 'salesperson_id': other_id})
                        assert denied.status_code == 403
                    assert (await client.get('/satisfaction/results', params={**params, 'salesperson_id': 101})).json()['data']['total'] == 25
                    low = (await client.get('/satisfaction/results', params={**params, 'low_score_only': True})).json()['data']
                    assert low['total'] == 13 and all(row['score'] == 60 for row in low['items'])
                    old = (await client.get('/satisfaction/results', params={'month': '2026-11-01'})).json()['data']
                    assert old['total'] == 1 and old['items'][0]['answers']['customer_name'] == '上月提交'
                app.dependency_overrides[get_current_user] = lambda: make_user(102, roles=('salesperson',))
                assert (await client.get('/satisfaction/results', params=params)).json()['data']['total'] == 9
                app.dependency_overrides[get_current_user] = lambda: make_user(103, roles=('salesperson',))
                empty = (await client.get('/satisfaction/results', params=params)).json()['data']
                assert empty['total'] == 0 and empty['summary'] == [] and empty['items'] == []
                app.dependency_overrides[get_current_user] = lambda: make_user(101, roles=('finance',))
                assert (await client.get('/satisfaction/results', params=params)).status_code == 403
                app.dependency_overrides[get_current_user] = lambda: make_user(101, roles=('admin',))
                all_results = (await client.get('/satisfaction/results', params=params)).json()['data']
                assert all_results['total'] == 34
                assert {row['salesperson_id'] for row in all_results['summary']} == {101, 102}
                assert (await client.get('/satisfaction/results', params={**params, 'salesperson_id': 102})).json()['data']['total'] == 9
                # 全站分页可能记住 50/100；满意度不能因此 422，实际按 20 条返回。
                oversized = await client.get('/satisfaction/results', params={**params, 'page_size': 50})
                assert oversized.status_code == 200
                oversized_data = oversized.json()['data']
                assert oversized_data['page_size'] == 20
                assert len(oversized_data['items']) == 20
                app.dependency_overrides.pop(get_current_user)
                assert (await client.get('/satisfaction/results', params=params)).status_code == 401
    finally:
        engine.dispose()
