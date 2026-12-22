"""客户与联系人的入参结构。"""

from datetime import UTC, datetime
from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator, field_validator
from app.core.idempotency import MAX_KEY_LENGTH
from app.core.patch_schema import CreateModel, PatchModel
from app.core.tax_no import validate_tax_no


class ContactChannels(BaseModel):
    """联系人的可联系渠道。

    2026-12-08 主人口径：手机号、微信号、阿里巴巴、旺旺名称至少填一项；座机不算；
    邮箱保留可填，但不参与。联系方式在联系人上是手机/座机，
    阿里巴巴是客户档案上的店铺名称，所以联系人自身不在这里强制。
    """

    mobile: str | None = Field(default=None, max_length=32)
    email: str | None = Field(default=None, max_length=128)
    wechat: str | None = Field(default=None, max_length=64)
    wangwang: str | None = Field(default=None, max_length=64)
    #: 阿里巴巴店铺账号（2026-12-08）：阿里店铺对接人的平台账号。
    alibaba: str | None = Field(default=None, max_length=64)


class ContactInlineCreate(ContactChannels, CreateModel):
    """新建客户时顺带录入的第一位联系人。"""

    name: str = Field(min_length=1, max_length=64)
    title: str | None = Field(default=None, max_length=64)
    department: str | None = Field(default=None, max_length=64)


class CustomerCreate(CreateModel):
    name: str = Field(min_length=1, max_length=200, description="客户名称")
    #: 与 `customers.short_name` 的 `String(100)` 对齐 —— 不写上限会撞库列报 500
    #: （2026-10-14 审查补。同项目 `PatchModel` 是从列定义现读 length 的，Create 类漏了）
    short_name: str | None = Field(default=None, max_length=100)
    customer_type: str | None = "企业"
    country: str | None = "中国"
    region: str | None = None
    address: str | None = None
    domain: str | None = None
    tax_no: str | None = None
    #: 法定代表人：开票资料和合同甲方段都要用（2026-12-07 加列）
    legal_person: str | None = Field(default=None, max_length=64)
    #: 个人客户本人的联系方式；企业客户留空，联系方式在联系人上。
    phone: str | None = Field(default=None, max_length=32)
    wechat: str | None = Field(default=None, max_length=64)
    #: 阿里旺旺名称（2026-12-08）：阿里店铺客户常用的联系入口。
    wangwang: str | None = Field(default=None, max_length=64)
    email: str | None = Field(default=None, max_length=128)
    source: str | None = None
    #: 阿里巴巴店铺名称（2026-12-08）：来源选“阿里巴巴店铺”时记录具体店铺。
    alibaba_shop: str | None = Field(default=None, max_length=200)
    level: str | None = None
    owner_id: int | None = None
    remark: str | None = None
    #: 新建企业客户时顺带录入的第一位联系人（可选；录了就必须能联系上）。
    contact: ContactInlineCreate | None = None
    #: 请求幂等键（第八批 8.15）：弱网/超时后的重试带同一把键，服务端只建一条。
    #: 不给也不报错（老客户端照常工作），但响应里会说明这次没有幂等保护 ——
    #: 不能让人以为"重试一定安全"。
    request_key: str | None = Field(default=None, max_length=128)

    @field_validator("tax_no")
    @classmethod
    def _check_tax_no(cls, value: str | None) -> str | None:
        # 税号是"公司身份证号"：查重、合并、回款认客户都靠它，按国标校验（GB 32100-2015）。
        return validate_tax_no(value)

    @model_validator(mode="after")
    def _at_least_one_reachable_channel(self):
        # 主人口径（2026-12-08）：联系方式（手机）、微信号、旺旺名称至少填一项；座机与邮箱不参与。
        # 个人客户没有联系人，直接看客户档案；企业客户如果这次带了联系人，
        # 联系人的手机/座机/微信号/旺旺也算；企业只建公司、暂不录联系人时仍允许先建档。
        if self.contact is None and (self.customer_type or "企业") == "企业":
            return self
        channels = [self.phone, self.wechat, self.alibaba_shop, self.wangwang]
        if self.contact is not None:
            # 座机不参与（2026-12-08 主人口径）：座机多数时候打不到具体经办人，
            # 只认手机/微信号/旺旺。座机字段仍可填，只是不作为"能联系上"的依据。
            channels.extend([
                self.contact.mobile,
                self.contact.wechat,
                self.contact.wangwang,
                self.contact.alibaba,
            ])
        if not any((value or "").strip() for value in channels):
            raise ValueError("手机号、微信号、阿里巴巴、旺旺名称至少填一项")
        return self


