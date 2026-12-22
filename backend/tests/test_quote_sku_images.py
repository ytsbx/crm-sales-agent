"""报价选项图片来自所选 SKU，未维护时留空；仅使用隔离替身。"""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.modules.pricing.router import products_for_pricing


@pytest.mark.anyio
async def test_quote_options_keep_sku_identity_and_prefer_its_image():
    def sku(id, image):
        return SimpleNamespace(id=id, sku_code=f'SKU-{id}', crm_code=f'SKU-{id}', name=f'规格{id}',
                               specification='独立规格', source_image_url=image,
                               moq=1, unit='件', weight=None, jst_id=id if id == 1 else None,
                               jst_bundle_code='KIT' if id == 2 else None)

    rows = [(sku(1, '/sku.png'), '系列名称', None, '/product.png'),
            (sku(2, None), '系列名称', None, '/product.png'),
            (sku(3, None), '无图系列', None, None)]
    result = SimpleNamespace(all=lambda: rows)
    session = SimpleNamespace(execute=AsyncMock(return_value=result))
    data = (await products_for_pricing(None, session))['data']
    assert [row['source_image_url'] for row in data] == ['/sku.png', None, None]
    assert [row['reference_images'] for row in data] == [['/product.png'], ['/product.png'], []]
    assert [row['source_price_readonly'] for row in data] == [True, True, False]
    assert data[0]['name'] == '规格1'
    assert data[0]['sku_code'] == 'SKU-1'
    # 图片随原选项 JOIN 一次取出，不增加逐 SKU 查询。
    session.execute.assert_awaited_once()
    assert 'products.source_image_url' in str(session.execute.call_args.args[0])
