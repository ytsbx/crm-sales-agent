"""合同与月结协议：模板版本 + 文档台账（CRM 完整实现方案 §3.6/场景14）。

设计口径：
- 模板一行一个**版本**：改模板=新增版本，旧版本永远可追溯（生成文件钉死版本）；
- 文档保存**生成时数据快照**（content_snapshot/filled_data）——客户资料之后改了，
  已生成的合同原文不变（§四："历史已发送/已签署版本不原地重算"）；
- 待签草稿（draft）/已签署（signed）/已作废（void）状态分明，签署件走
  通用附件挂载（business_type="contract"），下载不等于已签，签了才算签；
- 电子签章不是前置：线下签=上传扫描件登记。
"""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.base import Base, IdMixin, JSONType

DOC_TYPE_LABEL = {
    "contract": "销售合同",
    "monthly": "月结协议",
    # 培训资料复用同一张「资料文件」表，但走独立的 /library/materials 接口和页面；
    # 合同资料库的列表默认排除这个类型，两边不混在一起。
    "training": "培训资料",
}

DOC_STATUS_LABEL = {
    "draft": "待签草稿",
    "signed": "已签署",
    "void": "已作废",
}


class ContractTemplate(Base, IdMixin):
    """模板资料库一行一个版本。

    版本号是**永久标识**，所以 (类型, 名称, 版本) 上加唯一约束：
    - 「第 2 版」永远只能指向同一份原文件。没有这个约束，两个管理员同时新建同名
      模板会双双算出 v2 并各插一行，历史文件钉死的"模板 v2"就有两个真相；
    - 约束也是并发创建的最后一道防线（见 service.create_file_template 的重取逻辑）。
    """

    __tablename__ = "contract_templates"
    __table_args__ = (
        UniqueConstraint("doc_type", "name", "version", name="uq_contract_template_version"),
    )

    doc_type: Mapped[str] = mapped_column(String(16), default="contract")  # contract/monthly
    name: Mapped[str] = mapped_column(String(128))
    version: Mapped[int] = mapped_column(BigInteger, default=1)
    # 历史文本模板正文；资料库新行固定空串，只存原文件，不参与生成。
    body: Mapped[str] = mapped_column(Text)
    # 历史文本模板启用开关；资料库新行固定 False。
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ContractDocument(Base, IdMixin):
    __tablename__ = "contract_documents"
    __table_args__ = (
        # 上传幂等键唯一；与库里的唯一约束同名同列
        UniqueConstraint("request_key", name="uq_contract_document_request_key"),
    )

    doc_no: Mapped[str] = mapped_column(String(32), unique=True)
    doc_type: Mapped[str] = mapped_column(String(16), default="contract")
    title: Mapped[str] = mapped_column(String(200))
    customer_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("customers.id"))
    order_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("sales_orders.id"), nullable=True)
    quote_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # 合同钉死的报价**版本**：报价可以出 V2、V3，但这份合同依据的是哪一版必须可证。
    # 只记 quote_id 的话，事后只能看出"关联了这张报价单"，无法说明金额与条款依据的是
    # 哪一版——报价后来改过价，合同上写的金额到底有没有依据就成了扯不清的事。
    # 登记后固定，不因报价更新而漂移（要改就重新上传一份新合同）。
    quote_version_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("quote_versions.id"), nullable=True
    )
    # 上传时固定的一句话说明；完整条款以随附原文件为准。
    content_snapshot: Mapped[str] = mapped_column(Text)
    filled_data: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="draft")  # draft/signed/void
    # 月结协议到期日：到期前按设置提前量提醒负责人（调度自动任务）
    expiry_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    # 协议生效日。续签时必填（业务口径 2026-10-05：续签要明确新协议何时生效），
    # 否则处理不了「提前签、未来才生效」——那种情况下旧协议还得继续适用一段。
    effective_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    # 补充协议/续签指向被补充的文档；历史原件不改写
    parent_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("contract_documents.id"), nullable=True)
    signed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    void_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # 上传请求的幂等键：前端打开上传弹窗时生成一个，重复点击 / 网络重试带的是同一个。
    # 后端据此把第二次请求认成"这份刚才已经传过了"，返回原来那份，
    # 而不是台账上多出一份内容完全相同的合同。
    request_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ContractDraft(Base, IdMixin):
    """合同生成草稿：业务员在系统里填的东西先存这里，再从草稿出 Word。

    为什么不直接用 `contract_documents`：
    - 台账一落，就得回答"占不占合同号、作废走哪条路、快照钉哪一版"，
      那是**正式合同**才需要回答的事；
    - 草稿是"填到一半还没定"的东西，要能反复改、能整条删，不该污染台账，
      也不该白占一个合同编号。

    所以这里只存"填了什么"：不存文件、不进审批、不取号。

    `fields` / `items` 整份存 JSON：
    - 模板要哪些格、明细有哪些列，本来就是随模板变的，
      加一格就改表结构的话，每改一次模板都要发一版迁移；
    - 代价是不能按字段做 SQL 查询——草稿按客户/创建人翻就够了，不需要。
    """

    __tablename__ = "contract_drafts"
    __table_args__ = (
        # 列表页固定按"这个客户的草稿"翻，独立索引避免全表扫。
        Index("ix_contract_draft_customer", "customer_id"),
        Index("ix_contract_draft_owner", "created_by"),
    )

    customer_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("customers.id"))
    subject_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("company_subjects.id"))
    # 明细从哪一版报价带出来的：出过 V2/V3 时，草稿也要能说清依据哪一版。
    quote_version_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("quote_versions.id"), nullable=True
    )
    doc_no: Mapped[str | None] = mapped_column(String(32), nullable=True)
    sign_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    #: 业务员填/改过的值，键是模板上的中文名，例如 {"甲方信用代码": "9133..."}。
    fields: Mapped[dict] = mapped_column(JSONType, default=dict)
    #: 业务员确认过的明细行；空列表表示"还没带明细"，不是"没有货"。
    items: Mapped[list] = mapped_column(JSONType, default=list)
    #: 最后一次成功导出 Word 的时间。用来区分"存了没导"和"导过了"。
    last_exported_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ContractExport(Base, IdMixin):
    """每次「导出 Word」留一份底稿：那一刻真正交给业务员的那个文件。

    为什么草稿之外还要这张表（2026-12-06 用户拍板"留底"）：
    - 草稿只是"填到一半的工作台"，它会被继续改；导出后业务员拿走的文件
      和草稿不再是同一份东西；
    - 文件一下到本机就脱离系统，三个月后要回答"上个月给某客户的合同
      到底是哪一版、金额多少、谁出的"，草稿只会显示**最后一次**填的内容，
      答不了这个问题；
    - 所以每导出一次就钉一份字节 + 校验值 + 当时的金额/抬头快照，
      只增不改。重复导出就多一行，本身构成"改了几版"的痕迹。

    与 `contract_documents`（正式合同台账）的区别，别混：
    - 这里**不占合同号、不进审批、不参与作废**，也不代表客户已收到；
    - 台账回答"这份合同签了没有"，这里只回答"系统出过哪几份 Word"。

    `file_id` 指向 `files`：字节本体走统一存储（本地磁盘/对象存储都行），
    这张表只存"是谁的、哪一次、多少钱"，不重复存字节。
    """

    __tablename__ = "contract_exports"
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    __table_args__ = (
        # 生成页按客户翻"这个客户导出过几份"
        Index("ix_contract_export_customer", "customer_id"),
        # 从草稿追溯"这份草稿导出过几次"
        Index("ix_contract_export_draft", "draft_id"),
    )

    customer_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("customers.id"))
    #: 我方签约主体：合同乙方抬头永远从档案来，这里钉住当时选的是哪一家
    subject_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("company_subjects.id"))
    #: 从哪份草稿出来的。允许为空：业务员可以不存草稿直接导。
    draft_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("contract_drafts.id"), nullable=True
    )
    #: 依据哪一版报价。报价出过 V2/V3 时，这是唯一能说清"金额依据哪一版"的东西。
    quote_version_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("quote_versions.id"), nullable=True
    )
    #: 导出时写在合同上的编号；没填编号就是"待编号"（原样存，事后能看出当时没号）。
    doc_no: Mapped[str | None] = mapped_column(String(32), nullable=True)
    sign_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    #: 文件本体（files 表），下载前要按 checksum 校验，损坏件不能发给客户
    file_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("files.id"))
    #: 落盘时的文件名：下载时按它命名，和业务员当时看到的一致
    file_name: Mapped[str] = mapped_column(String(255))
    #: 当时的含税总金额与行数：列表页直接显示，不用为了看一眼金额去解析 docx
    total_with_tax: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    item_count: Mapped[int] = mapped_column(BigInteger, default=0)
    #: 导出时还剩几处红字要在 Word 里人工确认（0 = 全填满了）
    pending_red_hints: Mapped[int] = mapped_column(BigInteger, default=0)
    created_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ContractMediaLink(Base, IdMixin):
    r"""签署回传的外部文件链接（视频为主）。

    为什么不在库里存视频本体（2026-12-07 主人定：上传 NAS，服务器只留链接）：
    一份合同的签约视频 2–3 个、十来分钟，按 1080p 算一单就是 1–3 GB，
    塞进应用服务器迟早把盘撑满，备份也跟着变形。视频留在 NAS，这里只记
    "哪个文件、在哪"，点开就能看，CRM 不承担存储和带宽。

    url 两种形态都收：http(s) 分享链接（浏览器能直接打开），或 \\server\share
    这种共享路径（只能复制到资源管理器里打开，前端会提示）。
    """

    __tablename__ = "contract_media_links"
    __table_args__ = (
        Index("ix_contract_media_links_doc", "document_id"),
    )

    document_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("contract_documents.id"), nullable=False
    )
    #: 给业务员看的名字，如「签约现场」「客户盖章特写」
    title: Mapped[str] = mapped_column(String(64))
    #: 链接或共享路径，原样存
    url: Mapped[str] = mapped_column(Text)
    #: 可选说明：多大、多长、谁拍的
    note: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
