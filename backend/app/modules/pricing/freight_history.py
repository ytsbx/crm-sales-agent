"""Read reviewed freight-bill samples and find comparable full shipments."""

import json
from datetime import date as Date
from decimal import Decimal
from pathlib import Path

from pydantic import BaseModel, Field, TypeAdapter


def billed_company(label: str) -> str | None:
    name = label.strip().strip("·").strip()
    if name in {"", "未记录", "找车"}:
        return None
    return {"三志": "三志物流", "安能": "安能物流", "宇佳": "宇佳物流"}.get(name, name)


class FreightBillItem(BaseModel):
    sku_code: str
    quantity: int = Field(gt=0)


class FreightBill(BaseModel):
    order_no: str | None = None
    waybill_no: str | None = None
    date: Date | None = None
    bill_date_label: str | None = None
    match_method: str | None = None
    sku_code: str
    province: str
    city: str
    origin: str | None = None
    quantity: int = Field(gt=0)
    package_quantity: str | None = None
    volume: Decimal | None = None
    total: Decimal = Field(ge=0, max_digits=14, decimal_places=2)
    billed_carrier: str
    dispatch_carrier: str | None = None
    source_row: int = Field(ge=2)
    mixed_items: list[FreightBillItem] = Field(default_factory=list)


def read_bills(path):
    return TypeAdapter(list[FreightBill]).validate_python(json.loads(Path(path).read_text(encoding="utf-8")))


def find_freight_bills(
    path: str, sku_codes: set[str], province: str, city: str, quantity: int, origin: str, company: str | None = None,
) -> tuple[list[FreightBill], list[str]]:
    if not path:
        return [], []
    bills = read_bills(path)
    single = []
    mixed = []
    for bill in bills:
        if (bill.province, bill.city) != (province, city) or bill.origin not in (None, origin):
            continue
        if bill.mixed_items:
            candidates = [item for item in bill.mixed_items if item.sku_code in sku_codes]
            if not candidates:
                continue
            item = min(candidates, key=lambda item: abs(item.quantity - quantity))
            if abs(item.quantity - quantity) * 4 <= quantity:
                mixed.append(bill.model_copy(update={"sku_code": item.sku_code, "quantity": item.quantity}))
        elif bill.sku_code in sku_codes and abs(bill.quantity - quantity) * 4 <= quantity:
            single.append(bill)

    def rank(bill: FreightBill):
        return bill.origin is None, abs(bill.quantity - quantity), -(bill.date or Date.min).toordinal(), bill.source_row

    companies = sorted({
        name for bill in [*single, *mixed] if (name := billed_company(bill.billed_carrier))
    })
    if company:
        single = [bill for bill in single if billed_company(bill.billed_carrier) == company]
        mixed = [bill for bill in mixed if billed_company(bill.billed_carrier) == company]
    return sorted(single, key=rank)[:5] + sorted(mixed, key=rank)[:3], companies
