"""周计划与审核版本；派发后的执行仍使用现有 tasks。"""
from datetime import date, datetime

from sqlalchemy import BigInteger, Date, DateTime, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.base import Base, IdMixin, JSONType, TimestampMixin


class SalesWeekPlan(Base, IdMixin, TimestampMixin):
    __tablename__ = "sales_week_plans"
    __table_args__ = (UniqueConstraint("owner_id", "week_start", name="uq_sales_week_plan_owner_week"),)

    owner_id: Mapped[int] = mapped_column(BigInteger, index=True)
    week_start: Mapped[date] = mapped_column(Date, index=True)
    status: Mapped[str] = mapped_column(String(16), default="draft")
    version: Mapped[int] = mapped_column(Integer, default=1)
    # 明细 id 稳定；历史审核版本另存，不覆盖已派发任务。
    items: Mapped[list] = mapped_column(JSONType, default=list)
    target_snapshot: Mapped[dict] = mapped_column(JSONType, default=dict)
    history: Mapped[list] = mapped_column(JSONType, default=list)
    generation_note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    review_note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_by: Mapped[int] = mapped_column(BigInteger)
    reviewed_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    issued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
