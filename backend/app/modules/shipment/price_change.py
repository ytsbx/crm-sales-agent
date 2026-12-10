"""出货明细人工改价：原价与每次改动全程留痕（2026-12-10 主人口径）。

不做完成前核对、不弹清单、不自动改价。信息摆在页面上，业务员自己决定改不改；
只要改，就记改前价、改后价、谁改、什么时候、为什么，绝不静默覆盖。
原价不靠 `jst_shipments.raw`（每次同步会被整体覆盖），单独存快照。
"""

from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import BigInteger, DateTime, ForeignKey, Index, Numeric, String, select
from sqlalchemy.orm import Mapped, mapped_column

from app.core.audit import write_audit
from app.core.base import Base, IdMixin
from app.core.errors import AppError, ErrorCode
from app.modules.shipment.model import JstShipmentItem


class JstShipmentPriceChange(Base, IdMixin):
    """一次改价一行；某明细最早一行的 old_price 就是原价。"""

    __tablename__ = "jst_shipment_price_changes"
    __table_args__ = (Index("ix_jst_price_changes_ioi", "ioi_id", "id"),)

    shipment_id: Mapped[int] = mapped_column(ForeignKey("jst_shipments.id"), index=True)
    item_id: Mapped[int] = mapped_column(BigInteger)
    ioi_id: Mapped[int] = mapped_column(BigInteger)
    sku_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    old_price: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    new_price: Mapped[Decimal] = mapped_column(Numeric(18, 4))
    old_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    new_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    reason: Mapped[str] = mapped_column(String(500))
    changed_by: Mapped[int] = mapped_column(BigInteger)
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


async def price_context(session, *, shipment_id: int, items: list[dict]) -> list[dict]:
    """给每条明细补原价、CRM 当前报价、改价历史；查不到的报价留空，不判对错。"""
    rows = (await session.execute(
        select(JstShipmentPriceChange)
        .where(JstShipmentPriceChange.shipment_id == shipment_id)
        .order_by(JstShipmentPriceChange.id)
    )).scalars().all()
    user_ids = {int(r.changed_by) for r in rows}
    names: dict[int, str] = {}
    if user_ids:
        # 改动人姓名只是展示辅助，表缺失不阻断详情
        try:
            from app.modules.user.model import User
            for uid, name in (await session.execute(
                select(User.id, User.name).where(User.id.in_(user_ids))
            )).all():
                names[int(uid)] = name or ""
        except Exception:
            pass
    by_ioi: dict[int, list[dict]] = {}
    for r in rows:
        by_ioi.setdefault(int(r.ioi_id), []).append({
            "old_price": r.old_price, "new_price": r.new_price,
            "reason": r.reason,
            "changed_by": names.get(int(r.changed_by), str(r.changed_by)),
            "changed_at": r.changed_at.isoformat() if r.changed_at else None,
        })
    # CRM 报价：按 SKU 编码取当前建议零售价；查不到就不给参考值（不判异常）
    codes = [i.get("sku_id") for i in items if i.get("sku_id")]
    ref: dict[str, Decimal] = {}
    if codes:
        # CRM 报价只是摆在页面上的参考信息，查不到就不给值、不判对错
        try:
            from app.modules.product.model import Sku
            from app.modules.pricing.model import ProductCost
            for code, price in (await session.execute(
                select(Sku.sku_code, ProductCost.sale_price)
                .join(ProductCost, ProductCost.sku_id == Sku.id)
                .where(Sku.sku_code.in_(codes))
            )).all():
                if price is not None:
                    ref.setdefault(str(code), price)
        except Exception:
            pass
    for item in items:
        hist = by_ioi.get(int(item.get("ioi_id") or 0), [])
        item["original_price"] = hist[0]["old_price"] if hist else item.get("sale_price")
        # 优先用「这张单当时」的基础价快照；没快照才回退 CRM 当前建议零售价
        item["reference_price"] = (item.get("base_price") if item.get("base_price") is not None
                                   else ref.get(item.get("sku_id")))
        item["price_changes"] = hist
    return items


async def change_item_price(session, *, shipment_id: int, item_id: int,
                            new_price: Decimal, reason: str, operator_id: int) -> dict:
    """人工改单价：行锁内改价 + 按数量重算明细金额 + 落快照 + 审计留痕。"""
    reason = (reason or "").strip()
    if not reason:
        raise AppError(ErrorCode.PARAM_ERROR, "改价必须填原因", 422)
    if new_price is None or new_price < 0:
        raise AppError(ErrorCode.PARAM_ERROR, "单价必须是非负金额", 422)
    item = (await session.execute(
        select(JstShipmentItem)
        .where(JstShipmentItem.id == item_id, JstShipmentItem.shipment_id == shipment_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )).scalars().first()
    if item is None:
        raise AppError(ErrorCode.NOT_FOUND, "出货明细不存在", 404)
    old_price, old_amount = item.sale_price, item.sale_amount
    item.sale_price = new_price
    item.sale_amount = new_price * item.qty if item.qty is not None else None
    item.line_ok = True if item.qty is not None else None
    moment = datetime.now(UTC)
    session.add(JstShipmentPriceChange(
        shipment_id=shipment_id, item_id=item.id, ioi_id=item.ioi_id, sku_id=item.sku_id,
        old_price=old_price, new_price=new_price,
        old_amount=old_amount, new_amount=item.sale_amount,
        reason=reason[:500], changed_by=operator_id, changed_at=moment,
    ))
    await write_audit(
        session, operator_id=operator_id, action="shipment_price_change",
        business_type="jst_shipment", business_id=shipment_id,
        after={"ioi_id": item.ioi_id, "sku_id": item.sku_id,
               "old_price": str(old_price) if old_price is not None else None,
               "new_price": str(new_price), "reason": reason[:500],
               "old_amount": str(old_amount) if old_amount is not None else None,
               "new_amount": str(item.sale_amount) if item.sale_amount is not None else None},
    )
    await session.flush()
    return {"item_id": item.id, "old_price": old_price, "new_price": new_price,
            "sale_amount": item.sale_amount, "reason": reason}
