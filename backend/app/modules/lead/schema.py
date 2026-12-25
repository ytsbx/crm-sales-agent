from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from app.core.patch_schema import CreateModel, PatchModel



class LeadCreate(CreateModel):
    name: str = Field(min_length=1, max_length=200)
    company_name: str | None = None
    contact_name: str | None = None
    mobile: str | None = None
    email: str | None = None
    source: str | None = None
    source_detail: str | None = None
    region: str | None = None
    remark: str | None = None
    owner_id: int | None = None


class LeadExportFilter(BaseModel):
    """线索导出筛选条件，与列表页参数保持一致。"""

    keyword: str | None = None
    status: str | None = None
    source: str | None = None
    region: str | None = None
    owner_id: int | None = None
    include_deleted: bool = False


class LeadUpdate(PatchModel):
    model_config = ConfigDict(extra="ignore")

    name: str | None = None
    company_name: str | None = None
    contact_name: str | None = None
    mobile: str | None = None
    email: str | None = None
    source: str | None = None
    source_detail: str | None = None
    region: str | None = None
    remark: str | None = None

    @field_validator("name")
    @classmethod
    def _name_not_null(cls, value):
        # B19-07：显式传 name:null/空白 会写非空列 500，提前拒（不传=不改，跳过）
        if value is None or not value.strip():
            raise ValueError("线索名称不能为空")
        return value.strip()


class LeadAssign(BaseModel):
    owner_id: int | None = None
    #: 直接写进 `lead_assignments.reason`（`String(255)`）——原来**没有任何上限**，
    #: 超长会撞列宽报 500（2026-10-14 审查修）。
    reason: str | None = Field(default=None, max_length=255)


class LeadDiscard(BaseModel):
    reason: str = Field(min_length=1, max_length=252)


class LeadConvert(BaseModel):
    """线索转化：支持关联已有客户或新建客户，可选创建联系人与商机。"""

    customer_mode: str = Field(default="new", pattern="^(new|existing)$")
    customer_id: int | None = None
    customer_name: str | None = Field(default=None, max_length=200)
    customer_type: Literal["企业", "个人"] | None = None
    #: 新客户直接分级（2026-12-08 主人口径：转客户时就把等级带上，省得建完再回客户中心改）。
    level: str | None = Field(default=None, max_length=16)
    create_contact: bool = True
    contact_preview: str | None = Field(default=None, max_length=64)
    reuse_contact_id: int | None = None
    """**复用**这个已经挂在目标客户下的联系人，不再新建一条。

    预览那一步会把"这个客户下已有同号的人"查出来给用户选，选完带这个字段回来。
    不传也行 —— 后端在新建前会自己再查一遍，同一个客户下手机号/邮箱一致的直接复用。
    """
    #: 撞到同名/相似公司时前端必须显式勾选「确认新建」，否则 409 拦下。
    #: 2026-12-05 主人口径：公司是客户主体，同名一律人工确认，不自动并入。
    duplicate_confirmed: bool = False
    create_opportunity: Literal[False] = False
    opportunity_title: str | None = None
    # 金额字段必须拒绝 NaN/Infinity，并与 opportunities.expected_amount
    # 的 Numeric(16,2) 列保持同一精度；float 会把非有限值放进请求模型。
    expected_amount: Decimal | None = Field(
        default=None, ge=0, max_digits=16, decimal_places=2
    )
    expected_close_date: date | None = None


class LeadBatchAssign(BaseModel):
    """批量分配线索（03-API §6）。

    公海里的线索经常一次来几十条，逐条点分配不现实。
    """

    lead_ids: list[int] = Field(min_length=1, max_length=500)
    owner_id: int
    reason: str | None = Field(default=None, max_length=255)


class LeadBatchIds(BaseModel):
    """按 id 批量操作（导出 / 批量归档等复用）。"""

    lead_ids: list[int] = Field(min_length=1, max_length=500)
