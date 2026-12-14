"""聚水潭单向同步字段：CRM 人工入口不可修改。"""
from app.core.errors import AppError, ErrorCode

PRODUCT_SOURCE_FIELDS = frozenset({'name', 'source_image_url'})
SKU_SOURCE_FIELDS = frozenset({'sku_code', 'name', 'source_image_url', 'specification', 'weight', 'jst_enabled', 'status'})
SKU_CATALOG_SOURCE_FIELDS = frozenset({'color', 'unit', 'unit_net_weight'})


def require_source_readonly(changed: list[str], *, is_sku: bool = False, is_catalog_sku: bool = False) -> None:
    fields = SKU_SOURCE_FIELDS if is_sku else PRODUCT_SOURCE_FIELDS
    if is_catalog_sku:
        fields = fields | SKU_CATALOG_SOURCE_FIELDS
    if fields.intersection(changed):
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, '该字段从聚水潭同步，请在聚水潭修改', 409)
