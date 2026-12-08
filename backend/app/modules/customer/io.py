"""客户 CSV 导出。

CSV 编解码的公共部分在 `app/core/csvio.py`。
"""

from app.core.timebase import to_business
from app.modules.customer.levels import level_label
from app.modules.customer.model import Customer

EXPORT_HEADERS = [
    "客户名称",
    "客户简称",
    "等级",
    "省份",
    "详细地址",
    "来源",
    "跟进人",
    "状态",
    "公海/私海",
    "最近跟进",
    "创建时间",
]


def customer_export_row(customer: Customer, follower_names: str | None) -> list:
    return [
        customer.name,
        customer.short_name or "",
        level_label(customer.level) if customer.level else "",
        customer.region or "",
        customer.address or "",
        customer.source or "",
        follower_names or "",
        customer.status,
        "公海" if customer.pool_status == "public" else "私海",
        to_business(customer.last_followup_at).strftime("%Y-%m-%d") if customer.last_followup_at else "",
        to_business(customer.created_at).strftime("%Y-%m-%d") if customer.created_at else "",
    ]
