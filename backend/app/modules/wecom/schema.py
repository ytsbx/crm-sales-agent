from pydantic import BaseModel, ConfigDict, Field

from app.core.patch_schema import CreateModel


class BindCustomerRequest(BaseModel):
    """把待归一联系人关联到已有客户。"""

    customer_id: int
    is_primary: bool | None = None


class CreateCustomerRequest(CreateModel):
    """给待归一联系人建新客户。名称必填，其余走客户模块同一套字段。"""

    name: str
    short_name: str | None = None
    region: str | None = None
    address: str | None = None
    level: str | None = None
    source: str | None = None
    remark: str | None = None
    #: 指定负责人属于分配动作：不传/为空 = 归创建人自己（与客户中心同一口径）。
    owner_id: int | None = None


class BatchBindCustomerRequest(BaseModel):
    """按公司整组关联到同一个已有客户。"""

    contact_ids: list[int] = Field(min_length=1, max_length=100)
    company_key: str = Field(min_length=1, max_length=200)
    customer_id: int


class BatchCreateCustomerRequest(CreateCustomerRequest):
    """按公司整组新建一个客户。"""

    contact_ids: list[int] = Field(min_length=1, max_length=100)
    company_key: str = Field(min_length=1, max_length=200)


class IgnoreContactRequest(BaseModel):
    reason: str | None = None


class TransferRequest(BaseModel):
    """离职继承。"""

    handover_user_id: int
    takeover_user_id: int
    # 企微侧客户关系是否一并交接；没配外部联系人 secret 时置 false 只转 CRM 侧
    transfer_wecom: bool = True
    item_assignees: dict[str, int] | None = None
    """**逐项接手人**（业务方 2026-10-06 定："交接清单可以逐项调整"）。

    键 = `"{kind}:{business_id}"`（与交接清单里那一项一一对应，
    例如 `"customer:12"`、`"sample:5"`），值 = 该项实际交给谁。
    没列到的项全部交给 `takeover_user_id`。
    这样"某个客户本来就该归另一位同事"不用再单独操作一次。
    """


class ImportCustomersRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    digest: str = Field(min_length=64, max_length=64, pattern=r"^[a-f0-9]{64}$")
