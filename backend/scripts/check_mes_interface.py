#!/usr/bin/env python3
"""CRM ↔ MES 传输层本地验收（只连本机桩服务，不访问线上 MES/CRM）。

用途：验证签名、请求路径、幂等重放、409 拒绝、404 查无此单、超时/未配置
保护等协议层行为。真实 MES 联调时只需把 MES_BASE_URL/KEY/SECRET 配到环境
变量并调用同一个 MesAdapter。
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from app.modules.erp.mes_adapter import (  # noqa: E402
    MesAdapter,
    MesNotFound,
    MesNotConfigured,
    MesRejected,
    MesResultUnknown,
)

KEY = "local-crm-key"
SECRET = "local-crm-secret"
SAMPLE_ORDER = {
    "order_no": "Q202612250001",
    "order_version": 1,
    "idempotency_key": "Q202612250001#1",
    "order_date": "2026-12-25T10:00:00+08:00",
    "currency": "CNY",
    "payment_terms": "月结30天",
    "remark": "本地接口验收",
    "customer": {"crm_customer_id": 7, "name": "鑫瑞贸易", "tax_no": ""},
    "lines": [
        {
            "crm_line_id": 11,
            "line_no": 1,
            "sku_code": "SKU0010101",
            "sku_name": "测试成品",
            "unit": "件",
            "qty": "10.0000",
            "unit_price": "59.500000",
            "tax_rate": "0.130000",
            "price_mode": "TAX_INCLUSIVE",
            "promised_date": "2026-12-31",
        }
    ],
}


class StubState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.requests: list[dict[str, Any]] = []
        self.pushed: dict[str, str] = {}
        self.mes_orders: dict[str, dict[str, Any]] = {}


STATE = StubState()


def _verify_signature(handler: BaseHTTPRequestHandler, signed: bytes) -> bool:
    if handler.headers.get("X-Integration-Key") != KEY:
        return False
    stamp = handler.headers.get("X-Timestamp", "")
    if not stamp.isdigit() or len(stamp) > 12:
        return False
    if abs(int(time.time()) - int(stamp)) > 300:
        return False
    expected = hmac.new(
        SECRET.encode("utf-8"),
        f"{stamp}.".encode("utf-8") + signed,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, handler.headers.get("X-Signature", ""))


class StubHandler(BaseHTTPRequestHandler):
    server_version = "MesLocalStub/1.0"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def _send(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _record(self, signed: bytes) -> bool:
        ok = _verify_signature(self, signed)
        with STATE.lock:
            STATE.requests.append(
                {
                    "method": self.command,
                    "path": self.path,
                    "auth_ok": ok,
                }
            )
        return ok

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        if self.path != "/api/v1/integration/crm/sales-orders":
            self._record(b"")
            self._send(404, {"code": "NOT_FOUND", "detail": "路径不存在"})
            return
        if not self._record(body):
            self._send(401, {"code": "UNAUTHENTICATED", "detail": "签名或时间错误"})
            return
        try:
            payload = json.loads(body.decode("utf-8"))
        except ValueError:
            self._send(400, {"code": "VALIDATION_ERROR", "message": "不是合法 JSON"})
            return
        order_no = str(payload.get("order_no") or "")
        if order_no == "Q-MES-CONFLICT":
            self._send(
                409,
                {"code": "IDEMPOTENCY_CONFLICT", "message": "同一订单号内容已变化"},
            )
            return
        if order_no == "Q-MES-ERROR":
            self._send(502, {"code": "UPSTREAM_ERROR", "message": "模拟上游异常"})
            return
        if order_no == "Q-MES-TIMEOUT":
            # 模拟服务端已收到但响应慢到客户端超时，结果未知。
            time.sleep(1.2)
            self._send(201, {"mes_order_id": "mes-timeout", "state": "RECEIVED"})
            return
        if order_no in STATE.pushed:
            self._send(
                200,
                {
                    "mes_order_id": STATE.pushed[order_no],
                    "document_no": f"MES-{order_no}",
                    "state": "RECEIVED",
                    "replayed": True,
                },
            )
            return
        mes_id = f"mes-{len(STATE.pushed) + 1:04d}"
        STATE.pushed[order_no] = mes_id
        STATE.mes_orders[mes_id] = {
            "mes_order_id": mes_id,
            "document_no": f"MES-{order_no}",
            "state": "RECEIVED",
            "order_no": order_no,
            "lines": payload.get("lines", []),
        }
        self._send(
            201,
            {
                "mes_order_id": mes_id,
                "document_no": f"MES-{order_no}",
                "state": "RECEIVED",
                "replayed": False,
            },
        )

    def do_GET(self) -> None:  # noqa: N802
        path, _, query = self.path.partition("?")
        if path == "/api/v1/integration/crm/materials":
            if not self._record(b"GET:materials"):
                self._send(401, {"code": "UNAUTHENTICATED", "detail": "签名错误"})
                return
            page = 1
            page_size = 100
            for item in query.split("&"):
                if item.startswith("page="):
                    page = int(item.split("=", 1)[1] or 1)
                if item.startswith("page_size="):
                    page_size = int(item.split("=", 1)[1] or 100)
            self._send(
                200,
                {
                    "items": [
                        {
                            "code": "SKU0010101",
                            "name": "测试成品",
                            "specification": "",
                            "color": "",
                            "base_unit": "件",
                            "active": True,
                            "state": "PUBLISHED",
                            "configuration_version": 1,
                            "published_at": "2026-12-20T08:00:00+08:00",
                        }
                    ],
                    "total": 1,
                    "page": page,
                    "page_size": page_size,
                },
            )
            return
        prefix_number = "/api/v1/integration/crm/sales-orders/by-number/"
        prefix_id = "/api/v1/integration/crm/sales-orders/"
        if path.startswith(prefix_number):
            order_no = path[len(prefix_number) :]
            if not self._record(f"GET:{order_no}".encode("utf-8")):
                self._send(401, {"code": "UNAUTHENTICATED", "detail": "签名错误"})
                return
            if order_no == "Q-MES-404":
                self._send(404, {"code": "NOT_FOUND", "detail": "未找到该订单"})
                return
            for order in STATE.mes_orders.values():
                if order["order_no"] == order_no:
                    self._send(200, order)
                    return
            self._send(404, {"code": "NOT_FOUND", "detail": "未找到该订单"})
            return
        if path.startswith(prefix_id) and path != "/api/v1/integration/crm/sales-orders":
            order_id = path[len(prefix_id) :]
            if not self._record(f"GET:{order_id}".encode("utf-8")):
                self._send(401, {"code": "UNAUTHENTICATED", "detail": "签名错误"})
                return
            order = STATE.mes_orders.get(order_id)
            if not order:
                self._send(404, {"code": "NOT_FOUND", "detail": "未找到该订单"})
                return
            self._send(200, order)
            return
        self._record(b"")
        self._send(404, {"code": "NOT_FOUND", "detail": "路径不存在"})


async def run_checks(adapter: MesAdapter) -> None:
    steps: list[str] = []

    pushed = await adapter.push_sales_order(SAMPLE_ORDER)
    assert pushed["state"] == "RECEIVED" and pushed["replayed"] is False
    steps.append("首次推单：携带签名、返回 201 并解析出 MES 订单号")

    replay = await adapter.push_sales_order(SAMPLE_ORDER)
    assert replay["mes_order_id"] == pushed["mes_order_id"]
    assert replay["replayed"] is True
    steps.append("重复推同一单：识别为重放（replayed=true），不产生重复订单")

    by_number = await adapter.get_sales_order(order_no=SAMPLE_ORDER["order_no"])
    assert by_number["mes_order_id"] == pushed["mes_order_id"]
    assert by_number["lines"][0]["sku_code"] == "SKU0010101"
    steps.append("按 CRM 订单号查单：GET 身份签名正确，返回订单与行信息")

    by_id = await adapter.get_sales_order(order_id=pushed["mes_order_id"])
    assert by_id["order_no"] == SAMPLE_ORDER["order_no"]
    steps.append("按 MES 订单 ID 查单：正常返回")

    materials = await adapter.fetch_materials(
        page=2, page_size=50, published_after="2026-12-01T00:00:00+08:00"
    )
    assert materials["total"] == 1
    assert materials["page"] == 2 and materials["page_size"] == 50
    steps.append("物料只读查询：GET:materials 签名与分页参数正确")

    try:
        await adapter.push_sales_order(
            {**SAMPLE_ORDER, "order_no": "Q-MES-CONFLICT", "idempotency_key": "Q-MES-CONFLICT#1"}
        )
    except MesRejected as exc:
        assert exc.code == "IDEMPOTENCY_CONFLICT" and exc.status_code == 409
    else:
        raise AssertionError("409 应抛 MesRejected")
    steps.append("MES 409 幂等冲突：明确拒绝并保留错误码")

    try:
        await adapter.get_sales_order(order_no="Q-MES-404")
    except MesNotFound:
        pass
    else:
        raise AssertionError("404 应抛 MesNotFound")
    steps.append("MES 404：识别为查无此单")

    try:
        await adapter.push_sales_order(
            {**SAMPLE_ORDER, "order_no": "Q-MES-ERROR", "idempotency_key": "Q-MES-ERROR#1"}
        )
    except MesResultUnknown:
        pass
    else:
        raise AssertionError("502 应抛 MesResultUnknown")
    steps.append("MES 502：标为结果未知，不能当成已成功/已拒绝")

    timeout_adapter = MesAdapter(
        base_url=adapter.base_url,
        integration_key=KEY,
        integration_secret=SECRET,
        timeout=0.2,
    )
    try:
        await timeout_adapter.push_sales_order(
            {
                **SAMPLE_ORDER,
                "order_no": "Q-MES-TIMEOUT",
                "idempotency_key": "Q-MES-TIMEOUT#1",
            }
        )
    except MesResultUnknown:
        pass
    else:
        raise AssertionError("超时应抛 MesResultUnknown")
    steps.append("请求超时：标为结果未知，保留按幂等键回查/重试的空间")

    before = len(STATE.requests)
    blank = MesAdapter(
        base_url="",
        integration_key="",
        integration_secret="",
    )
    try:
        await blank.push_sales_order(SAMPLE_ORDER)
    except MesNotConfigured:
        pass
    else:
        raise AssertionError("未配置应直接拒绝")
    assert len(STATE.requests) == before
    steps.append("未配置 MES：发请求前直接拒绝，不产生外发请求")

    with STATE.lock:
        requests = list(STATE.requests)
    failing_auth = [item for item in requests if not item["auth_ok"]]
    assert not failing_auth, failing_auth
    steps.append(f"桩服务共收到 {len(requests)} 次请求，签名全部校验通过")

    print("本地 MES 接口验收结果：")
    for index, step in enumerate(steps, 1):
        print(f"  {index}. [通过] {step}")
    print(f"合计 {len(steps)} 项全部通过（仅本机桩服务，未访问线上环境）。")


def main() -> int:
    server = ThreadingHTTPServer(("127.0.0.1", 0), StubHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    adapter = MesAdapter(
        base_url=f"http://127.0.0.1:{port}",
        integration_key=KEY,
        integration_secret=SECRET,
        timeout=3,
    )
    try:
        asyncio.run(run_checks(adapter))
    finally:
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())