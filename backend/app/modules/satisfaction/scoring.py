TEMPLATE_VERSION = 1
GROUPS = (
    ("服务响应", (
        ("咨询后首次响应及时，工作时间内 10 分钟内回复", 8),
        ("回复完整清晰，需求一次问清，不需要反复追问", 7),
        ("主动同步备货、生产、发货等进度，不需催问", 10),
    )),
    ("专业能力", (
        ("熟悉产品规格、材质、起订量与阶梯价格，报价准确", 8),
        ("能给出选品、改款、包装等可行建议", 7),
        ("订单处理准确，规格、数量、地址、唛头无差错", 10),
    )),
    ("服务态度", (
        ("沟通礼貌、用语专业，尊重客户意见", 7),
        ("遇到问题耐心解释，愿意协助解决而非推诿", 6),
        ("承诺的事情能兑现，不虚报库存、交期与价格", 7),
    )),
    ("交付与售后", (
        ("按约定交期交货，延期提前告知并给出补救方案", 10),
        ("主动提供物流单号与到货跟踪，异常及时反馈", 8),
        ("质量/数量异常时响应快，退换补发方案合理", 12),
    )),
)
WEIGHTS = tuple(weight for _, questions in GROUPS for _, weight in questions)
RATINGS = {5: "非常满意", 4: "满意", 3: "一般", 2: "不满意", 1: "很不满意"}


def score_tenths(scores: list[int]) -> int:
    # 权重以整数百分比保存。百分制 = Σ(评分×权重) ÷ 5。
    return sum(score * weight for score, weight in zip(scores, WEIGHTS, strict=True)) * 2


def grade(score: int) -> str:
    return RATINGS[5 if score >= 900 else 4 if score >= 800 else 3 if score >= 700 else 2 if score >= 600 else 1]
