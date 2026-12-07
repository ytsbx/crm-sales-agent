"""人民币金额转大写（合同里"计人民币 X 元（大写：Y）"用）。

为什么要自己写：项目里没有现成实现，而合同正文的定金、保证金、预付款、尾款
四处都要大写，**写错一个字的合同不能签**。所以这里按财务口径实现，并用
`tests` 里的用例钉死几个最容易错的边界：整数、末尾带零、中间带零、角为零、分位。

规则（财务惯例，与《正确填写票据和结算凭证的基本规定》一致）：
1. 数字用「零壹贰叁肆伍陆柒捌玖」，单位用「拾佰仟万亿」；
2. **连续零只读一个零**，末尾的零不读；
3. 角、分都为零时，元后面写「整」；
4. 角为零、分不为零时，元后写「零」再接分，例如 1000.05 → 壹仟元零伍分；
5. 只处理到「亿」，超过就抛错——合同金额到这个量级已经该人工复核了。
"""

from decimal import Decimal, ROUND_HALF_UP

_DIGITS = "零壹贰叁肆伍陆柒捌玖"
_UNITS = ["", "拾", "佰", "仟"]
_SECTIONS = ["", "万", "亿"]

MAX_AMOUNT = Decimal("999999999999.99")  # 仟亿级，实际用不到，兜个上限


def _section_to_text(section: int) -> str:
    """把 1~9999 这一节读出来，节内零按规则合并。"""
    text = ""
    zero_pending = False
    for pos in range(3, -1, -1):
        digit = section // (10 ** pos) % 10
        if digit == 0:
            # 只有"前面已经有数"时才需要记一个待补的零，
            # 否则 0012 会读成"零壹拾贰"。
            if text:
                zero_pending = True
            continue
        if zero_pending:
            text += "零"
            zero_pending = False
        text += _DIGITS[digit] + _UNITS[pos]
    return text


def amount_to_chinese(amount: Decimal | int | float | str) -> str:
    """金额 → 大写。返回形如「壹万贰仟叁佰肆拾伍元陆角柒分」。"""
    value = Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if value < 0:
        raise ValueError("金额不能为负")
    if value > MAX_AMOUNT:
        raise ValueError("金额超出支持范围（最大 999999999999.99）")

    integer = int(value)
    cents = int((value - integer) * 100)
    jiao, fen = divmod(cents, 10)

    # ---- 整数部分：按 4 位一节从低到高读 ----
    if integer == 0:
        integer_text = "零"
    else:
        sections: list[int] = []
        rest = integer
        while rest > 0:
            sections.append(rest % 10000)
            rest //= 10000
        if len(sections) > len(_SECTIONS):
            raise ValueError("金额超出支持范围")

        parts: list[str] = []
        need_zero = False  # 上一节末尾缺位时，下一节开头要补"零"
        for idx in range(len(sections) - 1, -1, -1):
            section = sections[idx]
            if section == 0:
                # 整节为零：只可能出现在中间，标记待补零，不单独读。
                if parts:
                    need_zero = True
                continue
            text = _section_to_text(section)
            # 本节不足 4 位（如 12 万），且前面已有数 → 读作"零壹拾贰万"。
            if parts and (section < 1000 or need_zero):
                text = "零" + text
            parts.append(text + _SECTIONS[idx])
            need_zero = False
        integer_text = "".join(parts)

    # ---- 小数部分 ----
    if jiao == 0 and fen == 0:
        return f"{integer_text}元整"
    if jiao == 0:
        # 角为零、分不为零：元后必须有一个"零"，否则"壹仟元伍分"会被读成五百。
        return f"{integer_text}元零{_DIGITS[fen]}分"
    if fen == 0:
        return f"{integer_text}元{_DIGITS[jiao]}角"
    return f"{integer_text}元{_DIGITS[jiao]}角{_DIGITS[fen]}分"
