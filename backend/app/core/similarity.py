"""客户查重的相似度打分。

设计取舍：不用机器学习，也不用模糊字符串库，而是**可解释的加权规则**——
每一分都能说清是从哪来的（名称完全一致？手机号一致？），
这样业务才敢用，也才能在界面上看到"疑似 91%"时知道为什么是 91%。

权重与阈值都从系统配置读（key: dedup_scoring），可调。
"""

from typing import Any

import re
import unicodedata
from urllib.parse import urlsplit

from app.core.tax_no import normalize_tax_no, validate_tax_no

CUSTOMER_SCORE_FALLBACKS = {
    "threshold": 50,
    "weight_name_exact": 60,
    "weight_name_contains": 45,
    "weight_mobile": 0,
    "weight_tax_no": 0,
    "weight_domain": 0,
    "weight_address": 0,
}
CUSTOMER_NAME_SIMILARITY_MIN = 0.6
#: 名称模糊匹配的最小有效长度。1~3 个字的短名（"11"、"邵"、"超哥"）只做
#: **完全相等**：否则 "11" 会命中所有手机号/门牌号里带 11 的客户，满屏误报。
CUSTOMER_NAME_FUZZY_MIN_LENGTH = 4
CUSTOMER_SCORE_MAX = 100
PERSONAL_NAME_MAX_POINTS = 30
MOBILE_SEPARATORS = " -‐‑–—\t\n\r"

# 公司名里不影响主体的后缀，比较前先去掉
NAME_SUFFIXES = (
    "股份有限公司",
    "有限责任公司",
    "有限公司",
    "集团有限公司",
    "集团",
    "公司",
    "工厂",
    "厂",
)


def normalize_name_text(name: str | None) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", name or "")).lower()


_REGION_PREFIX = re.compile(
    r"^(?:中国)?(?:[\u4e00-\u9fa5]{2,4}(?:省|市|自治区|自治州|地区|县|区))+"
)


# 同地区同行业的企业容易共享这些字样，模糊匹配时应有商号佐证。
_INDUSTRY_SUFFIX = re.compile(
    r"(?:网络科技|信息科技|电子科技|包装制品|包装材料|供应链管理|商贸|贸易|科技|物流)$"
)


def _company_name_core(name: str) -> str:
    return _INDUSTRY_SUFFIX.sub("", _REGION_PREFIX.sub("", name))


def brand_prefix(name: str | None, size: int = 3) -> str:
    """取"商号"前几个字，用于粗筛。

    为什么需要：公司名往往是"地域 + 商号 + 行业 + 后缀"，
    「深圳市佰森乐网络科技有限公司」和「臣烨泰科技有限公司」这类，
    光按全名做子串匹配会因为地域、行业词不同而互相错过；而只按前 4 个字
    匹配，又会因为"深圳市"这种地域前缀，把所有同城公司都捞进来。
    去掉开头的地域词之后取商号前缀，才有区分度。
    """
    text = normalize_name_text(name)
    matched = _REGION_PREFIX.match(text)
    if matched and len(text) - matched.end() >= size:
        text = text[matched.end():]
    return text[:size] if len(text) >= size else ""


def name_prefilter_hit(key: str, candidate_text: str) -> bool:
    """名字粗筛：与 `find_duplicate_customers` 的 SQL 条件**同一口径**。

    右侧候选是先粗筛再打分：客户名里有这个全名（子串），或者前 4 个字命中。
    企微导入预览原来少了这一道，直接对全库做模糊相似，于是出现过
    "左边说疑似重复、右边说没有候选"的同屏矛盾（2026-12-03 主人确认要改）。
    入参都是 `normalize_name_text` 的结果，调用方可以预先算好复用。
    """
    if not key or not candidate_text:
        return False
    return key in candidate_text or key[:4] in candidate_text


def customer_name_prefilter_hit(name: str | None, candidate: str | None) -> bool:
    """`name_prefilter_hit` 的便捷版：自己归一化，适合少量比较。"""
    return name_prefilter_hit(normalize_name_text(name), normalize_name_text(candidate))


