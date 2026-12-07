import httpx
import pytest
from sqlalchemy import select

from app.modules.product import jst_sync as sync
from app.modules.product.model import Product, Sku
from test_jst_product_sync import catalog, record


@pytest.mark.anyio
async def test_404_keeps_previous_sku_and_product_images(catalog):
    db, session = catalog
    good_sku = 'https://example.org/sku-good.png'
    good_style = 'https://example.org/style-good.png'
    await sync.apply_records(session, [record(pic=good_sku, style_image=good_style)])
    await session.commit()

    calls = []

    async def checker(url):
        calls.append(url)
        return not url.endswith('-bad.png')

    # Neither address changed: an unchanged image is not probed every minute.
    await sync.apply_records(
        session, [record(pic=good_sku, style_image=good_style)], image_checker=checker,
    )
    assert calls == []

    await sync.apply_records(
        session,
        [record(pic='https://example.org/sku-bad.png', style_image='https://example.org/style-bad.png')],
        image_checker=checker,
    )
    await session.commit()

    sku = db.scalars(select(Sku)).one()
    product = db.scalars(select(Product)).one()
    assert sku.source_image_url == good_sku
    assert product.source_image_url == good_style
    assert set(calls) == {
        'https://example.org/style-bad.png',
        'https://example.org/sku-bad.png',
    }


@pytest.mark.anyio
async def test_bad_pic_big_falls_back_to_good_pic(catalog):
    db, session = catalog
    good = 'https://example.org/pic-good.png'

    async def checker(url):
        return not url.endswith('pic-big-bad.png')

    await sync.apply_records(
        session,
        [record(pic_big='https://example.org/pic-big-bad.png', pic=good)],
        image_checker=checker,
    )
    await session.commit()
    assert db.scalars(select(Sku)).one().source_image_url == good


@pytest.mark.anyio
async def test_timeout_or_403_is_not_treated_as_bad(catalog):
    db, session = catalog
    new = 'https://example.org/new-but-unknown.png'

    async def checker(url):
        return None  # timeout / 403 / 5xx all use the "unknown, keep it" branch

    await sync.apply_records(session, [record(pic=new)], image_checker=checker)
    await session.commit()
    assert db.scalars(select(Sku)).one().source_image_url == new


@pytest.mark.anyio
async def test_image_check_only_marks_404_and_410_as_bad():
    seen = []

    def handler(request):
        seen.append(request.method)
        if request.url.path == '/gone':
            return httpx.Response(410)
        if request.url.path == '/missing':
            return httpx.Response(404)
        if request.url.path == '/head-not-supported' and request.method == 'HEAD':
            return httpx.Response(405)
        if request.url.path == '/forbidden':
            return httpx.Response(403)
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await sync.check_image_url('https://images.example/gone', client=client) is False
        assert await sync.check_image_url('https://images.example/missing', client=client) is False
        assert await sync.check_image_url('https://images.example/forbidden', client=client) is True
        assert await sync.check_image_url('https://images.example/head-not-supported', client=client) is True
    assert seen.count('GET') >= 3  # 404/410 confirm with GET; 405 falls back to GET
