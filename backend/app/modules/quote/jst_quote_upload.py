"""Send a single validated CRM quote order through the legacy JST gateway."""
from decimal import Decimal
from datetime import datetime
import contextlib
import io
import json
import os
from pathlib import Path
import re
import sys

ROOT = Path("/opt/jst-erp-bridge")
SHOPS = Path("/etc/crm-jst-writer/shops")
METHOD = "jushuitan.orders.upload"
CANCEL_METHOD = "jushuitan.orders.cancel"
ORDER_REFERENCE = r"(?:CRM-[0-9]{8}|CRM-Q([1-9][0-9]{0,17})-V([1-9][0-9]{0,17})(?:-R[1-9][0-9]{0,17})?)"
QUICK_ACCOUNT = "未知"
# ERP 手工下单下拉，2026-12-18。未指定时省略 lc_id。
WAREHOUSE_IDS = (13673110, 13708115)
CARRIERS = {
    "wms": "（由仓库设定）-wms",
    "ZTO.1": "中通速递-山东", "ZTO": "中通速递-金华", "YTO": "圆通速递-金华",
    "STO.8": "山东申通-抖音3公斤以上", "STO": "申通E物流-山东", "SF": "顺丰速运",
    "OTHER.CBERP": "山东-外部系统订单专用", "JTSD": "极兔速递（金华发）", "JD": "京东快递",
    "DUMMY.7": "金华-外部系统订单专用", "DUMMY.6": "线下物流-平原融辉",
    "DUMMY.5": "线下物流-货拉拉送货", "DUMMY.2": "线下物流-山东威海专线",
    "DUMMY.1": "线下物流-山东恒辉", "DUMMY": "无需物流-客户自提",
}
ORDER_FIELDS = {
    "so_id", "shop_id", "order_date", "shop_modified", "shop_status",
    "receiver_name", "receiver_phone", "receiver_state", "receiver_city",
    "receiver_district", "receiver_address", "remark", "freight", "pay_amount", "items",
}
ITEM_FIELDS = {"sku_id", "qty", "price", "amount", "base_price", "shop_sku_id", "name", "outer_oi_id"}


MANUAL_METHODS = ("银行转账", "微信", "支付宝")


def validate_manual(pay, total, stamp):
    limits = {"outer_pay_id": 50, "seller_account": 50, "buyer_account": 200, "pay_date": 19}
    if (not isinstance(pay, dict) or set(pay) != {*limits, "amount", "payment"}
            or pay["payment"] not in MANUAL_METHODS
            or any(not isinstance(pay[k], str) or not pay[k].isprintable() or not pay[k].strip()
                   or pay[k] != pay[k].strip() or len(pay[k]) > limit for k, limit in limits.items())
            or any(type(v) not in (int, Decimal) or not Decimal(v).is_finite()
                   or not 0 < v < 10**14 or Decimal(v).quantize(Decimal(".01")) != v
                   for v in (pay["amount"], total))
            or pay["amount"] > total):
        raise ValueError("Invalid manual payment")
    fmt = "%Y-%m-%d %H:%M:%S"
    value = datetime.strptime(pay["pay_date"], fmt)
    if value.strftime(fmt) != pay["pay_date"] or value.year < 2000 or value > datetime.strptime(stamp, fmt):
        raise ValueError("Invalid manual payment date")


