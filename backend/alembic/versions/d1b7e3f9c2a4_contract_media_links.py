"""合同签署回传的外部文件链接（视频放 NAS，CRM 只存位置）

- 一份合同可挂多条链接，一行一个视频：标题 + 链接 + 说明；
- 只存位置不存文件本体：签约视频一单 1–3 GB，放应用服务器会把盘撑满；
- 软删：清单里消失，审计与历史仍能查到登记过什么。
"""

from alembic import op
import sqlalchemy as sa


revision = "d1b7e3f9c2a4"
down_revision = "c9a4e1f7b2d8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "contract_media_links",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column(
            "document_id",
            sa.BigInteger(),
            sa.ForeignKey("contract_documents.id"),
            nullable=False,
        ),
        sa.Column("title", sa.String(length=64), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("note", sa.String(length=255), nullable=True),
        sa.Column("created_by", sa.BigInteger(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_contract_media_links_doc", "contract_media_links", ["document_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_contract_media_links_doc", table_name="contract_media_links")
    op.drop_table("contract_media_links")
