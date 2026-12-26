"""不加载 CRM lifespan 的只读 ASGI 性能回归。"""
import json
from decimal import Decimal

import httpx
import pytest
from fastapi import FastAPI

from app.core import read_performance
from app.core.jsonio import DecimalJSONResponse, exact_json_dumps


def test_json_text_escaping_and_exact_amounts():
    text = '中文/ 😀 "换行\n\t\\ \0'
    value = {text: [text, 1.5, None, False], 4: True}
    assert exact_json_dumps(value) == json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    assert exact_json_dumps(Decimal('99999999999999.9900')) == '99999999999999.9900'


@pytest.mark.anyio
async def test_compress_only_large_publicly_negotiated_list_responses():
    app = FastAPI(default_response_class=DecimalJSONResponse)
    app.add_middleware(read_performance.ReadPerformanceMiddleware, prefix='/api/v1')
    data = [{'name': f'商品{i}', 'amount': Decimal('99999999999999.9900')} for i in range(5000)]

    @app.get('/api/v1/pricing/sku-options')
    @app.get('/api/v1/skus/overview')
    @app.post('/api/v1/pricing/sku-options')
    @app.get('/api/v1/auth/me')
    async def rows(small: bool = False):
        return data[:2] if small else data

    url = '/api/v1/pricing/sku-options'
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        plain = await client.get(url, headers={'accept-encoding': 'identity'})
        compressed = await client.get(url, headers={'accept-encoding': 'gzip, deflate, br'})
        assert compressed.headers['content-encoding'] == 'gzip'
        assert 'Accept-Encoding' in compressed.headers['vary']
        assert int(compressed.headers['content-length']) < len(plain.content) // 3
        assert plain.content == compressed.content == exact_json_dumps(data).encode()
        for other in (plain, await client.get(url + '?small=true'), await client.get('/api/v1/auth/me'),
                      await client.get('/api/v1/skus/overview?export_xlsx=1'),
                      await client.get(url, headers={'accept-encoding': 'br,gzip;q=0'}), await client.post(url)):
            assert 'content-encoding' not in other.headers


@pytest.mark.anyio
async def test_slow_request_logs_route_template_only(caplog, monkeypatch):
    app = FastAPI()
    app.add_middleware(read_performance.ReadPerformanceMiddleware, prefix='/api/v1')
    ticks = iter([0, 1.1, 2.1, 2.2])
    monkeypatch.setattr(read_performance, 'perf_counter', lambda: next(ticks))

    @app.get('/api/v1/customers/{customer_id}')
    async def detail(customer_id: int):
        return {'name': 'private_name'}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        for _ in range(2):
            await client.get('/api/v1/customers/99001?keyword=private_keyword')
    logs = [r.getMessage() for r in caplog.records if r.name == 'crm.performance']
    assert logs == ['slow_read route=/api/v1/customers/{customer_id} status=200 elapsed_ms=1100']
