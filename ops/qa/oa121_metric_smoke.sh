#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../.."
oa="$PWD/../OA/tongxu-workplace"
D=$(mktemp -d /tmp/oa-sales-check.XXXXXX)
trap 'rm -rf -- "$D"' EXIT
ref=$(git -C "$oa" rev-parse "${OA_REF:-origin/feature/oa-foundation-complete}^{commit}")
echo "OA $ref"
git -C "$oa" archive "$ref" backend | tar -x -C "$D"
cp ops/qa/oa121_metric_replay.py "$D/backend/tests/"
env -i PATH=/usr/bin:/bin PYTHONPATH=backend DATABASE_URL=postgresql+asyncpg://audit@127.0.0.1:1/audit_never_connect backend/.venv/bin/python - "$D/backend/tests" <<'PY'
import sys,json
from pathlib import Path
from datetime import date,datetime,UTC
from app.modules.oa.sales_metric import SalesMetric, read_sales_metric
import asyncio
from contextlib import contextmanager
from types import SimpleNamespace
sys.path.insert(0, "backend/tests")
from test_shipment_board import board, _seed, NOW
from test_sales_review import sample, parse_page, import_orders, save_report

async def calculated():
    orders, report = sample()
    records = parse_page(dict(code=0, page_index=1, has_next=False, orders=orders), 1)["items"]
    with contextmanager(board.__wrapped__)() as (db, session):
        for slip, oid in enumerate([int(r["order_id"]) for r in records] + [1], 1):
            await _seed(db, session, slip, owner=8, o_id=oid, order_type="普通订单,供销Plus")
        await import_orders(session, records, captured_at=NOW, offline_shop_ids=set())
        db.commit()
        versions = {int(r["order_id"]): r["sales_review"]["version"] for r in records}
        assert await save_report(session, {r[0] for r in report}, report, versions) == 16
        db.commit()
        return await read_sales_metric(session, user=SimpleNamespace(data_scope="self", id=8),
            tenant_id="demo", entity_ref="staff-8", rule_version=1,
            period_start=date(2026,12,8), period_end=date(2026,12,9),
            as_of=datetime(2026,12,10,tzinfo=UTC), evidence_refs=("fixture-1",), result_id="r0")

async def crm_response(row, previous=None):
    from httpx import ASGITransport, AsyncClient
    from contextlib import asynccontextmanager
    from fastapi import FastAPI
    from pydantic import SecretStr
    from app.modules.oa.metric_router import router, MetricQuery
    from app.modules.oa.archive_access import install_archive_access, Grant
    from app.modules.oa.result_archive import archive, history
    app = FastAPI()
    app.include_router(router)

    query = MetricQuery(entity_ref=row.entity_ref, purpose="display", rule_version=row.rule_version,
                        period_start=row.period_start, period_end=row.period_end)
    params = query.model_dump(mode="json")
    path = "/integration/v1/metrics/sales_net"

    with contextmanager(board.__wrapped__)() as (db, session):
        history.create(db.get_bind())
        if previous is not None:
            await archive(session, "demo", previous)
        assert await archive(session, "demo", row) == row
        assert await archive(session, "demo", row) == row
        db.commit()

        @asynccontextmanager
        async def sessions():
            yield session

        grant = Grant(SecretStr("isolated-metric"), "demo", query)
        install_archive_access(app, grant, sessions)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                               headers={"X-Request-ID": "check-" + row.result_id}) as client:
            assert (await client.get(path, params=params)).status_code == 403
            client.headers["Authorization"] = "Bearer isolated-metric"
            for key, value in (("purpose", "payroll"), ("entity_ref", "staff-9")):
                assert (await client.get(path, params={**params, key: value})).status_code == 403
            response = await client.get(path, params=params)
            assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
            assert response.json() == row.model_dump(mode="json")
            assert (await client.get(path, params=params)).json() == response.json()
            return response.text


out=Path(sys.argv[1])
schema=json.loads(next(Path('..').glob('CRM负责人*V1.2.1/*/*/handoff.openapi.json')).read_text())['components']['schemas']['Metric']
(out/'metric.schema.json').write_text(json.dumps(schema))
with (out/'metric.jsonl').open('w') as f:
    first=asyncio.run(calculated())
    print(asyncio.run(crm_response(first)),file=f)
    for i,(status,value) in enumerate([('complete','0.00'),('missing',None),
                                      ('pending_review',None),('partial',None),('complete','585.00')], start=1):
        row=SalesMetric(tenant_id='demo',entity_ref='staff-8',rule_version=1,unit='CNY',
            period_start=date(2026,12,8),period_end=date(2026,12,9),as_of=datetime(2026,12,10,i,tzinfo=UTC),
            status=status,value=value,reason=None if value else '待核对来源',
            evidence_refs=('fixture-1',) if value else (),result_id=f'r{i}',correction_of='r0' if i==5 else None)
        print(asyncio.run(crm_response(row, first if row.correction_of else None)),file=f)
PY
cd "$D/backend"
env -i PATH=/usr/bin:/bin PYTHONPATH="${OA_TEST_DEPS:-}" DJANGO_SETTINGS_MODULE=config.test_settings "$oa/.venv/bin/python" manage.py test tests.oa121_metric_replay -v 2