def normalize_mobile(value: str | None) -> str:
    text = unicodedata.normalize("NFKC", value or "").translate(str.maketrans("", "", MOBILE_SEPARATORS))
    return text[3:] if re.fullmatch(r"\+861[0-9]{10}", text) else text


def normalize_domain(value: str | None) -> str:
    text = (value or "").strip().lower()
    if not text:
        return ""
    try:
        url = urlsplit(text if "://" in text else f"//{text}")
        if url.username is not None or url.scheme not in ("", "http", "https"):
            return ""
        host = (url.hostname or "").rstrip(".")
        return host.removeprefix("www.")
    except ValueError:
        return ""


def _valid_tax_no(value: str) -> bool:
    try:
        return bool(validate_tax_no(value))
    except ValueError:
        return False


def normalize_name(name: str | None) -> str:
    """公司名归一化：去空白 + **只削结尾的企业后缀** + 转小写。

    ⚠️ **必须只削结尾**（2026-10-14 审查修，实测复现）。

    原来写的是 `text.replace(suffix, "")` —— `str.replace` 删的是**字符串里任意位置**
    的该子串，而 `NAME_SUFFIXES` 里有 `厂`、`公司`、`集团` 这类单字/短词。
    于是它们出现在名称**中间**时也被吃掉，两家**完全不同的公司**归一成同一个串，
    拿到 `weight_name_exact`（默认 60 分，阈值 50 → **单独就能触发**）：

        上海厂务贸易有限公司  → 上海务贸易
        上海务贸易有限公司    → 上海务贸易     ← 判成"企业名称一致"，60 分
        三厂劳务 / 三劳务                        ← 同样 60 分

    后果是业务会据此把两家公司当同一家（导入客户时开待撞单裁定、合并时选错档案）。
    而"宁波宏远包装制品厂"与"宁波宏远包装制品有限公司"**本来就该判同义** ——
    区别只在于：后者是真正的后缀，前者是名字里的一个字。

    实现：从**结尾**按"最长优先"反复削（`NAME_SUFFIXES` 已是长→短排列），
    且削到只剩 1 个字符就停（避免"厂"这类名字被削成空串）。
    """
    text = normalize_name_text(name)
    changed = True
    while changed and len(text) > 1:
        changed = False
        for suffix in NAME_SUFFIXES:
            if len(text) > len(suffix) and text.endswith(suffix):
                text = text[: -len(suffix)]
                changed = True
                break
    return text.lower()


def _has_fuzzy_name_signal(name: str, minimum: int | None = None) -> bool:
    """只有足够长、且含字母/汉字的名字才允许“包含/相似”判定。

    纯数字串（例如客户名只写了 "11" 或 "12345"）很容易出现在别人的手机号、
    门牌号、订单号里；这类名字只保留完全相等，不再做包含匹配。

    企业名门槛可以用 3 个字：企微经常只给简称（「臣烨泰科技」），
    全称是「臣烨泰有限公司」，商号本身就只有 3 个字；卡 4 个字会让
    这类简称对全称永远判不出来，反而建出重复客户。个人姓名仍按 4 个字。
    """
    limit = minimum if minimum is not None else CUSTOMER_NAME_FUZZY_MIN_LENGTH
    return len(name) >= limit and any(ch.isalpha() for ch in name)


def longest_common_substring_ratio(a: str, b: str) -> float:
    """最长公共子串占较短串的比例，用来判断"像不像同一个名字"。

    比"编辑距离"更符合直觉：'宁波宏远包装制品' 与 '宁波宏远包装制品有限公司'
    去掉后缀后完全一致；而 '宁波宏远' 与 '苏州恒达' 的公共子串很短，得分自然低。
    """
    if not a or not b:
        return 0.0
    if a in b or b in a:
        return 1.0
    best = 0
    prev = [0] * (len(b) + 1)
    for i in range(1, len(a) + 1):
        cur = [0] * (len(b) + 1)
        for j in range(1, len(b) + 1):
            if a[i - 1] == b[j - 1]:
                cur[j] = prev[j - 1] + 1
                best = max(best, cur[j])
        prev = cur
    return best / min(len(a), len(b))


