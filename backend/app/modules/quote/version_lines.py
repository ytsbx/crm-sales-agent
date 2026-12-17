"""跨版本只按唯一商品身份匹配，不按报价行位置推断。"""
from collections import defaultdict


def sku_groups(previous, current):
    groups = defaultdict(lambda: ([], []))
    for side, items in enumerate((previous, current)):
        for item in items:
            if item.sku_id and not item.inquiry_id:
                groups[item.sku_id][side].append(item)
    return groups


def unmatched_reason(before, after):
    if len(before) > 1 or len(after) > 1:
        return "同一 SKU 有多条明细，无法唯一对应"
    if not before:
        return "本版新增"
    if not after:
        return "本版移除"
    return None
