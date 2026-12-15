"""字段级人工维护标记。

规则很短：
- 管理员在 CRM 表单里手工改过某个字段 → 这个字段打上人工维护标记；
- 聚水潭同步默认直接覆盖，只有带标记的字段不覆盖，改为登记待确认；
- 管理员在待确认里选择“采用聚水潭” → 删除该字段标记，后续恢复自动覆盖；
- 选择“保留本地” → 标记继续保留，聚水潭同一个值不再重复打扰。
"""
from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from app.modules.product.model import Product, Sku

ENTITY_PRODUCT = "product"
ENTITY_SKU = "sku"

#: 聚水潭同步变更通知中的字段名称。
FIELD_LABELS: dict[str, str] = {
    "name": "名称",
    "sku_code": "SKU 编码",
    "source_image_url": "图片",
    "jst_enabled": "启停状态",
    "weight": "重量",
    "unit_net_weight": "单件净重",
    "specification": "规格",
    "color": "颜色",
    "unit": "单位",
    # 2026-12-13：出厂价取聚水潭成本价，基本售价单列；只改业务名称，不改来源。
    "factory_cost": "出厂价（成本价）",
    "sale_price": "基本售价",
    "market_price": "建议零售价",
    "components": "组合装子件",
}


def now() -> datetime:
    return datetime.now(UTC)


def field_label(entity_type: str, field_name: str) -> str:
    if field_name == "name":
        return "产品名称" if entity_type == ENTITY_PRODUCT else "SKU 名称"
    if field_name == "source_image_url":
        return "产品图片" if entity_type == ENTITY_PRODUCT else "SKU 图片"
    return FIELD_LABELS.get(field_name, field_name)


def has_manual_override(entity: Product | Sku, field_name: str) -> bool:
    return field_name in ((entity.manual_fields or {}).get("fields") or {})


def mark_manual_override(
    entity: Product | Sku,
    field_name: str,
    *,
    user_id: int | None,
    at: datetime | None = None,
) -> None:
    """给字段打人工维护标记；整体替换 dict，保证 SQLAlchemy 能检测到 JSON 变化。"""
    current = dict(entity.manual_fields or {})
    fields = dict(current.get("fields") or {})
    fields[field_name] = {
        "by": user_id,
        "at": (at or now()).isoformat(),
    }
    current["fields"] = fields
    entity.manual_fields = current


def clear_manual_override(entity: Product | Sku, field_name: str) -> bool:
    """删除字段标记；返回是否真的删掉了。"""
    current = dict(entity.manual_fields or {})
    fields = dict(current.get("fields") or {})
    if field_name not in fields:
        return False
    fields.pop(field_name, None)
    current["fields"] = fields
    entity.manual_fields = current
    return True


def display_value(entity_type: str, field_name: str, value: Any) -> str:
    if field_name == "jst_enabled":
        if value in (1, "1", True):
            return "启用"
        if value in (0, "0", False):
            return "停用"
        if value in (-1, "-1"):
            return "来源已删除"
    if field_name == "components":
        if not value:
            return "无子件"
        if isinstance(value, dict):
            return "；".join(f"{code}×{qty}" for code, qty in sorted(value.items()))
        return str(value)
    if value is None:
        return "未维护"
    if isinstance(value, Decimal):
        return format(value.normalize(), "f")
    text = str(value).strip()
    if not text:
        return "未维护"
    if field_name == "source_image_url" and len(text) > 80:
        return text[:77] + "..."
    return text


def json_value(value: Any) -> Any:
    """转成 JSON 可存的值；Decimal 转字符串，避免 JSON 序列化丢精度。"""
    if isinstance(value, Decimal):
        return format(value.normalize(), "f")
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_value(v) for v in value]
    return value


def coerce_value(field_name: str, value: Any) -> Any:
    """待确认里的 JSON 值写回对象前，按字段类型还原。"""
    if field_name == "jst_enabled":
        try:
            return int(value)
        except (TypeError, ValueError):
            return None
    if field_name == "weight":
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        try:
            amount = Decimal(str(value))
        except (InvalidOperation, ValueError):
            return None
        return amount if amount.is_finite() and amount >= 0 else None
    return value
