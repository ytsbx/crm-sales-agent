from datetime import date, datetime
from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, model_validator
from app.core.patch_schema import PatchModel



# 库列仍为 numeric(16,3)，历史小数只读保留。新录入按件，最多 13 位整数。
InquiryQuantity = Annotated[Decimal, Field(gt=0, lt=10**13, decimal_places=0)]


class InquiryOaDraft(BaseModel):
    """只保存发起表单草稿，不授权发送、不接受发起人/部门冒用。提交时重新校验。"""
    model_config = ConfigDict(extra="forbid")
    fields: dict[str, str] = Field(default_factory=dict, max_length=50)
    quote_owner_user_id: str | None = Field(default=None, max_length=64)
    attachment_file_ids: list[PositiveInt] = Field(default_factory=list, max_length=10)


class CustomInquiryCreate(BaseModel):
    request_key: str | None = Field(default=None, max_length=128)
    oa_draft: InquiryOaDraft | None = None
    title: str = Field(min_length=1, max_length=200)
    description: str | None = None
    requested_delivery_date: date | None = None
    customer_id: int | None = None
    contact_id: int | None = None
    opportunity_id: None = None
    quantity: InquiryQuantity | None = None
    target_price: Decimal | None = Field(default=None, ge=0, max_digits=16, decimal_places=2)
    remark: str | None = None


class FactoryPrice(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    spec: str = Field(default="", max_length=200)
    price: Decimal = Field(gt=0, max_digits=16, decimal_places=4)
    note: str = Field(default="", max_length=500)


class CustomInquiryUpdate(PatchModel):
    factory_prices: list[FactoryPrice] | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def validate_prices(self):
        if "factory_prices" in self.model_fields_set:
            if not self.factory_prices or "factory_price" in self.model_fields_set:
                raise ValueError("请仅提交工厂报价明细")
            specs = {p.spec.casefold() for p in self.factory_prices}
            if len(self.factory_prices) > 1 and ("" in specs or len(specs) != len(self.factory_prices)):
                raise ValueError("多档报价请填写不同的规格名称")
        return self


    oa_draft: InquiryOaDraft | None = None
    model_config = ConfigDict(extra="ignore")

    factory_price: Decimal | None = Field(default=None, gt=0, max_digits=16, decimal_places=4)
    expected_updated_at: datetime | None = None
    title: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = None
    requested_delivery_date: date | None = None
    customer_id: int | None = None
    contact_id: int | None = None
    quantity: InquiryQuantity | None = None
    target_price: Decimal | None = Field(default=None, ge=0, max_digits=16, decimal_places=2)
    status: str | None = None
    remark: str | None = None
    opportunity_id: None = None


class CustomInquiryStatusUpdate(BaseModel):
    status: str


class CustomInquiryQuoteRequest(BaseModel):
    """从定制需求直接发起报价（场景09）。

    只让填两个数：核价成本与报价。数量不填就取需求上的数量；其余（客户、
    商机、明细来源、快照）都由系统接。
    """

    model_config = ConfigDict(extra="ignore")

    #: 核价成本（元/件，不含运费）——必填，理由见 quote.service 的定制项分支
    # 与普通报价明细保持同一套库列精度与边界：成本非负、报价必须为正，
    # 数量必须为正且最多三位小数。此前这个旁路没有约束，负成本会抬高
    # 虚假的利润率，非正报价会把报价版本总额做成零/负数。
    spec_snapshot: str | None = Field(default=None, max_length=200)
    unit_cost: Decimal = Field(gt=0, max_digits=16, decimal_places=4)
    quoted_price: Decimal = Field(gt=0, max_digits=16, decimal_places=4)
    quantity: Decimal | None = Field(
        default=None, gt=0, max_digits=16, decimal_places=3
    )
    item_name: str | None = None
    valid_until: date | None = None


class CustomInquiryRevise(BaseModel):
    """修订：新增一版并留修订说明，历史版本不覆盖（§3.3）。"""

    model_config = ConfigDict(extra="ignore")

    expected_updated_at: datetime | None = None
    oa_draft: InquiryOaDraft | None = None
    retained_image_ids: list[PositiveInt] | None = None
    revision_note: str | None = Field(default=None, max_length=255)
    title: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = None
    quantity: InquiryQuantity | None = None
    target_price: Decimal | None = Field(default=None, ge=0, max_digits=16, decimal_places=2)
    remark: str | None = None
