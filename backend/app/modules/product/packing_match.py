"""内箱人工复核候选的商品特征。仅比对商品描述，不判断箱规能否复制。"""
import re
import unicodedata


_DIMENSIONS = re.compile(r"([0-9.]+(?:\s*[*×x]\s*[0-9.]+)+)\s*(毫米|厘米|公分|米(?!色)|mm|cm|m)?")
_UNITS = {"厘米": "cm", "公分": "cm", "毫米": "mm", "米": "m"}
_UNSAFE = re.compile(r"定制|订制|diy|桶身|桶体|池体|数显|内胆|配件|单卖|套装|组合|内箱|外箱")
# 不把括号后或尺寸旁的所有文字都当花色。未识别的文字（包括独立颜色栏）原样参与比较。
_COLOR = re.compile(
    r"(?:黄色巴鲁狮|摩羯绿|粉色菱形|咖啡菱形|藏青mdl|简约灰|小黄鸭|蓝色波纹|暮云灰"
    r"|黑色星空|蓝粉渐变|粉色海豚|蓝鲸鱼|暗夜绿|星空蓝|[红橙黄绿青蓝紫黑白灰粉棕米]色)$"
)


def _text(value):
    return unicodedata.normalize("NFKC", value or "").lower().strip()


def _parse(row):
    """只接受唯一一组正数尺寸。名称和规格重复标注时，数值、顺序与单位都须一致。"""
    sizes = set()
    fields = []
    explicit_unit = ""
    for raw in (row.name, row.specification):
        # NFKC 会把上标、圈号也转成普通数字，例如 55² 变成 552。
        if any(c.isdigit() and not c.isdecimal() for c in raw or ""):
            return None
        text = _text(raw)
        for found in _DIMENSIONS.finditer(text):
            before = text[:found.start()].rstrip()
            after = text[found.end():].lstrip()
            # 拒绝截取混合单位、范围或残缺的尺寸串中的一部分。
            if (re.search(r"(?:[*×x]|\d\s*[-+~/至])$", before)
                    or re.match(r"[*×a-z0-9.英寸尺克斤]|平方|公斤|[-+~/至]\s*\d", after)):
                return None
            parts = re.split(r"\s*[*×x]\s*", found[1])
            if len(parts) not in (2, 3) or not all(
                re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", p) and p.strip("0.") for p in parts
            ):
                return None
            numbers = tuple(p.rstrip("0").rstrip(".") if "." in p else p for p in parts)
            unit = _UNITS.get(found[2], found[2])
            explicit_unit = unit or explicit_unit
            # 商品标题常省略 cm。仅比对时兼容同数值的厘米标注，不换算其他单位。
            sizes.add((numbers, unit or "cm"))
        fields.append(_DIMENSIONS.sub("", text))
    if len(sizes) != 1:
        return None
    return sizes.pop(), explicit_unit, fields


def size_label(row) -> str:
    """用于人工核对，原文没有单位时不补写。"""
    parsed = _parse(row)
    if parsed is None:
        return ""
    (numbers, _), unit, _ = parsed
    return " × ".join(numbers) + (f" {unit}" if unit else "")


def match_key(row) -> tuple | None:
    parsed = _parse(row)
    if parsed is None:
        return None
    (numbers, unit), _, fields = parsed
    color, material, count_unit = map(_text, (row.color, row.material, row.unit))
    if any(_UNSAFE.search(re.sub(r"\s+", "", text)) for text in (*fields, color, material, count_unit)):
        return None
    name, spec = (
        _COLOR.sub("", re.sub(r"\s+", "", text).strip(";")).strip(";")
        for text in fields
    )
    if not re.search(r"[a-z\u4e00-\u9fff]{2}", re.sub(r"规格|尺寸|长宽高", "", name)):
        return None
    color = "" if _COLOR.fullmatch(color) else color
    return name, spec, numbers, unit, color, material, count_unit