def validate(payload, shops):
    orders = json.loads(payload, parse_float=Decimal)
    if not isinstance(orders, list) or len(orders) != 1 or not isinstance(orders[0], dict):
        raise ValueError("Exactly one quote order is required")
    order = orders[0]
    if "node" in order and (not isinstance(order["node"], str)
                            or not order["node"].strip() or len(order["node"]) > 256):
        raise ValueError("Invalid tax note")
    if "wms_co_id" in order and (type(order["wms_co_id"]) is not int or order["wms_co_id"] not in WAREHOUSE_IDS):
        raise ValueError("Invalid warehouse")
    if "lc_id" in order and (not isinstance(order["lc_id"], str) or order["lc_id"] not in CARRIERS):
        raise ValueError("Invalid carrier")
    if "labels" in order and order["labels"] not in ("CRM", "CRM,月结（业务用）", "月结（业务用）"):
        raise ValueError("Invalid order label")
    if "creator_name" in order and (not isinstance(order["creator_name"], str)
            or not order["creator_name"].isprintable() or not order["creator_name"].strip()
            or len(order["creator_name"]) > 128):
        raise ValueError("Invalid creator")
    if "shop_buyer_id" not in order:
        raise ValueError("Missing buyer")
    if "shop_buyer_id" in order:
        buyer = order["shop_buyer_id"]
        if (not isinstance(buyer, str) or not buyer.strip() or len(buyer) > 50
                or not buyer.isprintable() or buyer.startswith("CRM-Q") or re.fullmatch(ORDER_REFERENCE, buyer)):
            raise ValueError("Invalid buyer")
    for field, limit in (("buyer_message", 150), ("receiver_mobile", 24), ("receiver_zip", 6)):
        if field in order and (not isinstance(order[field], str) or not order[field].strip()
                               or not order[field].isprintable() or len(order[field]) > limit):
            raise ValueError("Invalid optional field")
    if "receiver_zip" in order and not re.fullmatch("[0-9]{6}", order["receiver_zip"]):
        raise ValueError("Invalid postal code")
    if set(order) - {"receiver_mobile", "receiver_zip", "buyer_message", "node", "lc_id", "wms_co_id", "shop_buyer_id", "pay", "labels", "creator_name"} != ORDER_FIELDS:
        raise ValueError("Unsupported order fields")
    reference = order["so_id"]
    if (not isinstance(reference, str) or not re.fullmatch(ORDER_REFERENCE, reference)

            or type(order["shop_id"]) is not int or str(order["shop_id"]) not in shops):
        raise ValueError("Unsupported quotation order")
    if order["shop_status"] == "WAIT_SELLER_SEND_GOODS":
        pay = order.get("pay")
        if isinstance(pay, dict) and pay.get("payment") in MANUAL_METHODS:
            validate_manual(pay, order["pay_amount"], order["order_date"])
        elif (not isinstance(pay, dict) or set(pay) != {"payment", "outer_pay_id", "pay_date", "amount",
                                                       "seller_account", "buyer_account"}
                or pay["payment"] != "快速支付" or pay["outer_pay_id"] != reference + "-PAY"
                or pay["pay_date"] != order["order_date"]
                or any(type(v) not in (int, Decimal) or not Decimal(v).is_finite() or v <= 0
                       for v in (order["pay_amount"], pay["amount"]))
                or pay["amount"] != order["pay_amount"]
                or pay["seller_account"] != QUICK_ACCOUNT or pay["buyer_account"] != QUICK_ACCOUNT):
            raise ValueError("Invalid quick payment")
    elif order["shop_status"] != "WAIT_BUYER_PAY" or "pay" in order:
        raise ValueError("Invalid payment status")
    items = order["items"]
    if not isinstance(items, list) or not items or any(
            not isinstance(item, dict) or set(item) != ITEM_FIELDS
            or item["outer_oi_id"] != f"{reference}-{index}"
            for index, item in enumerate(items, 1)):
        raise ValueError("Invalid quotation items")


def validate_cancel(payload, shops):
    rows = json.loads(payload)
    if not isinstance(rows, list) or len(rows) != 1:
        raise ValueError("Expected one order")
    order = rows[0]
    if (not isinstance(order, dict) or set(order) != {"shop_id", "so_id"}
            or type(order["shop_id"]) is not int or str(order["shop_id"]) not in shops
            or not isinstance(order["so_id"], str) or not re.fullmatch(ORDER_REFERENCE, order["so_id"])):
        raise ValueError("Unsupported cancellation")


def main():
    # The SSH key is forced to this script. Probe sends no order content.
    command = os.environ.get("SSH_ORIGINAL_COMMAND")
    method = METHOD
    if command == "probe":
        payload = b"[]"
    elif command == "write":
        payload = sys.stdin.buffer.read(512_001)
        if len(payload) > 512_000:
            raise ValueError("Request too large")
        validate(payload, set(SHOPS.read_text().split()))
        pay = json.loads(payload)[0].get("pay")
        if pay:
            flag = "quick-pay-enabled" if pay["payment"] == "快速支付" else "manual-pay-enabled"
            if not SHOPS.with_name(flag).is_file():
                raise ValueError("Payment disabled")
    elif command == "cancel":
        if not SHOPS.with_name("cancel-enabled").is_file():
            raise ValueError("Cancellation disabled")
        payload = sys.stdin.buffer.read(1025)
        if len(payload) > 1024:
            raise ValueError("Request too large")
        validate_cancel(payload, set(SHOPS.read_text().split()))
        method = CANCEL_METHOD
    else:
        raise ValueError("Unsupported command")
    sys.path.insert(0, str(ROOT))
    os.chdir(ROOT)
    with contextlib.redirect_stdout(io.StringIO()):
        from app.clients.jst_client import JSTClient
        from crm_jst_budget import guard

        client = guard(JSTClient(db=None), write=True)
        response = client._client.post(
            client.OPEN_GATEWAY, params=client._build_common_params(method),
            content=payload, headers={"Content-Type": "application/json"}, timeout=16,
        )
        response.raise_for_status()
        result = response.json()
    code = str(result.get("code", ""))
    if not code.isdecimal():
        raise ValueError("Invalid response code")
    output = {"code": code}
    if command == "probe":
        output["empty_array_rejected"] = code == "140" and "Array item count 0" in str(result.get("msg"))
    print(json.dumps(output))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # Never emit upstream request URLs or response content.
        sys.exit(1)
