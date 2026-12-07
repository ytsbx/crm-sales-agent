"""逐行字段错误收集器。

原来住在 CSV 导入的公共骨架里；CSV 批量导入下线后，普通维护接口仍共用同一套
"一次把一行里的字段问题全说清楚"的校验，所以独立成文件保留。
"""

from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation

from app.core.timebase import today_business


class RowErrors:
    """一行内的字段问题收集器。

    为什么不是"解析函数直接抛异常"：一行里往往同时错好几处（数量下限大于上限 +
    生效期倒置 + 币种不支持），逐条抛只能看到第一条，用户改一次传一次。
    收集起来一次性告诉他，才是"逐行错误反馈"该有的样子。
    """

    def __init__(self, row: int, name: str = "") -> None:
        self.row = row
        self.name = name
        self.reasons: list[str] = []

    def add(self, reason: str) -> None:
        self.reasons.append(reason)

    def __bool__(self) -> bool:
        return bool(self.reasons)

    def __len__(self) -> int:
        return len(self.reasons)

    # ------------------------------------------------------------ 数值

    def decimal(
        self,
        raw: str | None,
        field: str,
        *,
        required: bool = False,
        non_negative: bool = False,
        positive: bool = False,
        minimum: Decimal | None = None,
        maximum: Decimal | None = None,
        integral: bool = False,
    ) -> Decimal | None:
        """解析十进制字段并做合法性检查；不合法时记原因并返回 None。

        NaN / Infinity 必须挡在这里：`Decimal("NaN")` 是**合法**的 Decimal，
        放进库会变成 NULL 或报错，放进金额比较会一路返回 False ——
        最后表现成"这行算出来的毛利不对"，而不是"这行数据不合法"。
        """
        text = (raw or "").strip()
        if not text:
            if required:
                self.add(f"{field}必填")
            return None
        try:
            value = Decimal(text)
        except (InvalidOperation, ValueError):
            self.add(f"{field}不是有效数字（收到 {text!r}）")
            return None
        if not value.is_finite():
            self.add(f"{field}不是有限数字（收到 {text!r}）")
            return None
        if integral and value != value.to_integral_value():
            self.add(f"{field}必须是整数（收到 {text!r}）")
            return None
        if non_negative and value < 0:
            self.add(f"{field}不能为负数（收到 {text!r}）")
            return None
        if positive and value <= 0:
            self.add(f"{field}必须大于 0（收到 {text!r}）")
            return None
        if minimum is not None and value < minimum:
            self.add(f"{field}不能小于 {minimum}（收到 {text!r}）")
            return None
        if maximum is not None and value > maximum:
            self.add(f"{field}不能大于 {maximum}（收到 {text!r}）")
            return None
        return value

    def integer(
        self,
        raw: str | None,
        field: str,
        *,
        required: bool = False,
        non_negative: bool = False,
    ) -> int | None:
        """整数列。**不做 `int(float(x))` 截断**：MOQ 2.9 截成 2 是静默改数。"""
        value = self.decimal(
            raw, field, required=required, non_negative=non_negative, integral=True
        )
        return None if value is None else int(value)

    # ------------------------------------------------------------ 日期

    def date_value(
        self,
        raw: str | None,
        field: str,
        *,
        required: bool = False,
        allow_future: bool = True,
        not_before: date | None = None,
    ) -> date | None:
        """解析 YYYY-MM-DD（容忍 / 与 . 分隔）。解析不了就报错，**不静默变空**。

        原来这里错了就返回 None，等于把"用户填错"变成"这行没填"——
        价格有效期、历史联系时间这类字段一旦静默丢失，后面所有的
        "按生效期取价"、"多久没联系"判断都会得出一个看似正常的错结论。
        """
        text = (raw or "").strip()
        if not text:
            if required:
                self.add(f"{field}必填")
            return None
        normalized = text.replace("/", "-").replace(".", "-")
        parsed: date | None = None
        for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
            try:
                parsed = datetime.strptime(normalized, fmt).replace(tzinfo=UTC).date()
                break
            except ValueError:
                continue
        if parsed is None:
            self.add(f"{field}格式应为 YYYY-MM-DD（收到 {text!r}）")
            return None
        if not allow_future and parsed > today_business():
            self.add(f"{field}不能是未来日期（收到 {text}）")
            return None
        if not_before is not None and parsed < not_before:
            self.add(f"{field}不能早于 {not_before.isoformat()}（收到 {text}）")
            return None
        return parsed

    def text_value(
        self, raw: str | None, field: str, *, max_length: int
    ) -> str | None:
        """文本列。超长必须报错：数据库会直接抛 `value too long for type`，
        那行错误就变成一句数据库方言的错误码，用户看不懂也不知道该改哪里。
        空白一律归一成 None（"没填"和"填了空字符串"在业务上没有区别）。"""
        text = (raw or "").strip()
        if not text:
            return None
        if len(text) > max_length:
            self.add(f"{field}长度不能超过 {max_length}（当前 {len(text)}）")
            return None
        return text
