from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import BigInteger, DateTime, ForeignKey, Index, SmallInteger, String, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.base import Base, JSONType


class SatisfactionLink(Base):
    __tablename__ = "satisfaction_links"

    salesperson_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), primary_key=True)
    token: Mapped[UUID] = mapped_column(Uuid, unique=True)


class SatisfactionResponse(Base):
    __tablename__ = "satisfaction_responses"
    __table_args__ = (Index("ix_satisfaction_responses_salesperson_date", "salesperson_id", "created_at"),)

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    salesperson_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), primary_key=True)
    salesperson_name: Mapped[str] = mapped_column(String(64))
    template_version: Mapped[int] = mapped_column(SmallInteger)
    score_tenths: Mapped[int] = mapped_column(SmallInteger)
    answers: Mapped[dict] = mapped_column(JSONType)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), server_default=func.now(), index=True,
    )