class CustomerUpdate(PatchModel):
    model_config = ConfigDict(extra="ignore")

    name: str | None = None
    short_name: str | None = None
    customer_type: str | None = None
    country: str | None = None
    region: str | None = None
    address: str | None = None
    domain: str | None = None
    tax_no: str | None = None
    legal_person: str | None = Field(default=None, max_length=64)
    phone: str | None = Field(default=None, max_length=32)
    wechat: str | None = Field(default=None, max_length=64)
    wangwang: str | None = Field(default=None, max_length=64)
    email: str | None = Field(default=None, max_length=128)
    source: str | None = None
    alibaba_shop: str | None = Field(default=None, max_length=200)
    level: str | None = None
    status: str | None = None
    freight_terms: str | None = Field(default=None, max_length=100)
    remark: str | None = None
    next_followup_at: datetime | None = None
    #: 最近有效联系时间。给这个字段的用途是**补核历史客户**（第七批 7.5）：
    #: 导入时没提供联系日期的老客户被标成"联系时间未知"，不参与自动回收；
    #: 业务核对出真实时间后填这里，标记随之清掉、重新回到回收视野。
    last_followup_at: datetime | None = None

    @field_validator("last_followup_at")
    @classmethod
    def past_contact(cls, value):
        if value is not None:
            value = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
            if value > datetime.now(UTC):
                raise ValueError("最近联系时间不能在未来；未来联系请登记跟进任务")
        return value

    @field_validator("tax_no")
    @classmethod
    def _check_tax_no(cls, value: str | None) -> str | None:
        return validate_tax_no(value)


class CustomerTransfer(BaseModel):
    """转交客户：`owner_id` 是**接手人**（空 = 放入公海）。

    客户没有默认负责人；转交 = 用接手人替换一位跟进人。
    `from_user_id` 指定被替换的那位跟进人（默认操作人自己，主管分配时为空 = 只加入）。
    """

    owner_id: int | None = None
    #: 被替换的跟进人；不传时 /transfer 默认操作人自己，/assign 默认只加入不替换
    from_user_id: int | None = None
    #: 直接写进 `customer_owner_history.reason`（`String(255)`）—— 超长撞列宽 500
    reason: str | None = Field(default=None, max_length=255)


class FollowersAdd(BaseModel):
    user_ids: list[int] = Field(min_length=1, max_length=50)


class CustomerRestore(BaseModel):
    """恢复一个被**直接删除**的客户（03-API §42.2）。

    `owner_id` 是兼容参数：给了就作为**接手人**加入跟进人（客户转回私海）；
    不传则只恢复删除标记（跟进人保留）。
    """

    model_config = ConfigDict(extra="ignore")

    owner_id: int | None = None


class PoolRelease(BaseModel):
    """人工把客户放进公海。

    `reason` 不只是留痕：客户**还在履约中**（有在途订单/未结应收/有效正式报价/
    在途打样）时，普通释放会被拦；填了原因表示主管**明确要求例外释放**，
    这时才放行，并把保护事项与原因一起写进审计（返工单 6.3）。
    """

    #: 同样写进 `customer_owner_history.reason`（`String(255)`）
    reason: str | None = Field(default=None, max_length=255)


class CustomerExportPurpose(str, Enum):
    CUSTOMER_FOLLOW_UP = "customer_follow_up"
    BUSINESS_ANALYSIS = "business_analysis"
    MANAGEMENT_REPORT = "management_report"
    DATA_RECONCILIATION = "data_reconciliation"
    HISTORICAL_MIGRATION = "historical_migration"
    OTHER = "other"


CustomerStage = Literal["understanding", "quote", "sample", "first_order", "repeat", "stable"]


class CustomerExportFilter(BaseModel):
    """导出筛选条件，与列表页参数保持一致。"""

    purpose: CustomerExportPurpose
    purpose_note: str | None = Field(default=None, max_length=200)
    keyword: str | None = None
    stage: CustomerStage | None = None
    activity: str | None = None
    level: str | None = None
    status: str | None = None
    source: str | None = None
    owner_id: int | None = None
    #: true = 只导出我跟进的客户（有效跟进人包含当前用户）
    mine: bool = False
    pool_status: str | None = None
    is_distributor: bool | None = None

    @model_validator(mode="after")
    def validate_purpose_note(self):
        note = (self.purpose_note or "").strip()
        if self.purpose == CustomerExportPurpose.OTHER and not note:
            raise ValueError("用途选择“其他”时，补充说明必填")
        if self.purpose != CustomerExportPurpose.OTHER and note:
            raise ValueError("仅用途选择“其他”时填写补充说明")
        self.purpose_note = note or None
        return self


class ContactCreate(ContactInlineCreate):
    is_primary: bool = False
    remark: str | None = None


class ContactForCustomerCreate(ContactCreate):
    request_key: str | None = Field(default=None, max_length=MAX_KEY_LENGTH)


class ContactUpdate(PatchModel):
    model_config = ConfigDict(extra="ignore")

    name: str | None = None
    title: str | None = None
    department: str | None = None
    mobile: str | None = None
    email: str | None = None
    wechat: str | None = None
    wangwang: str | None = None
    #: 阿里巴巴店铺账号（2026-12-08）：和微信号、旺旺名称并列的联系渠道。
    alibaba: str | None = None
    is_primary: bool | None = None
    remark: str | None = None


class ContactStandaloneCreate(ContactCreate):
    """扁平路径创建联系人（03-API §8 `POST /contacts`）。

    嵌套路径（`/customers/{id}/contacts`）的客户 id 在 URL 上，
    扁平路径没有，所以这里必填。
    """

    customer_id: int


class ContactBindCustomer(BaseModel):
    """把联系人绑定 / 改挂到客户（03-API §8）。"""

    customer_id: int
    is_primary: bool = False
