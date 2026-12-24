from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from sqlalchemy.orm import Session
from starlette.requests import Request

from app.core.errors import AppError
from app.modules.inquiry import router, service
from app.modules.inquiry.model import CustomInquiry
from app.modules.inquiry.schema import CustomInquiryUpdate, CustomInquiryRevise
from app.modules.quote import service as quotes
from app.modules.quote.model import Quote, QuoteVersion, QuoteItem
from tests.conftest import SyncSessionAsAsync, make_user
from tests.test_oa_sample_inquiry_flow import _engine


@pytest.mark.parametrize("prices", [
    [], None, [{"price":"0"}], [{"price": "-1"}], [{"price": "0.00001"}],
    [{"price": 5}, {"price": 8}], [{"price": 1, "spec": " A "}, {"price": 2, "spec": "a"}],
    [{"price": 5, "currency": "USD"}],
])
def test_bad_factory_prices(prices):
    with pytest.raises(ValidationError):
        CustomInquiryUpdate(factory_prices=prices)


@pytest.mark.anyio
async def test_price_selection_and_revision(monkeypatch):
    engine = _engine()
    for table in (Quote, QuoteVersion, QuoteItem):
        table.__table__.create(engine)
    approval = AsyncMock()
    monkeypatch.setattr(service, "require_price_approval", approval)
    monkeypatch.setattr(quotes.pricing_service, "resolve_min_margin", AsyncMock(return_value=(Decimal(".15"), False)))
    with Session(engine, expire_on_commit=False) as raw:
        row = CustomInquiry(id=1, title="浴桶", customer_id=1, created_by=101, inquiry_no="XQ1",
                            extra={"factory_price": "28", "oa_draft": {"fields": {}}})
        raw.add(row)
        raw.commit()
        db = SyncSessionAsAsync(raw)
        user = make_user(101, data_scope="all")
        request = Request({"type":"http", "headers":[]})
        first = {"price":"36.0001", "spec":"标准"}
        await router.update_inquiry(1, CustomInquiryUpdate(factory_prices=[first]), request, user, db)
        assert row.extra["factory_price"] == "36.0001"
        prices = [first, {"price":"52", "spec":" 加大 ", "note":"内部"}]
        await router.update_inquiry(1, CustomInquiryUpdate(factory_prices=prices), request, user, db)
        assert "factory_price" not in row.extra and "oa_draft" in row.extra
        assert approval.await_count == 2
        result = await router.revise_inquiry(1, CustomInquiryRevise(title="新版"), request, user, db)
        assert "factory_prices" not in raw.get(CustomInquiry, result["data"]["id"]).extra
        assert row.extra["factory_prices"][1]["note"] == "内部"
        raw.add(Quote(id=1, quote_no="Q1", customer_id=1))
        raw.flush()
        async def build(spec, cost):
            return await quotes._build_custom_item_snapshot(
                db, version=QuoteVersion(id=1, quote_id=1, currency="CNY"), role_codes=[],
                inquiry_id=1, item_name=None, quantity=Decimal(2), quoted_price=Decimal(80),
                unit_cost=Decimal(cost), logistics_cost=None, spec_snapshot=spec,
                remark=None, opportunity_item_id=None)
        for spec, cost in [(None,52), ("标准",52), ("加大",36)]:
            with pytest.raises(AppError, match="工厂报价"):
                await build(spec, cost)
        item = await build("加大",52)
        assert (item.spec_snapshot,item.cost_snapshot,item.profit_snapshot) == ("加大",52,28)
        assert not item.remark
        await quotes._check_registered_costs(db, [item])
        item.cost_snapshot = Decimal(0)
        with pytest.raises(AppError, match="重新选择"):
            await quotes._check_registered_costs(db, [item])
        row.extra = {}
        for cost in (0, 30):
            with pytest.raises(AppError, match="登记出厂价"):
                await build(None, cost)
        row.extra = {"factory_price": "0"}
        with pytest.raises(AppError, match="大于 0"):
            await build(None, 0)
        row.extra = {"factory_price": "36"}
        with pytest.raises(AppError, match="重新选择"):
            await build(None, 35)
        assert (await build(None, 36)).cost_snapshot == 36


def test_zero_legacy_registration_rejected():
    with pytest.raises(ValidationError):
        CustomInquiryUpdate(factory_price="0.0000")
