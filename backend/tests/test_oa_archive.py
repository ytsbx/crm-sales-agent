from contextlib import asynccontextmanager
from datetime import timedelta
import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr, ValidationError
from sqlalchemy import select

from app.modules.oa import archive_access as access, metric_router
from app.modules.oa.handoff_models import Comparison, Fulfillment
from app.modules.oa.result_archive import archive, history
from test_oa_sales_metric import sample
from test_shipment_board import board

examples = json.loads(Path(__file__).with_name("oa_archive_examples.json").read_text())


def example(code):
    model = Fulfillment if code == "F01b" else Comparison
    return model.model_validate_json(json.dumps(examples[code]))


@pytest.mark.anyio
async def test_history_and_grants(board):
    db, session = board
    history.create(db.get_bind())
    first = sample(value="584.00")
    scope = metric_router.MetricQuery(entity_ref="company", period_start=first.period_start,
             period_end=first.period_end, rule_version=1, purpose="display")
    assert await archive(session, "demo", first) == first
    assert await archive(session, "demo", sample(value="584.00", result_id="retry")) == first
    corrected = sample(value="585.00", result_id="corrected", as_of=first.as_of + timedelta(hours=1))
    assert (await archive(session, "demo", corrected)).correction_of == first.result_id
    with pytest.raises(ValueError):
        await archive(session, "demo", first)
    with pytest.raises(ValueError):
        await archive(session, "other", first)
    assert db.execute(select(history.c.result_id).order_by(history.c.revision)).scalars().all() == [
        first.result_id, "corrected"]
    for code in examples:
        for _ in range(2):
            await archive(session, "demo", example(code))
    db.commit()

    @asynccontextmanager
    async def sessions():
        yield session

    app = FastAPI()
    app.include_router(metric_router.router)
    app.include_router(access.router)
    grant = access.Grant(SecretStr("local-fixture"), "demo", scope,
                         frozenset({"SO-MIX", "missing"}), frozenset({("Q-01", 1, 2, "display")}))
    order = "/commercial-fulfillments/SO-MIX?from_revision=0"
    quote = "/quote-comparisons/Q-01?base_version=1&current_version=2&purpose=display"
    metric = "/metrics/sales_net"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test/integration/v1/",
                           headers={"X-Request-ID": "test-archive"}) as client:
        assert (await client.get(order)).status_code == 403
        access.install_archive_access(app, grant, sessions)
        assert (await client.get(order)).status_code == 401
        client.headers["Authorization"] = "Bearer local-fixture"
        assert (await client.get(order)).json() == examples["F01b"]
        assert (await client.get(quote)).status_code == 403  # 未绑定具备核价权限的员工
        assert (await client.get(order.replace("MIX", "other"))).status_code == 403
        assert (await client.get(order.replace("SO-MIX", "missing"))).status_code == 404
        assert (await client.get(order[:-1] + "8")).status_code == 409
        assert (await client.get(quote.replace("display", "ai"))).status_code == 403
        params = scope.model_dump(mode="json")
        for _ in range(2):
            data = (await client.get(metric, params=params)).json()
            assert data["value"] == "585.00" and data["correction_of"] == first.result_id
        client.headers["Authorization"] = "Bearer wrong"
        assert (await client.get(metric, params=params)).status_code == 403
    assert len(db.execute(select(history)).all()) == 4


def test_reject_inconsistent_evidence():
    row = example("F01b").model_dump()
    row["finance_cleared"] = None
    with pytest.raises(ValidationError):
        Fulfillment.model_validate(row)
    row = example("F01b").model_dump()
    row["lines"][0]["portions"] *= 2
    with pytest.raises(ValidationError):
        Fulfillment.model_validate(row)
    for field, value in [("currency", "USD"), ("version", 3), ("unit", "件"), ("evidence_refs", [])]:
        comparison = example("F03e").model_dump()
        comparison["current"][field] = value
        with pytest.raises(ValidationError):
            Comparison.model_validate(comparison)
