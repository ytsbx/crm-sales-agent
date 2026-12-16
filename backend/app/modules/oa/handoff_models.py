"""CRM 对外只读凭证，缺失的签收、结清与计价依据不可推断。"""
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, PlainSerializer, model_validator

from .sales_metric import Ref

def _wire_time(value: datetime) -> str:
    # 规范限制 29 字符。含微秒的时间使用 UTC，保留更正先后顺序。
    if value.microsecond:
        value = value.astimezone(UTC)
    return value.isoformat().replace("+00:00", "Z")


WireTimestamp = Annotated[AwareDatetime, PlainSerializer(_wire_time, when_used="json")]
Version = Annotated[int, Field(ge=0, le=9007199254740991)]
Qty = Annotated[str, Field(pattern=r"^(0|[1-9][0-9]{0,15})(\.[0-9]{1,4})?$")]
Unit = Annotated[str, Field(min_length=1, max_length=200, pattern=r"\S")]
Price = Annotated[str, Field(pattern=r"^(0|[1-9][0-9]{0,13})(\.[0-9]{1,6})?$")]


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Portion(Evidence):
    portion_ref: Ref
    source: Literal["mes", "external"]
    scope_ref: Ref
    allocated: Qty
    shipped: Qty
    signed: Qty
    replacement_signed: Qty
    waived: Qty
    confirmed: bool
    evidence_refs: list[Ref]

    @model_validator(mode="after")
    def check_counts(self):
        resolved = Decimal(self.signed) + Decimal(self.replacement_signed) + Decimal(self.waived)
        if not resolved <= Decimal(self.shipped) <= Decimal(self.allocated):
            raise ValueError("签收或发运量超出分配数量")
        if (self.confirmed or Decimal(self.shipped)) and not self.evidence_refs:
            raise ValueError("缺少履约凭证")
        return self


class CommercialLine(Evidence):
    crm_line_id: int = Field(ge=1, le=9007199254740991)
    unit: Unit
    effective_qty: Qty
    unassigned: Qty
    portions: list[Portion]
    shipped: Qty
    signed: Qty
    outstanding: Qty

    @model_validator(mode="after")
    def check_totals(self):
        if len({p.portion_ref for p in self.portions}) != len(self.portions):
            raise ValueError("履约份额重复")
        qty = Decimal(self.effective_qty)
        if sum(Decimal(p.allocated) for p in self.portions) + Decimal(self.unassigned) != qty:
            raise ValueError("分配数量不一致")
        if sum(Decimal(p.shipped) for p in self.portions) != Decimal(self.shipped):
            raise ValueError("发运数量不一致")
        if sum(Decimal(p.signed) for p in self.portions) != Decimal(self.signed):
            raise ValueError("原签收数量不一致")
        if qty - Decimal(self.shipped) != Decimal(self.outstanding):
            raise ValueError("未发数量不一致")
        return self


class Fulfillment(Evidence):
    order_no: Ref
    revision: Version
    as_of: WireTimestamp
    complete: bool
    lines: list[CommercialLine]
    finance_cleared: bool
    commercial_status: Ref

    @model_validator(mode="after")
    def unique_lines(self):
        if len({line.crm_line_id for line in self.lines}) != len(self.lines):
            raise ValueError("原单行重复")
        return self


class Cost(Evidence):
    item_ref: Ref
    version: Version
    lot_ref: Ref | None
    basis: Literal["actual", "estimate", "reference"]
    unit: Unit
    material_per_unit: Qty | None
    unit_cost: Price | None
    currency: Literal["CNY"]
    tax_mode: Literal["TAX_INCLUSIVE", "TAX_EXCLUSIVE"]
    evidence_refs: list[Ref] = Field(min_length=1)


class Comparison(Evidence):
    quote_ref: Ref
    base_version: Version
    current_version: Version
    revision: Version
    comparable: bool
    reason: Unit | None
    base: Cost
    current: Cost
    as_of: WireTimestamp

    @model_validator(mode="after")
    def check_versions(self):
        if (self.base.version, self.current.version) != (self.base_version, self.current_version):
            raise ValueError("核价版本不一致")
        if self.base_version >= self.current_version:
            raise ValueError("历史版本须早于当前版本")
        if self.comparable:
            for field in ("unit", "tax_mode", "item_ref"):
                if getattr(self.base, field) != getattr(self.current, field):
                    raise ValueError("核价口径不一致")
        elif self.reason is None:
            raise ValueError("缺少不可比原因")
        return self
