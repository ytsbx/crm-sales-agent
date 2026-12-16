from datetime import UTC, datetime

import pytest
from app.modules.oa.metric_router import metric_access, MetricAccess, MetricQuery
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from app.modules.oa.sales_metric import SalesMetric
from app.modules.oa.sales_metric import read_sales_metric
from test_shipment_board import board, _seed, DAY8, DAY9


def sample(**changes):
    fields = dict(tenant_id="demo", rule_version=1, entity_ref="company",
                  period_start=DAY8.date(), period_end=DAY9.date(),
                  unit="CNY", value="0", status="complete", reason=None,
                  as_of=datetime(2026, 12, 10, microsecond=123000, tzinfo=UTC),
                  evidence_refs=("fixture-1",), result_id="result-1", correction_of=None)
    return SalesMetric(**dict(fields, **changes))


@pytest.mark.parametrize("changes", [
    {"value": "1e5"}, {"unit": "USD"}, {"correction_of": "result-1"},
    {"evidence_refs": ()}, {"status": "partial", "reason": "缺金额"},
    {"status": "missing", "value": None}, {"period_end": DAY8.date()},
    {"cost": "10"}, {"value": None}, {"evidence_refs": ("a", "a")},
])
def test_invalid_metric(changes):
    with pytest.raises(ValidationError):
        sample(**changes)


@pytest.mark.anyio
async def test_local_metric_roundtrip(board, monkeypatch):
    from types import SimpleNamespace

    db, session = board
    await _seed(db, session, 1, owner=8, pay_amount="100")
    async def read_snapshot():
        return await read_sales_metric(
            session, user=SimpleNamespace(data_scope="self", id=8), tenant_id="demo",
            entity_ref="staff-8", period_start=DAY8.date(), period_end=DAY9.date(),
            rule_version=1, as_of=sample().as_of, result_id="result-1", evidence_refs=("fixture-1",),
        )

    from app.main import app
    grant = MetricQuery(entity_ref="staff-8", purpose="display", rule_version=1,
                        period_start=DAY8.date(), period_end=DAY9.date())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        path = "/integration/v1/metrics/sales_net"
        params = dict(entity_ref="staff-8", purpose="display", rule_version=1,
                      period_start="2026-12-08", period_end="2026-12-09")
        assert (await client.get(path, params=params)).status_code == 400
        client.headers["X-Request-ID"] = "demo-1"
        denied = await client.get(path, params=params)
        assert denied.status_code == 403 and denied.json()["error_code"] == "CAPABILITY_DISABLED"
        monkeypatch.setitem(app.dependency_overrides, metric_access,
                            lambda: MetricAccess("demo", grant, read_snapshot))
        data = (await client.get(path, params=params)).json()
        assert data == (await read_snapshot()).model_dump(mode="json")
        assert data["as_of"].endswith(".123Z")
        assert float(data["value"]) == 100
        for change in (dict(entity_ref="staff-9"), dict(purpose="payroll"), dict(rule_version=2)):
            assert (await client.get(path, params={**params, **change})).status_code == 403

        assert (await client.get(path + "?purpose=ai", params=[*params.items(), ("purpose", "ai")])).status_code == 400
        monkeypatch.setitem(app.dependency_overrides, metric_access,
                            lambda: MetricAccess("other", grant, read_snapshot))
        mismatch = await client.get(path, params=params)
        assert mismatch.status_code == 409 and "value" not in mismatch.json()
