"""Read only a configured test order from the official legacy sandbox."""

import asyncio
from decimal import Decimal, InvalidOperation
from hashlib import md5
from http.client import HTTPException
import json
import time
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from app.core.config import settings


_URL = "https://c.jushuitan.com/api/open/query.aspx"
_METHOD = "orders.single.query"
_MAX_BODY = 512 * 1024
_CENT = Decimal("0.01")


class SandboxPaymentUnavailable(Exception):
    pass


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _load_order(order_id: int, shop_id: int, online_order_no: str) -> dict:
    partner_id = settings.jst_legacy_sandbox_partner_id
    partner_key = settings.jst_legacy_sandbox_partner_key.get_secret_value()
    token = settings.jst_legacy_sandbox_token.get_secret_value()
    if not all((partner_id, partner_key, token)):
        raise SandboxPaymentUnavailable
    stamp = str(int(time.time()))
    sign = md5(f"{_METHOD}{partner_id}token{token}ts{stamp}{partner_key}".encode()).hexdigest()
    query = urlencode({
        "method": _METHOD, "partnerid": partner_id, "token": token, "ts": stamp, "sign": sign,
    })
    body = json.dumps({"o_id": order_id, "page_index": 1, "page_size": 10}).encode()
    request = Request(f"{_URL}?{query}", data=body, method="POST", headers={"Content-Type": "application/json"})
    try:
        with build_opener(_NoRedirect()).open(request, timeout=5) as response:
            raw = response.read(_MAX_BODY + 1)
        if len(raw) > _MAX_BODY:
            raise SandboxPaymentUnavailable
        result = json.loads(raw)
        if not isinstance(result, dict) or str(result.get("code")) != "0":
            raise SandboxPaymentUnavailable
        data = result["data"] if isinstance(result.get("data"), dict) else result
        rows = data.get("orders")
        if not isinstance(rows, list):
            raise SandboxPaymentUnavailable
        orders = [
            row for row in rows if isinstance(row, dict)
            and str(row.get("o_id")) == str(order_id)
            and str(row.get("shop_id")) == str(shop_id)
            and row.get("so_id") == online_order_no
        ]
        if len(orders) != 1:
            raise SandboxPaymentUnavailable
        return orders[0]
    except (OSError, ValueError, HTTPException):
        # A urllib error may include the authenticated URL. Do not expose it in logs or responses.
        raise SandboxPaymentUnavailable from None


def _amount(value) -> Decimal:
    try:
        result = Decimal(str(value))
        if not result.is_finite() or result < 0 or result >= Decimal("100000000000000"):
            raise SandboxPaymentUnavailable
        if result.quantize(_CENT) != result:
            raise SandboxPaymentUnavailable
        return result
    except (InvalidOperation, ValueError):
        raise SandboxPaymentUnavailable from None


def confirmed_paid(order: dict, expected_amount: Decimal) -> Decimal:
    if (str(order.get("currency") or "CNY").strip().upper() not in {"CNY", "RMB"}
        or order.get("is_split") is True
        or order.get("status") in {"Cancelled", "SentCancelled", "Delete", "Split"}
        or _amount(order.get("pay_amount")) != expected_amount):
        raise SandboxPaymentUnavailable
    paid = _amount(order.get("paid_amount"))
    payments = order.get("pays")
    if not isinstance(payments, list):
        raise SandboxPaymentUnavailable
    by_id = {}
    for payment in payments:
        if not isinstance(payment, dict):
            raise SandboxPaymentUnavailable
        if payment.get("status") != "Confirmed" or payment.get("is_order_pay") is not True:
            continue
        pay_id = str(payment.get("pay_id") or "").strip()
        amount = _amount(payment.get("amount"))
        previous = by_id.setdefault(pay_id, amount)
        if not pay_id or previous != amount:
            raise SandboxPaymentUnavailable
    if sum(by_id.values(), Decimal(0)) != paid or paid > expected_amount:
        raise SandboxPaymentUnavailable
    return paid


def is_test_order(order_id: int, snapshot: dict) -> bool:
    return (
        order_id == settings.jst_legacy_sandbox_order_id > 0
        and settings.jst_legacy_sandbox_shop_id > 0
        and str(snapshot.get("shop_id")) == str(settings.jst_legacy_sandbox_shop_id)
        and isinstance(snapshot.get("legacy_sandbox_so_id"), str)
        and snapshot["legacy_sandbox_so_id"].startswith("CRMTEST")
    )


async def read_test_payment(order_id: int, snapshot: dict) -> Decimal:
    if not is_test_order(order_id, snapshot):
        raise SandboxPaymentUnavailable
    expected_amount = _amount(snapshot.get("amount"))
    order = await asyncio.to_thread(
        _load_order, order_id, settings.jst_legacy_sandbox_shop_id, snapshot["legacy_sandbox_so_id"],
    )
    return confirmed_paid(order, expected_amount)
