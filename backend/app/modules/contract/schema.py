"""合同模板与文档接口的请求体。"""

from datetime import date
from decimal import Decimal
from typing import Literal, Any

from pydantic import BaseModel, Field, field_validator
from app.core.patch_schema import CreateModel


class TemplateFileCreate(CreateModel):
    """合同模板库：保存一版标准合同/月结协议原文件。

    只有"类型 + 名称 + 已上传的文件"，**没有正文与启用开关**——
    系统模板生成已删除，这里存的是给人下载后按客户填写的原件。
    """

    doc_type: str = "contract"  # contract / monthly
    name: str = Field(min_length=1, max_length=128)
    file_id: int = Field(gt=0)


class DocumentCreate(BaseModel):
    """上传合同原文件；历史模板字段保留用于兼容，新增入口只接受上传。"""

    template_id: int | None = None
    ledger_export_id: int | None = Field(default=None, gt=0)
    original_file_id: int | None = Field(default=None, gt=0)
    contract_origin: Literal["company", "customer"] | None = None
    customer_id: int
    order_id: int | None = None
    quote_id: int | None = None
    # 合同钉死的报价**版本**。报价可以出 V2/V3，只记报价单号无法证明金额依据的是哪一版。
    # 不传也能上传，但不传就没有冻结金额——登记签署前必须补上正式依据。
    # 只传 order_id 时，后端会按订单依据的那一版自动带出来。
    quote_version_id: int | None = None
    #: 与 `contract_documents.title` 的 `String(200)` 对齐（2026-10-14 审查补）：
    #: 原来完全不限长，传 201+ 字必撞列宽报 500（服务端拼的默认标题也会超，
    #: 那条在 `service.generate_document` 里用 `fit_column` 收进列宽）。
    title: str | None = Field(default=None, max_length=200)
    #: 合同编号（钉钉表单里的“合同编号”）：经办人手动填写时用这个；
    #: 留空则沿用 CRM 自动生成的编号（doc_no）。
    contract_number: str | None = Field(default=None, max_length=64)
    #: 签约主体（钉钉/OA 表单的“我方信息/对方信息”）：上传时由经办人填写
    our_company: str | None = Field(default=None, max_length=200)
    counterparty_name: str | None = Field(default=None, max_length=200)
    #: 钉钉/OA 表单的「合同编号生成方式」：manual=手动填写，rule=选择已有规则
    contract_number_rule_type: str | None = Field(default=None, max_length=32)
    #: 「选择已有规则」时的规则名（智能合同目前只提供“系统默认规则”）
    contract_number_rule_fix: str | None = Field(default=None, max_length=64)
    extra_fields: dict[str, Any] = Field(default_factory=dict)
    expiry_date: date | None = None
    # 协议生效日。续签时必填（业务口径 2026-10-05）：只记到期日处理不了
    # 「提前签、未来才生效」——那种情况下旧协议还得继续适用一段。
    effective_date: date | None = None
    parent_id: int | None = None
    # 续签时**是否替代旧协议**：勾了才结束旧协议的在办提醒。
    # 默认不勾——提前续签、旧协议还在适用期是很常见的情况，
    # 一登记就掐掉旧提醒会让还在生效的协议没人管。
    supersede_parent: bool = False
    # 幂等键：前端打开上传弹窗时生成一个，重复提交 / 网络重试带同一个值。
    # 不传也能用，但那样重复提交就防不住——所以前端必须带。
    request_key: str | None = Field(default=None, max_length=64)
    source_type: str = Field(default="crm_template", pattern="^(crm_template|customer_drafted)$")


