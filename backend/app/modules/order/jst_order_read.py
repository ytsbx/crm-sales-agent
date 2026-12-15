"""聚水潭 read-only order payload and attribution helpers."""
import contextlib

from sqlalchemy import distinct, func, or_, select
from decimal import Decimal, InvalidOperation
from datetime import datetime
import io
import json
import os
from pathlib import Path
import sys


def _decimal(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        return None
    return str(result) if result.is_finite() else None


def _timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    if stamp.year >= 2000:
        return stamp.isoformat(sep=" ", timespec="seconds")
    return None


SERVICE_TYPES = ("换货订单", "补发订单")


def service_order_filter(column):
    types = "," + func.replace(func.coalesce(column, ""), " ", "") + ","
    return or_(*(types.contains(f",{kind},") for kind in SERVICE_TYPES))


def service_kind(value):
    types = {part.strip() for part in str(value or "").split(",")}
    kinds = types.intersection(SERVICE_TYPES)
    return next(iter(kinds)) if len(kinds) == 1 else None


def service_link(row):
    # Keep separate from split-order grouping: this is a new physical order.
    if not service_kind(row.get("type")):
        return {}
    ids = [str(row.get(k) or "") for k in ("link_o_id", "as_id")]
    if not all(v.isascii() and v.isdecimal() and len(v) <= 19 and 0 < int(v) < 2**63 for v in ids):
        return {}
    if int(ids[0]) == int(row["o_id"]):
        return {}
    return {"service_parent_id": str(int(ids[0])), "service_case_id": str(int(ids[1]))}


def parse_page(result, page):
    data = result.get("data") if isinstance(result.get("data"), dict) else result
    rows = data.get("orders")
    if (str(result.get("code")) != "0" or data.get("page_index") != page
            or type(data.get("has_next")) is not bool or not isinstance(rows, list)
            or len(rows) > 100 or (data["has_next"] and not rows)):
        raise ValueError("Invalid order page")
    orders = []
    for row in rows:
        order_id = str(row.get("o_id") or "")
        if not order_id.isascii() or not order_id.isdecimal():
            raise ValueError("Invalid ERP order id")
        currency = str(row.get("currency") or "").strip().upper()
        cny = currency in ("", "CNY", "RMB")
        paid_amount = _decimal(row.get("paid_amount")) if cny else None
        orders.append({
            **service_link(row),
            "order_id": order_id, "online_order_no": row.get("so_id"),
            "shop": row.get("shop_name"), "ordered_at": row.get("order_date"),
            "shop_id": str(row.get("shop_id") or "0"), "labels": row.get("labels"),
            "distributor_id": row.get("drp_co_id_from"), "buyer_id": row.get("buyer_id"),
            # 分销商名字只在订单接口上有（出库单只有 drp_co_id_from 一串编号）。
            # 2026-12-10 主人定的口径：分销商一律按单带出来，不另建客户档案。
            "distributor_name": (str(row.get("drp_from") or "").strip() or None),
            "sales_staff_name": row.get("order_staff_name"),
            "status": row.get("status"), "order_type": row.get("type"),
            "is_split": row.get("is_split") is True,
            # Used only while verifying a complete source lookup. Never stored or returned by CRM.
            "source_payment_id": str(row.get("outer_pay_id") or "").strip() or None,
            "amount": _decimal(row.get("pay_amount")) if cny else None,
            "freight": _decimal(row.get("freight")) if cny else None,
            **{k: _decimal(row.get(k)) if cny else None
               for k in ("free_amount", "shop_free_amount", "platform_free_amount")},
            "paid_amount": paid_amount,
            "paid_at": _timestamp(row.get("pay_date")) if paid_amount is not None and Decimal(paid_amount) > 0 else None,
            "unsupported_currency": not cny,
            **({"verification_lines": [
                {"sku": i.get("sku_id"), "type": i.get("sku_type"), "qty": _decimal(i.get("qty")),
                 "price": _decimal(i.get("price")), "amount": _decimal(i.get("amount"))}
                for i in row["items"]
            ]} if cny and any(i.get("sku_type") == "no_deliver" for i in row.get("items") or []) else {}),
            "items": [
                {"sku": item.get("sku_id"), "name": item.get("name"),
                 "quantity": _decimal(item.get("qty")), "price": _decimal(item.get("price")) if cny else None,
                 "bundle": item.get("src_combine_sku_id"), "gift": item.get("is_gift")}
                for item in row.get("items") or []
            ],
        })
    return {"items": orders, "has_next": data["has_next"]}


def with_original_orders(records):
    """Resolve split children only against a unique original in a complete source lookup."""
    originals = {}
    for row in records:
        key = (row.get("shop_id"), row.get("online_order_no"), row.get("source_payment_id"))
        if all(key) and key[0] != "0" and row.get("status") == "Split" and not row.get("is_split"):
            originals.setdefault(key, set()).add(int(row["order_id"]))
    result = []
    for row in records:
        key = (row.get("shop_id"), row.get("online_order_no"), row.get("source_payment_id"))
        parents = originals.get(key, set())
        if row.get("is_split") and len(parents) == 1:
            row = {**row, "original_order_id": next(iter(parents))}
        result.append({**row, "split_checked": True})
    return result


def parse_after_sale_page(result, page):
    data = result.get("data") if isinstance(result.get("data"), dict) else result
    rows = next((data[key] for key in ("datas", "refunds") if isinstance(data.get(key), list)), None)
    if (str(result.get("code")) != "0" or data.get("page_index") != page
            or type(data.get("has_next")) is not bool or not isinstance(rows, list)
            or len(rows) > 100 or (data["has_next"] and not rows)):
        raise ValueError("Invalid after-sale page")
    cases = []
    for row in rows:
        order_id = str(row.get("o_id") or "")
        case_id = str(row.get("as_id") or "")
        if not all(value.isascii() and value.isdecimal() and 0 < int(value) < 2**63
                   for value in (order_id, case_id)):
            continue
        cny = str(row.get("currency") or "").strip().upper() in ("", "CNY", "RMB")
        cases.append({
            "order_id": str(int(order_id)),
            "case_id": str(int(case_id)),
            "type": row.get("type"),
            "status": row.get("status"),
            "platform_status": row.get("shop_status"),
            "goods_status": row.get("good_status"),
            "refund_amount": _decimal(row.get("refund")) if cny else None,
            "buyer_received_refund": _decimal(row.get("buyer_receive_refund")) if cny else None,
            "modified_at": _timestamp(row.get("modified")),
        })
    return {"items": cases, "has_next": data["has_next"]}


def business_channel(row: dict, offline_shop_ids: set[str]) -> str | None:
    types = {value.strip() for value in str(row.get("order_type") or "").split(",")}
    labels = {value.strip() for value in str(row.get("labels") or "").split(",")}
    if "供销Plus" in types:
        return "供销分销"
    if row.get("shop_id") in offline_shop_ids or (row.get("shop_id") == "0" and row.get("shop") == "{线下}"):
        return "线下批发"
    if "月结（业务用）" in labels:
        return "业务月结"
    return None


def order_owners_stmt():
    """只有一位可确认业务员的订单才可按个人或部门授权查看。"""
    from app.modules.shipment.model import JstShipment
    from app.modules.shipment.service import VOID_STATUSES

    owner = JstShipment.sales_owner_id
    return (
        select(JstShipment.o_id, func.min(owner).label("owner_id"))
        .where(JstShipment.o_id.is_not(None), JstShipment.status.notin_(VOID_STATUSES), owner.is_not(None))
        .group_by(JstShipment.o_id)
        .having(func.count(distinct(owner)) == 1)
    )


def assigned_orders_stmt(owner_ids: list[int]):
    owners = order_owners_stmt().subquery()
    return select(owners.c.o_id).where(owners.c.owner_id.in_(owner_ids))


if __name__ == "__main__":
    bridge_root = Path(sys.argv[1]).resolve()
    params = json.loads(sys.argv[2])
    sys.path.insert(0, str(bridge_root))
    os.chdir(bridge_root)
    after_sale = len(sys.argv) > 3 and sys.argv[3] == "--after-sales"
    route = "/open/refund/single/query" if after_sale else "/open/orders/single/query"
    parser = parse_after_sale_page if after_sale else parse_page
    with contextlib.redirect_stdout(io.StringIO()):
        from app.clients.jst_client import JSTClient
        result = JSTClient(db=None)._signed_request("POST", route, params, log_to_db=False)
    print(json.dumps(parser(result, params["page_index"]), ensure_ascii=False, default=str))
