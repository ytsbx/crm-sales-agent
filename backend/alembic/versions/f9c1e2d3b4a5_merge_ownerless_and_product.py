"""合并线索取消负责人与产品旧字段迁移分叉

Revision ID: f9c1e2d3b4a5
Revises: e5a7c1d9b3f2, a824d197ef30
Create Date: 2026-12-05
"""

from typing import Sequence, Union

revision: str = "f9c1e2d3b4a5"
down_revision: Union[str, Sequence[str], None] = ("e5a7c1d9b3f2", "a824d197ef30")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
