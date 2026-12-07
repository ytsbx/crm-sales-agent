"""我方签约主体的入参与出参。"""

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class CompanySubjectCreate(BaseModel):
    """新建一个签约主体。

    坐标：档案里能填的都填上，填不全不拦——现实里很多主体只先补了名称、税号、
    开户行账号这三样（用户提供的《公司主体信息》就只给了这四列）。
    必填只有"公司全称"：没有全称的档案在合同上没法用。
    """

    model_config = ConfigDict(extra="ignore")

    name: str = Field(min_length=1, max_length=200, description="公司全称，与营业执照一致")
    short_name: str | None = Field(default=None, max_length=64, description="内部简称，下拉里显示")
    credit_code: str | None = Field(default=None, max_length=32, description="统一社会信用代码")
    address: str | None = Field(default=None, max_length=255, description="注册/通讯地址")
    phone: str | None = Field(default=None, max_length=64, description="联系电话")
    legal_person: str | None = Field(default=None, max_length=64, description="法定代表人")
    bank_name: str | None = Field(default=None, max_length=128, description="开户行")
    bank_account: str | None = Field(default=None, max_length=64, description="基本户账号")
    is_default: bool = Field(default=False, description="设为默认主体（全局至多一条）")
    remark: str | None = Field(default=None, max_length=255)


class CompanySubjectUpdate(BaseModel):
    """改一个主体。

    **只有传了的字段才动**（`exclude_unset`）：合同页只想改开户行时不该把地址一起清空。
    `name` 允许传，但不允许传空串——空全称等于把这条档案废掉，要废就停用。
    """

    model_config = ConfigDict(extra="ignore")

    name: str | None = Field(default=None, min_length=1, max_length=200)
    short_name: str | None = Field(default=None, max_length=64)
    credit_code: str | None = Field(default=None, max_length=32)
    address: str | None = Field(default=None, max_length=255)
    phone: str | None = Field(default=None, max_length=64)
    legal_person: str | None = Field(default=None, max_length=64)
    bank_name: str | None = Field(default=None, max_length=128)
    bank_account: str | None = Field(default=None, max_length=64)
    is_default: bool | None = Field(default=None)
    status: str | None = Field(default=None, description="active / disabled")
    remark: str | None = Field(default=None, max_length=255)


class CompanySubjectOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    short_name: str | None
    credit_code: str | None
    address: str | None
    phone: str | None
    legal_person: str | None
    bank_name: str | None
    bank_account: str | None
    is_default: bool
    status: str
    status_label: str | None = None
    remark: str | None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class CompanySubjectBrief(BaseModel):
    """下拉用的小对象：只给"选哪一条"需要的信息。"""

    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    short_name: str | None
    credit_code: str | None
    is_default: bool
