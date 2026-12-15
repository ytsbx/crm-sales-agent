"""Exercise mounted endpoints without starting any workers or opening a database."""
import httpx
import pytest

from app.core.config import settings
from app.main import app


@pytest.mark.anyio
async def test_only_historical_sales_writes_are_gone():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
        for method, path in [
            ("POST", "/orders"), ("POST", "/quote-versions/1/convert-to-order"),
            ("POST", "/order-drafts"), ("POST", "/order-drafts/1/confirm"),
            ("PATCH", "/orders/1"), ("POST", "/orders/1/shipments/2/ship"),
            ("POST", "/orders/1/returns"), ("POST", "/returns/1/refund"),
            ("POST", "/payments"), ("POST", "/payments/1/confirm"),
            ("DELETE", "/payments/1/voucher"), ("POST", "/receivables"),
        ]:
            response = await client.request(method, settings.api_prefix + path, json={})
            assert response.status_code == 410, (path, response.text)
        for method, path in [
            ("GET", "/orders/1"), ("GET", "/order-drafts/1"), ("GET", "/payments"),
            ("GET", "/receivables/jst"), ("POST", "/orders/jst/1/quote-link/2"),
            ("POST", "/shipments/customer-claim/confirm"),
        ]:
            response = await client.request(method, settings.api_prefix + path)
            assert response.status_code in (401, 403), (path, response.text)
