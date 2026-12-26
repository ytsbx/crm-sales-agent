"""大列表传输压缩和慢查询定位。只记录路由模板，不记录实参和响应。"""
import logging
from time import perf_counter

from starlette.datastructures import Headers, QueryParams
from starlette.middleware.gzip import GZipMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

log = logging.getLogger("crm.performance")

# 只压缩确定为 JSON 的业务列表。认证、下载和流式响应保持原样。
_LISTS = (
    "/pricing/sku-options", "/skus/overview", "/sales-planning/overview",
    "/customer-product-sales", "/customer-transaction-prices", "/shipments/daily-board",
    "/dashboard/team", "/dashboard/stale-customers", "/orders/insights/purchases",
    "/customers", "/orders/jst", "/custom-inquiries", "/leads", "/quotes", "/dictionaries",
)


class ReadPerformanceMiddleware:
    def __init__(self, app: ASGIApp, prefix: str):
        self.app = app
        self.prefix = prefix.rstrip("/") + "/"
        self.paths = {prefix.rstrip("/") + path for path in _LISTS}
        self.compressed = GZipMiddleware(app, minimum_size=8192, compresslevel=1)

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if (scope["type"] != "http" or scope["method"] != "GET"
                or not scope["path"].startswith(self.prefix)):
            return await self.app(scope, receive, send)
        start = perf_counter()

        async def measured_send(message: Message):
            # 计至响应头发出，排除用户下载和长连接占用的时间。
            if message["type"] == "http.response.start":
                elapsed = perf_counter() - start
                route = getattr(scope.get("route"), "path", None)
                if elapsed >= 1 and route:
                    log.warning("slow_read route=%s status=%d elapsed_ms=%.0f",
                                route, message["status"], elapsed * 1000)
            await send(message)

        app = self.app
        path = scope["path"]
        if path in self.paths and not (
            path.endswith("/skus/overview") and
            QueryParams(scope.get("query_string", b"")).get("export_xlsx", "").lower() in ("true", "1", "yes", "y", "on", "t")
        ):
            # 只在浏览器明确接受 gzip 时启用，不能把 gzip;q=0 当作允许。
            accepted = Headers(scope=scope).get("accept-encoding", "")
            if "gzip" in {item.strip() for item in accepted.split(",")}:
                app = self.compressed
        return await app(scope, receive, measured_send)
