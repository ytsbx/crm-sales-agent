import pytest

from app.core.errors import AppError
from app.modules.product.source_fields import require_source_readonly


@pytest.mark.parametrize('field', ['name', 'source_image_url'])
def test_product_source_fields_reject_edits(field):
    with pytest.raises(AppError, match='聚水潭同步'):
        require_source_readonly([field])


@pytest.mark.parametrize('field', ['sku_code', 'name', 'source_image_url', 'specification', 'weight', 'status'])
def test_sku_source_fields_reject_edits(field):
    with pytest.raises(AppError, match='聚水潭同步'):
        require_source_readonly([field], is_sku=True)


def test_local_card_fields_remain_editable():
    require_source_readonly(['department_id', 'remark'])
    require_source_readonly(['color', 'material', 'carton_qty', 'carton_length', 'carton_weight', 'moq', 'selling_point_1'], is_sku=True)


@pytest.mark.parametrize('field', ['color', 'unit', 'unit_net_weight'])
def test_jst_catalog_source_fields_reject_edits(field):
    with pytest.raises(AppError, match='聚水潭同步'):
        require_source_readonly([field], is_sku=True, is_catalog_sku=True)
    require_source_readonly([field], is_sku=True)


def test_writeback_routes_removed():
    from app.modules.product.router import router
    assert not any('writeback' in getattr(route, 'path', '') for route in router.routes)
