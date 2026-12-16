"""V1.2.1 销售净额输出模型，仅接收服务端已授权、已归档的核对结果。"""
from datetime import date, datetime, timezone
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator, model_validator

Ref = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$", max_length=140)]
Amount = Annotated[str, Field(pattern=r"^-?(?:0|[1-9][0-9]{0,13})(?:\.[0-9]{1,6})?$")]


class SalesMetric(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    tenant_id: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]*$", max_length=100)
    metric_code: Literal["sales_net"] = "sales_net"
    rule_version: int = Field(ge=1, le=9007199254740991)
    entity_ref: Ref
    period_start: date
    period_end: date
    value: Amount | None
    unit: Literal["CNY"]
    status: Literal["complete", "partial", "missing", "pending_review"]
    reason: str | None = Field(max_length=240)
    as_of: datetime
    evidence_refs: tuple[Ref, ...] = Field(max_length=100)
    correction_of: Ref | None
    result_id: Ref

    @field_validator("as_of")
    @classmethod
    def normalize_time(cls, value: datetime) -> datetime:
        if value.utcoffset() is None:
            raise ValueError("数据截至时间须包含时区")
        return value.astimezone(timezone.utc).replace(microsecond=value.microsecond // 1000 * 1000)

    @field_serializer("as_of")
    def timestamp(self, value: datetime) -> str:
        return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")

    @model_validator(mode="after")
    def validate_result(self):
        if self.period_start >= self.period_end:
            raise ValueError("期间或数据截至时间无效")
        if self.correction_of == self.result_id or len(set(self.evidence_refs)) != len(self.evidence_refs):
            raise ValueError("更正编号或证据引用无效")
        if self.status == "complete":
            if self.value is None or self.reason is not None or not self.evidence_refs:
                raise ValueError("完整结果须有金额和证据")
        elif self.value is not None or not (self.reason or "").strip():
            raise ValueError("非完整结果仅说明原因，不返回金额")
        return self


async def read_sales_metric(session, *, user, tenant_id: str, entity_ref: str,
                            period_start: date, period_end: date, rule_version: int,
                            as_of: datetime, result_id: str, evidence_refs: tuple[str, ...],
                            correction_of: str | None = None) -> SalesMetric:
    """仅供已核定对象和期间的内部调用，证据和版本由调用方提供。"""
    from app.modules.oa.sales_facts import sales_facts

    facts = await sales_facts(session, user=user, period_start=period_start, period_end=period_end)
    reason = None
    if facts["status"] != "complete":
        missing = []
        if facts["missing_dates"]:
            missing.append("存在缺少建单日期的出库单")
        if facts["missing_amounts"]:
            missing.append("部分订单金额尚未核实")
        reason = "，".join(missing) or "期间内暂无可核实的销售记录"
    return SalesMetric(
        tenant_id=tenant_id, entity_ref=entity_ref, period_start=period_start, period_end=period_end,
        rule_version=rule_version, as_of=as_of, result_id=result_id, evidence_refs=evidence_refs,
        correction_of=correction_of, value=facts["value"], status=facts["status"],
        unit=facts["unit"], reason=reason,
    )
