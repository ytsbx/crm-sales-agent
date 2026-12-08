"""CSV 批量导入已按业务要求整体下线，模板入口也不应再注册。"""

from app.main import app


def test_csv_import_endpoints_are_gone():
    paths = app.openapi()["paths"]
    removed = (
        "/api/v1/customers/import",
        "/api/v1/customers/import-template",
        "/api/v1/leads/import",
        "/api/v1/leads/import-template",
        "/api/v1/price-rules/import",
        "/api/v1/price-rules/import-template",
        "/api/v1/customer-price-rules/import",
        "/api/v1/customer-price-rules/import-template",
        "/api/v1/costs/import",
        "/api/v1/costs/import-template",
        "/api/v1/products/import",
        "/api/v1/products/import-template",
        "/api/v1/skus/import",
        "/api/v1/skus/import-template",
    )
    for path in removed:
        assert path not in paths


def test_csv_exports_remain():
    paths = app.openapi()["paths"]
    for path in (
        "/api/v1/customers/export",
        "/api/v1/leads/export",
        "/api/v1/products/export",
        "/api/v1/skus/export",
    ):
        assert path in paths
