"""出货台账接口入参。"""

from decimal import Decimal

from pydantic import BaseModel, Field


class ShipmentClaim(BaseModel):
    customer_id: int = Field(gt=0)
    sales_owner_id: int | None = Field(default=None, gt=0)
    preserve_sales_owner: bool = False
    # 同买家历史单回填范围（2026-12-11）：None=按买家全量回填（老行为）；
    # []=不回填；[id...]=只回填勾中的这几张。前端认领弹窗按勾选传。
    backfill_ids: list[int] | None = None


class BuyerLinkIn(BaseModel):
    shop_id: str = Field(min_length=1, max_length=32)
    buyer_id: str = Field(min_length=1, max_length=64)
    customer_id: int = Field(gt=0)
    buyer_name: str | None = Field(default=None, max_length=128)


class DrpLinkIn(BaseModel):
    drp_co_id: str = Field(min_length=1, max_length=32)
    customer_id: int = Field(gt=0)
    drp_name: str | None = Field(default=None, max_length=128)

class SalesLinkIn(BaseModel):
    jst_name: str = Field(min_length=1, max_length=128)
    user_id: int = Field(gt=0)


class ShipmentPriceChangeIn(BaseModel):
    """人工改单价：原因必填，改前改后全程留痕。"""
    sale_price: Decimal = Field(ge=0)
    reason: str = Field(min_length=1, max_length=500)
