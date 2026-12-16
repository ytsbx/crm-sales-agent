"""CRM 内部销售核对，沿用调用人的可见范围，不向 OA 开放访问权限。"""
from datetime import date, datetime, time
from decimal import Decimal

from app.core.data_scope import scoped_owner_ids
from app.modules.analytics.service import _performance_totals
from app.modules.shipment.service import _missing_board_dates


async def sales_facts(session, *, user, period_start: date, period_end: date) -> dict:
    """北京时间左闭右开，仅提供销售净额，不推算回款或提成。"""
    if period_end <= period_start:
        raise ValueError("结束日期须晚于开始日期")
    owners = await scoped_owner_ids(session, user)
    months = await _performance_totals(
        session, datetime.combine(period_start, time.min),
        datetime.combine(period_end, time.min), owners,
    )
    missing_dates = await _missing_board_dates(session, owners)
    missing_amounts = sum(row["missing"] for row in months.values())
    count = sum(row["count"] for row in months.values())
    amount = sum((row["amount"] for row in months.values()), Decimal(0))
    status = "complete"
    if missing_dates or missing_amounts:
        status = "partial" if count else "missing"
    elif not count:
        status = "missing"
    return {
        "value": format(amount, "f") if status == "complete" else None,
        "unit": "CNY", "status": status, "count": count,
        "missing_dates": missing_dates, "missing_amounts": missing_amounts,
    }
