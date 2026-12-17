"""共享资料独立于内部培训资料和合同原件。"""
from datetime import datetime

from sqlalchemy import BigInteger, DateTime, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.base import Base, IdMixin, TimestampMixin


class Category(Base, IdMixin):
    __tablename__ = "library_categories"
    name: Mapped[str] = mapped_column(String(40), unique=True)


class Manager(Base):
    __tablename__ = "library_managers"
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)


class Material(Base, IdMixin, TimestampMixin):
    __tablename__ = "library_shared"
    title: Mapped[str] = mapped_column(String(160))
    category_id: Mapped[int] = mapped_column(ForeignKey("library_categories.id"))
    version: Mapped[int]
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Edition(Base, IdMixin):
    __tablename__ = "library_editions"
    __table_args__ = (UniqueConstraint("material_id", "version"),)
    material_id: Mapped[int] = mapped_column(ForeignKey("library_shared.id"))
    version: Mapped[int]
    file_name: Mapped[str] = mapped_column(String(255))
    object_key: Mapped[str] = mapped_column(String(255))
    mime_type: Mapped[str] = mapped_column(String(128))
    size: Mapped[int] = mapped_column(BigInteger)
    uploaded_by: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Binding(Base, IdMixin):
    __tablename__ = "library_bindings"
    __table_args__ = (UniqueConstraint("material_id", "product_id", "sku_id"),)
    material_id: Mapped[int] = mapped_column(ForeignKey("library_shared.id"))
    product_id: Mapped[int] = mapped_column(BigInteger, index=True)
    sku_id: Mapped[int] = mapped_column(BigInteger)  # 0 表示整个款式


class Share(Base, IdMixin):
    __tablename__ = "library_shares"
    material_id: Mapped[int] = mapped_column(ForeignKey("library_shared.id"), index=True)
    token: Mapped[str] = mapped_column(String(64), unique=True)
    owner_id: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked: Mapped[bool]
    visits: Mapped[int]
    downloads: Mapped[int]
