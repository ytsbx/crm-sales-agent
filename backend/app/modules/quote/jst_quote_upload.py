"""Send a single validated CRM quote order through the legacy JST gateway."""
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
ORDER_FIELDS = {
    "so_id", "shop_id", "order_date", "shop_modified", "shop_status", "shop_buyer_id",
    "receiver_name", "receiver_phone", "receiver_state", "receiver_city",
    "receiver_district", "receiver_address", "remark", "freight", "pay_amount", "items",
}
ITEM_FIELDS = {"sku_id", "qty", "price", "amount", "base_price", "shop_sku_id", "name", "outer_oi_id"}


def validate(payload, shops):
    orders = json.loads(payload)
    if not isinstance(orders, list) or len(orders) != 1 or not isinstance(orders[0], dict):
        raise ValueError("Exactly one quote order is required")
    order = orders[0]
    if "node" in order and (not isinstance(order["node"], str)
                            or not order["node"].startswith("CRM报价 ") or len(order["node"]) > 256):
        raise ValueError("Invalid tax note")
    if set(order) - {"node"} != ORDER_FIELDS:
        raise ValueError("Unsupported order fields")
    reference = order["so_id"]
    if (not isinstance(reference, str) or not re.fullmatch(r"CRM-Q[1-9][0-9]{0,17}-V[1-9][0-9]{0,17}", reference)
            or order["shop_buyer_id"] != reference or order["shop_status"] != "WAIT_BUYER_PAY"
            or type(order["shop_id"]) is not int or str(order["shop_id"]) not in shops):
        raise ValueError("Unsupported quotation order")
    items = order["items"]
    if not isinstance(items, list) or not items or any(
            not isinstance(item, dict) or set(item) != ITEM_FIELDS
            or item["outer_oi_id"] != f"{reference}-{index}"
            for index, item in enumerate(items, 1)):
        raise ValueError("Invalid quotation items")


def main():
    # The SSH key is forced to this script. Probe sends no order content.
    command = os.environ.get("SSH_ORIGINAL_COMMAND")
    if command == "probe":
        payload = b"[]"
    elif command == "write":
        payload = sys.stdin.buffer.read(512_001)
        if len(payload) > 512_000:
            raise ValueError("Request too large")
        validate(payload, set(SHOPS.read_text().split()))
    else:
        raise ValueError("Unsupported command")
    sys.path.insert(0, str(ROOT))
    os.chdir(ROOT)
    with contextlib.redirect_stdout(io.StringIO()):
        from app.clients.jst_client import JSTClient

        client = JSTClient(db=None)
        response = client._client.post(
            client.OPEN_GATEWAY, params=client._build_common_params(METHOD),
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
