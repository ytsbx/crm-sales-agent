"""模型仅选择值得关注的差异项。金额、方向和措辞由已核验差异生成。"""
import asyncio
import json
import re
from decimal import Decimal

from app.core.config import settings
from app.modules.agent.runtime import _close_client

LABELS = {"usage": "单件用量", "price": "单价", "loss": "预估损耗率", "cost": "单件成本"}
UNAVAILABLE = "AI 暂不可用，请查看核价差异明细"
PROMPT = (
    "仅比较同工艺的两份预估核价。输入是各差异行的增减值，usage 用量、price 单价、"
    "loss 损耗百分点、cost 单件成本、percent 用量变化百分比。选择至多三行最值得核对的变化，"
    "优先关注成本影响大或用量与价格反向变动的行。仅输出差异行序号的 JSON 数组，如 [2,1]。"
)


def _facts(changes):
    rows = []
    for i, change in enumerate(changes, 1):
        row = {"row": i}
        for key in (*LABELS, "percent"):
            if key not in change:
                continue
            value = str(change[key])
            if not re.fullmatch(r"-?[0-9]{1,32}(?:\.[0-9]{1,12})?", value):
                raise ValueError
            if Decimal(value):
                row[key] = value
        if any(k in row for k in LABELS):
            rows.append(row)
    return rows


def _render(text, rows, changes):
    selected = json.loads(text)
    lookup = {r["row"]: r for r in rows}
    if (not isinstance(selected, list) or not 1 <= len(selected) <= 3
            or any(type(n) is not int or n not in lookup for n in selected)):
        raise ValueError
    parts = []
    for n in dict.fromkeys(selected):
        row = lookup[n]
        change = changes[n - 1]
        material = change.get("name") or f"差异第{n}行"
        reason = {"added": "新增明细", "removed": "移除明细", "replaced": "材料或计量口径变更"}.get(change.get("kind"))
        details = [reason] if reason else []
        for key, label in LABELS.items():
            if key not in row:
                continue
            value = Decimal(row[key])
            delta = "增加" if value > 0 else "减少"
            unit = {"usage": change.get("unit", ""), "price": "元", "loss": "个百分点", "cost": "元"}.get(key, "")
            details.append(f"{label}{delta}{abs(value):f}{unit}")
        if not reason:
            if "loss" in row and Decimal(row["loss"]) > 0:
                details.append("请核对损耗依据")
            elif "usage" in row and "price" not in row and "loss" not in row:
                details.append("单价与损耗率未变，请核对单件定额")
            elif "price" in row and "usage" not in row and "loss" not in row:
                details.append("用量与损耗率未变，请核对采购单价")
            elif "usage" in row and "price" in row and Decimal(row["usage"]) * Decimal(row["price"]) < 0:
                details.append("用量与单价变化方向相反，请分别核对")
        parts.append(material + " · " + "，".join(details))
    return "预估核价重点核对项\n" + "\n".join(parts)


async def explain(sheet: dict) -> str:
    if sheet.get("data", {}).get("currency") != "CNY":
        raise ValueError("核价仅支持人民币")
    changes = sheet.get("changes")
    if not sheet.get("comparable", bool(changes)):
        return "暂无同工艺的可比核价记录"
    if not changes:
        return "与上次同工艺核价相比无差异"
    if not settings.agent_commentary_enabled or not settings.deepseek_api_key:
        return UNAVAILABLE
    client = None
    try:
        rows = _facts(changes)
        if not rows:
            return "暂无可分析的金额或用量变化"
        from openai import AsyncOpenAI
        timeout = max(1, min(20, settings.agent_commentary_timeout))
        client = AsyncOpenAI(api_key=settings.deepseek_api_key, base_url=settings.deepseek_base_url,
                             timeout=timeout, max_retries=0)
        async with asyncio.timeout(timeout):
            response = await client.chat.completions.create(
                model=settings.deepseek_model, stream=False, temperature=0, max_tokens=100,
                messages=[{"role": "system", "content": PROMPT},
                          {"role": "user", "content": json.dumps(rows)}])
        return _render(response.choices[0].message.content, rows, changes)
    except Exception:
        return UNAVAILABLE
    finally:
        await _close_client(client)