class ContractOaStart(BaseModel):
    """发起 OA 合同审批时，由经办人明确填写的两个签约主体。

    2026-11-13 用户明确：主体信息改成**由人填**，不再由系统按客户/公司抬头自动写。
    """

    extra_fields: dict[str, Any] = Field(default_factory=dict)
    expected_template_version: int | None = Field(default=None, strict=True, ge=1)

    our_company: str = Field(min_length=1, max_length=200)
    counterparty_name: str = Field(min_length=1, max_length=200)

    @field_validator("our_company", "counterparty_name")
    @classmethod
    def strip_and_require(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("签约主体不能为空")
        return value


class DocumentSign(BaseModel):
    """登记签署：file_id 来自通用上传接口（/files/upload），签的是扫描件。"""

    file_id: int
    note: str | None = None
    reuse_reason: str | None = Field(default=None, max_length=255)


class MediaLinkCreate(BaseModel):
    r"""签署回传的媒体位置：视频放 NAS，CRM 只记位置（2026-12-07 定）。

    url 收三种：
    - `http(s)://` 分享链接，浏览器能直接打开；
    - `\\server\share` 共享路径，只能复制到资源管理器里打开，前端标注提示；
    - `/api/...` 内部预览地址 —— 直传视频时文件落在 NAS，登记的是
      `/api/v1/files/{id}/preview`。2026-12-08 补：原先只认前两种，导致
      点「上传视频」文件传完后，登记被校验挡掉，用户只看到一句格式提示。
    """

    title: str = Field(min_length=1, max_length=64)
    url: str = Field(min_length=1, max_length=2000)
    note: str | None = Field(default=None, max_length=255)

    @field_validator("title", "url")
    @classmethod
    def _strip(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("不能为空")
        return value

    @field_validator("url")
    @classmethod
    def _check_scheme(cls, value: str) -> str:
        # `/api/` 只放行直传视频登记的内部预览地址；不放行任意以 / 开头的字符串，
        # 免得 `/etc/passwd` 这类也被当成"链接"存进库。
        if value.startswith(("http://", "https://", "\\\\", "/api/")):
            return value
        raise ValueError("填 http(s) 分享链接、\\\\服务器\\目录 共享路径，或直传视频生成的内部地址")


class DocumentVoid(BaseModel):
    reason: str = Field(min_length=1, max_length=255)

    @field_validator("reason")
    @classmethod
    def _reason_not_blank(cls, value: str) -> str:
        # `min_length=1` 挡不住 "   " —— 三个空格也算"填了"。作废原因是要写进台账和
        # 审计、给后人看的东西，纯空白跟不填一样没法追溯，等同默认值。
        text = value.strip()
        if not text:
            raise ValueError("请填写作废原因")
        return text


class ContractDocxItem(BaseModel):
    """合同明细的一行（导出 Word 用）。

    字段名用**中文**是有意的：模板表头就是这几个字，中间再翻一层英文名，
    排查"为什么备注跑到图片格里"时要来回对照两套名字。
    """

    model_config = {"extra": "ignore"}

    产品名称: str = Field(min_length=1, max_length=200)
    产品编码: str | None = Field(default=None, max_length=64)
    规格型号: str | None = Field(default=None, max_length=200)
    不含税单价: Decimal = Field(ge=0, max_digits=16, decimal_places=4, allow_inf_nan=False)
    数量: Decimal = Field(gt=0, max_digits=16, decimal_places=3, allow_inf_nan=False)
    产品备注: str | None = Field(default=None, max_length=255)


class ContractDocxDraft(BaseModel):
    """导出前的一次填写：系统预填 + 业务员手填。

    `fields` 里放的是**覆盖值**（键就是模板上的中文名），例如
    `{"甲方法定代表人": "陈海", "税点": "8", "生产天数": "40"}`。
    系统只自动带三类：客户名称、我方主体五项、报价明细。
    客户的税号/地址/法定代表人一律手填 —— 87 家客户税号全空，
    带个空值进去等于骗业务员"已经填好了"（2026-12-05 口径）。
    """

    model_config = {"extra": "ignore"}

    #: 从已存草稿出合同：给了它就是"打开上次那份接着弄"，请求体里没给的项沿用草稿值。
    draft_id: int | None = Field(default=None, gt=0)
    customer_id: int = Field(gt=0)
    subject_id: int = Field(gt=0)
    doc_no: str | None = Field(default=None, max_length=32)
    sign_date: date | None = None
    #: 从报价版本带明细；给了它就不用再传 items（传了以 items 为准，方便手改）。
    quote_version_id: int | None = Field(default=None, gt=0)
    items: list[ContractDocxItem] | None = None
    fields: dict[str, str] = Field(default_factory=dict)
    #: 这次在页面上现填的乙方三项（法人/电话/地址）要不要顺手存回主体档案。
    #: 只补空、不覆盖；31 家里 30 家没有这三项，业务员用一次补一家（2026-12-07）。
    save_subject_info: bool = False
    #: 合同上的客户开票信息要不要存回客户档案。同样只补空、不覆盖（2026-12-07）。
    save_customer_info: bool = False
