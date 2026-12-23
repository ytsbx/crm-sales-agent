from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class GoalSave(BaseModel):
    model_config = ConfigDict(extra="forbid")
    period: str = Field(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$")
    user_id: int | None = Field(default=None, gt=0, le=9223372036854775807)
    department_id: int | None = Field(default=None, gt=0, le=9223372036854775807)
    amount: Decimal = Field(ge=0, max_digits=16, decimal_places=2)
    currency: Literal["CNY"] = "CNY"
    expected_updated_at: datetime | None = None

    @model_validator(mode="after")
    def one_scope(self):
        if self.user_id is not None and self.department_id is not None:
            raise ValueError("个人和部门目标不能同时指定")
        return self


class PlanGenerate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    owner_id: int = Field(gt=0, le=9223372036854775807)
    week_start: date
    expected_version: int | None = Field(default=None, ge=1)


class PlanItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=200)
    customer_id: int | None = Field(default=None, gt=0, le=9223372036854775807)
    quote_id: int | None = Field(default=None, gt=0, le=9223372036854775807)
    due_date: date
    priority: Literal["high", "normal", "low"] = "normal"
    action: Literal["followup", "quote_followup", "manual"] = "manual"
    reason: str = Field(default="", max_length=500)

    @field_validator("title")
    @classmethod
    def non_blank(cls, value):
        if not value.strip():
            raise ValueError("任务标题不能为空")
        return value.strip()


class PlanSave(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=1)
    weekly_amount: Decimal | None = Field(default=None, ge=0, max_digits=16, decimal_places=2)
    items: list[PlanItem] = Field(max_length=50)


class PlanAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=1)
    note: str = Field(default="", max_length=500)
