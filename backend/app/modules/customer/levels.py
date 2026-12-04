"""未分级在客户档案中保持 NULL/空串；UNRATED 仅用于筛选与规则选择。"""
from sqlalchemy import false, func, or_

UNRATED = "UNRATED"
LEVEL_NAMES = {"A": "核心", "B": "重要", "C": "一般", "D": "一般"}
LEVEL_INPUT = {"核心": "A", "重要": "B", "一般": "C"}


def level_filter(column, levels):
    """单个/多个等级规则统一覆盖历史 NULL 和空串。"""
    if isinstance(levels, str):
        levels = [levels]
    rated = [level for level in levels if level != UNRATED]
    clauses = [column.in_(rated)] if rated else []
    if UNRATED in levels:
        clauses.append(func.trim(func.coalesce(column, "")) == "")
    return or_(*clauses) if clauses else false()


def level_label(level):
    return "未分级" if not level or level == UNRATED else LEVEL_NAMES.get(level, level)


def import_level(value):
    cleaned = (value or "").strip()
    return LEVEL_INPUT.get(cleaned, cleaned) or None


def level_code(level):
    return (level or "").strip() or UNRATED
