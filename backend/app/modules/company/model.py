"""我方签约主体档案。

## 为什么要有这张表

销售合同、月结协议的「我方信息」以前只有一个全局文本 `company_name`（系统设置里那条
"示例公司（请替换为公司全称）"）。2026-11-13 之所以把它改成**由经办人手填**
（`contract/schema.py` 的 `our_company`），是因为多个主体并存时，全局默认值
会把 A 公司的合同写成 B 公司——错在最要命的地方。

但"每次手填"留下两个新问题：

1. 全称太长，靠记忆重敲，错一个字合同就废；
2. 同一家主体在不同合同里可能写成两个样子，事后核对税号对不上。

这张表就是把"手填"换成"选一条"：选完仍允许在单据上覆盖本次写法，
既不丢 11-13 的自由度，也不用每次重敲。
"""

from sqlalchemy import BigInteger, Boolean, Index, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.base import Base, IdMixin, TimestampMixin

#: 主体状态。不做硬删除：合同快照里存了主体全称，档案行删了会让人查不到出处，
#: 所以"不用了"统一走停用，历史仍可追溯。
SUBJECT_STATUS_LABEL = {
    "active": "启用",
    "disabled": "已停用",
}


class CompanySubject(Base, IdMixin, TimestampMixin):
    """一条 = 一个可以签约的我方主体（营业执照上的那家公司）。"""

    __tablename__ = "company_subjects"
    __table_args__ = (
        # 全称唯一：同一家公司只能有一条，避免"选哪条"变成猜谜。
        Index("uq_company_subject_name", "name", unique=True),
        # 统一社会信用代码唯一，但允许为空（历史主体可能还没补）。
        # 用部分索引：空值不参与唯一性，否则第二条空值就撞约束。
        Index(
            "uq_company_subject_credit_code",
            "credit_code",
            unique=True,
            postgresql_where=text("credit_code IS NOT NULL AND credit_code <> ''"),
            sqlite_where=text("credit_code IS NOT NULL AND credit_code <> ''"),
        ),
        # 默认主体只能有一条：合同页没选时用它。
        # 唯一索引兜住并发下"两个管理员同时设默认"的竞态。
        Index(
            "uq_company_subject_default",
            "is_default",
            unique=True,
            postgresql_where=text("is_default"),
            sqlite_where=text("is_default"),
        ),
    )

    #: 公司全称（营业执照一致）。合同「我方主体名称」直接取这里。
    name: Mapped[str] = mapped_column(String(200))
    #: 内部简称：下拉里显示成"天初（义乌）"，比全称好扫。
    short_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: 统一社会信用代码，18 位；允许为空，填了就必须唯一。
    credit_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    #: 注册地址/通讯地址。合同正文的"地址"一栏用它。
    address: Mapped[str | None] = mapped_column(String(255), nullable=True)
    #: 联系电话（合同落款用）。
    phone: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: 法定代表人。
    legal_person: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: 开户银行与账号：月结协议、付款条款要用。
    bank_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    bank_account: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: 是否默认主体。全局至多一条（见上面的部分唯一索引）。
    is_default: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    #: active / disabled，见 SUBJECT_STATUS_LABEL。
    status: Mapped[str] = mapped_column(
        String(16), default="active", server_default="active", nullable=False
    )
    #: 备注（例如"仅用于华东区签约"）。
    remark: Mapped[str | None] = mapped_column(String(255), nullable=True)
    #: 建这条记录的人，便于事后追。
    created_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
