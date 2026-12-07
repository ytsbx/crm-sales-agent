"""产品与 SKU CSV 导出。

导入功能已按业务要求下线：产品与 SKU 的新增统一走产品中心表单 / 接口，
不再接受 CSV 批量导入，也不再有导入模板。这里只保留导出列定义和行组装。
"""
from app.core.timebase import to_business


PRODUCT_EXPORT_HEADERS = [
    "产品名称",
    "状态",
    "SKU 数",
    "创建时间",
]

SKU_EXPORT_HEADERS = [
    "SKU编码",
    "产品名称",
    "规格名称",
    "规格",
    "颜色",
    "材质",
    "单位",
    "起订量",
    "状态",
    "创建时间",
]

PACKAGING_COLUMNS = {'bulk_length': '大货包装长(mm)', 'bulk_width': '大货包装宽(mm)', 'bulk_height': '大货包装高(mm)', 'bulk_gross_weight': '大货包装含包装重量(kg)', 'express_length': '快递包装长(mm)', 'express_width': '快递包装宽(mm)', 'express_height': '快递包装高(mm)', 'express_gross_weight': '快递包装含包装重量(kg)', 'carton_length': '外箱长(mm)', 'carton_width': '外箱宽(mm)', 'carton_height': '外箱高(mm)', 'carton_weight': '整件毛重(kg)'}
SKU_EXPORT_HEADERS += list(PACKAGING_COLUMNS.values())


def product_export_row(product, sku_count: int) -> list:
    return [
        product.name,
        product.status,
        sku_count,
        to_business(product.created_at).strftime("%Y-%m-%d") if product.created_at else "",
    ]


def sku_export_row(sku, product_name: str | None) -> list:
    return [
        sku.sku_code,
        product_name or "",
        sku.name or "",
        sku.specification or "",
        sku.color or "",
        sku.material or "",
        sku.unit or "",
        sku.moq if sku.moq is not None else "",
        sku.status,
        to_business(sku.created_at).strftime("%Y-%m-%d") if sku.created_at else "",
    ] + [getattr(sku, field, None) if getattr(sku, field, None) is not None else "" for field in PACKAGING_COLUMNS]
