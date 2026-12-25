"""独立 MES 对接传输层（只负责协议、签名和结果解析）。

与聚水潭的 `erp/adapter.py` 分开：不切换 `ERP_PROVIDER`，也不复用聚水潭的
签名/状态口径。接口契约来自 MES 仓库：
- `POST /api/v1/integration/crm/sales-orders`
- `GET  /api/v1/integration/crm/sales-orders/by-number/<order_no>`
- `GET  /api/v1/integration/crm/sales-orders/<order_id>`
- `GET  /api/v1/integration/crm/materials`

鉴权头：`X-Integration-Key`、`X-Timestamp`、`X-Signature`。
签名原文：POST 是 `时间戳.` + 原始 JSON 请求体字节；GET 是 `时间戳.` + 约定
identity（如 `GET:materials`、`GET:<order_no>`）。HMAC-SHA256 后转十六进制。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any
from urllib.parse import quote

import httpx

from app.core.config import settings


class MesError(Exception):
    """MES 对接错误基类。"""


class MesNotConfigured(MesError):
    """MES 地址或密钥未配置；发请求前直接拒绝。"""


class MesResultUnknown(MesError):
    """超时、网络异常或 5xx，不能判断 MES 是否已落单，需要按原幂等键重试。"""


class MesRejected(MesError):
    """MES 明确拒绝或要求人工处理，不应自动重试原报文。"""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        code: str | None = None,
        fields: Any = None,
    ) -> None:
        self.status_code = status_code
        self.code = code
        self.fields = fields
        super().__init__(message)


class MesNotFound(MesRejected):
    """MES 明确查无此单。"""


def sign_mes_request(
    secret: str,
    timestamp: str,
    *,
    body: bytes = b"",
    identity: str | None = None,
) -> str:
    """按 MES `credential()` 的同一规则计算签名。

    POST 传 `body`；GET 不传 `body`，改传 `identity`（MES 约定值）。
    """
    message = f"{timestamp}.".encode("utf-8") + (
        identity.encode("utf-8") if identity is not None else body
    )
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def encode_order_body(payload: dict[str, Any]) -> bytes:
    """固定 JSON 序列化方式，重试时原文必须完全一致。"""
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _error_details(response: httpx.Response, data: Any) -> tuple[str, str, Any]:
    payload = data if isinstance(data, dict) else {}
    code = payload.get("code")
    message = (
        payload.get("message")
        or payload.get("detail")
        or payload.get("error")
        or (response.text or "").strip()
        or f"MES 返回 HTTP {response.status_code}"
    )
    if isinstance(message, (dict, list)):
        message = json.dumps(message, ensure_ascii=False)
    fields = payload.get("fields") or payload.get("extra") or payload.get("details")
    return (str(code) if code else ""), str(message), fields


class MesAdapter:
    """MES 订单池读写适配器。

    参数都可显式传入，方便本地脱离 `.env` 做契约测试；未传时读 Settings。
    """

    def __init__(
        self,
        *,
        base_url: str | None = None,
        integration_key: str | None = None,
        integration_secret: str | None = None,
        timeout: float | None = None,
        transport: httpx.BaseTransport | httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = (
            (settings.mes_base_url if base_url is None else base_url) or ""
        ).strip().rstrip("/")
        self.integration_key = (
            settings.mes_integration_key if integration_key is None else integration_key
        ) or ""
        self.integration_key = self.integration_key.strip()
        secret = (
            settings.mes_integration_secret.get_secret_value()
            if integration_secret is None
            else integration_secret
        )
        self._integration_secret = (secret or "").strip()
        self.timeout = float(settings.mes_timeout_seconds if timeout is None else timeout)
        self._transport = transport

    @property
    def missing_config(self) -> list[str]:
        missing: list[str] = []
        if not self.base_url:
            missing.append("MES_BASE_URL")
        if not self.integration_key:
            missing.append("MES_INTEGRATION_KEY")
        if not self._integration_secret:
            missing.append("MES_INTEGRATION_SECRET")
        return missing

    def _ensure_configured(self) -> None:
        missing = self.missing_config
        if missing:
            raise MesNotConfigured(
                f"MES 未配置：缺少 {'、'.join(missing)}，未发送任何请求"
            )

    def _signed_headers(
        self,
        *,
        body: bytes = b"",
        identity: str | None = None,
        timestamp: str | None = None,
    ) -> dict[str, str]:
        self._ensure_configured()
        stamp = timestamp or str(int(time.time()))
        headers = {
            "X-Integration-Key": self.integration_key,
            "X-Timestamp": stamp,
            "X-Signature": sign_mes_request(
                self._integration_secret,
                stamp,
                body=body,
                identity=identity,
            ),
        }
        if identity is None:
            headers["Content-Type"] = "application/json; charset=utf-8"
        return headers

    async def _request(
        self,
        method: str,
        path: str,
        *,
        body: bytes = b"",
        identity: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> httpx.Response:
        self._ensure_configured()
        headers = self._signed_headers(body=body, identity=identity)
        url = f"{self.base_url}{path}"
        client_kwargs: dict[str, Any] = {"timeout": self.timeout}
        if self._transport is not None:
            client_kwargs["transport"] = self._transport
        try:
            async with httpx.AsyncClient(**client_kwargs) as client:
                return await client.request(
                    method,
                    url,
                    content=body if body else None,
                    params=params,
                    headers=headers,
                )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise MesResultUnknown(f"MES 请求超时或网络异常，结果未知：{exc}") from exc

    @staticmethod
    def _response_json(response: httpx.Response) -> Any:
        if not response.content:
            return {}
        try:
            return response.json()
        except ValueError:
            return None

    @staticmethod
    def _raise_for_response(response: httpx.Response, data: Any) -> None:
        code, message, fields = _error_details(response, data)
        if response.status_code == 404:
            raise MesNotFound(
                message,
                status_code=response.status_code,
                code=code or "NOT_FOUND",
                fields=fields,
            )
        if 400 <= response.status_code < 500 and response.status_code != 429:
            error_code = code
            if not error_code:
                error_code = "UNAUTHENTICATED" if response.status_code in (401, 403) else "REJECTED"
            raise MesRejected(
                message,
                status_code=response.status_code,
                code=error_code,
                fields=fields,
            )
        raise MesResultUnknown(
            f"MES 返回 HTTP {response.status_code}（无法确认是否已处理）：{message}"
        )

    async def push_sales_order(
        self,
        payload: dict[str, Any],
        *,
        raw_body: bytes | None = None,
    ) -> dict[str, Any]:
        """推送一张 CRM 订单到 MES 统一订单池。

        返回 `mes_order_id`、`document_no`、`state`、`replayed`。
        MES 明确拒绝会抛 `MesRejected`；超时/5xx 抛 `MesResultUnknown`，
        调用方必须用同一 `idempotency_key` 原样重试。

        `raw_body` 是审批通过时冻结的原始 JSON 字节；传入时发送与签名
        都只用这一份字节，保证重试不改写正文。未传时按当前报文重新编码。
        """
        body = raw_body if raw_body is not None else encode_order_body(payload)
        response = await self._request(
            "POST",
            "/api/v1/integration/crm/sales-orders",
            body=body,
        )
        data = self._response_json(response)
        if response.status_code not in (200, 201):
            self._raise_for_response(response, data)
        if not isinstance(data, dict):
            raise MesResultUnknown("MES 返回了无法解析的响应，无法确认订单是否已落单")
        mes_order_id = str(data.get("mes_order_id") or "").strip()
        if not mes_order_id:
            raise MesResultUnknown("MES 响应缺少 mes_order_id，无法确认订单是否已落单")
        return {
            "mes_order_id": mes_order_id,
            "document_no": str(data.get("document_no") or ""),
            "state": str(data.get("state") or ""),
            "replayed": bool(data.get("replayed")),
        }

    async def get_sales_order(
        self,
        *,
        order_no: str | None = None,
        order_id: str | None = None,
    ) -> dict[str, Any]:
        """按 CRM 订单号或 MES 订单标识查单。"""
        order_no = (order_no or "").strip()
        order_id = (order_id or "").strip()
        if bool(order_no) == bool(order_id):
            raise ValueError("order_no 和 order_id 必须且只能传一个")
        identity = f"GET:{order_no or order_id}"
        path = (
            f"/api/v1/integration/crm/sales-orders/by-number/{quote(order_no, safe='')}"
            if order_no
            else f"/api/v1/integration/crm/sales-orders/{quote(order_id, safe='')}"
        )
        response = await self._request("GET", path, identity=identity)
        data = self._response_json(response)
        if response.status_code != 200:
            self._raise_for_response(response, data)
        if not isinstance(data, dict):
            raise MesResultUnknown("MES 查单响应无法解析")
        return data

    async def fetch_materials(
        self,
        *,
        page: int = 1,
        page_size: int = 100,
        published_after: str | None = None,
    ) -> dict[str, Any]:
        """只读查询 MES 已发布成品物料（用于后续物料编码核对）。"""
        params: dict[str, Any] = {"page": page, "page_size": page_size}
        if published_after:
            params["published_after"] = published_after
        response = await self._request(
            "GET",
            "/api/v1/integration/crm/materials",
            identity="GET:materials",
            params=params,
        )
        data = self._response_json(response)
        if response.status_code != 200:
            self._raise_for_response(response, data)
        if not isinstance(data, dict):
            raise MesResultUnknown("MES 物料响应无法解析")
        return data