def similarity_score(
    *,
    left: dict[str, Any],
    right: dict[str, Any],
    weights: dict[str, Any] | None = None,
) -> tuple[int, list[str]]:
    """给两个客户实体打分，返回 (0~100 的分数, 命中原因)。"""
    w = weights or {}
    score = 0
    reasons: list[str] = []

    personal = "个人" in (left.get("customer_type"), right.get("customer_type"))
    normalize = normalize_name_text if personal else normalize_name
    left_name = normalize(left.get("name"))
    right_name = normalize(right.get("name"))
    name_label = "客户姓名" if personal else "企业名称"
    if left_name and right_name:
        if left_name == right_name:
            score += int(w.get("weight_name_exact", CUSTOMER_SCORE_FALLBACKS["weight_name_exact"]))
            reasons.append(f"{name_label}一致")
        elif left_name in right_name or right_name in left_name:
            # 短名/纯数字名不做包含匹配；例如 "11" 不能算 "AAA19891181602" 的重复。
            fuzzy_min = None if personal else 3
            if _has_fuzzy_name_signal(left_name, fuzzy_min) and _has_fuzzy_name_signal(right_name, fuzzy_min):
                score += int(w.get("weight_name_contains", CUSTOMER_SCORE_FALLBACKS["weight_name_contains"]))
                reasons.append(f"{name_label}互相包含")
        else:
            ratio = longest_common_substring_ratio(left_name, right_name)
            fuzzy_min = None if personal else 3
            if (
                _has_fuzzy_name_signal(left_name, fuzzy_min)
                and _has_fuzzy_name_signal(right_name, fuzzy_min)
                and ratio >= CUSTOMER_NAME_SIMILARITY_MIN
                and (personal or longest_common_substring_ratio(
                    _company_name_core(left_name), _company_name_core(right_name)
                ) >= CUSTOMER_NAME_SIMILARITY_MIN)
            ):
                contains_points = int(
                    w.get("weight_name_contains", CUSTOMER_SCORE_FALLBACKS["weight_name_contains"])
                )
                score += int(contains_points * ratio)
                reasons.append(f"{name_label}相似度 {int(ratio * 100)}%")

    if personal:
        score = min(score, PERSONAL_NAME_MAX_POINTS)
    name_score = score
    left_tax_no = normalize_tax_no(left.get("tax_no")) or ""
    right_tax_no = normalize_tax_no(right.get("tax_no")) or ""
    for field, weight_key, label in (
        ("mobile", "weight_mobile", "手机号一致"),
        ("tax_no", "weight_tax_no", "统一社会信用代码一致"),
        ("domain", "weight_domain", "官网域名一致"),
        ("address", "weight_address", "地址一致"),
    ):
        if field == "tax_no":
            # 税号先按国标规范化（去空格/全角、统一大写）再比，脏格式不该骗过查重。
            lv, rv = left_tax_no, right_tax_no
        elif field == "mobile":
            lv, rv = normalize_mobile(left.get(field)), normalize_mobile(right.get(field))
        elif field == "domain":
            lv, rv = normalize_domain(left.get(field)), normalize_domain(right.get(field))
        else:
            lv = (left.get(field) or "").strip().lower()
            rv = (right.get(field) or "").strip().lower()
        if lv and rv and lv == rv:
            score += int(w.get(weight_key, CUSTOMER_SCORE_FALLBACKS[weight_key]))
            reasons.append(label)

    # 姓名只是线索。个人同名、有效税号冲突时，要有额外得分才能提示。
    if score == name_score and (
        personal
        or (left_tax_no != right_tax_no and _valid_tax_no(left_tax_no) and _valid_tax_no(right_tax_no))
    ):
        return 0, []
    return min(score, CUSTOMER_SCORE_MAX), reasons
