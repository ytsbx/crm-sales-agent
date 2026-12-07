"""线索 CSV 导出。

CSV 编解码的公共部分在 `app/core/csvio.py`。
"""

from app.core.timebase import to_business
from app.modules.lead.service import STATUS_LABEL

EXPORT_HEADERS = [
    "线索名称",
    "公司名称",
    "联系人",
    "手机号",
    "邮箱",
    "省份",
    "来源",
    "状态",
    "跟进人",
    "最近跟进",
    "创建时间",
]


def lead_export_row(lead, follower_names: str | None) -> list:
    return [
        lead.name,
        lead.company_name or "",
        lead.contact_name or "",
        lead.mobile or "",
        lead.email or "",
        lead.region or "",
        lead.source or "",
        STATUS_LABEL.get(lead.status, lead.status),
        follower_names or "",
        to_business(lead.last_followup_at).strftime("%Y-%m-%d") if lead.last_followup_at else "",
        to_business(lead.created_at).strftime("%Y-%m-%d") if lead.created_at else "",
    ]
