"""FastAPI 入口。"""

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

from app.core.auth_host_guard import auth_callback_host_guard
from app.core.config import settings
from app.core.errors import register_exception_handlers
from app.core.jsonio import DecimalJSONResponse
from app.core.read_performance import ReadPerformanceMiddleware
from app.core.response import ok
from app.modules.approval.router import router as approval_router
from app.modules.approval.rules_router import router as approval_rules_router
from app.modules.analytics.router import live_router as analytics_router
from app.modules.analytics.planning_router import router as sales_planning_router
from app.modules.agent.router import router as agent_router
from app.modules.oa.approval_read_router import router as oa_approval_read_router
from app.modules.oa.archive_access import configure_archive_access, router as oa_archive_router
from app.modules.oa.employee_view import router as oa_employee_router
from app.modules.oa.metric_router import router as oa_metrics_router
from app.modules.oa.tasks import router as oa_tasks_router
from app.modules.auth.router import router as auth_router
from app.modules.cases.router import router as cases_router
from app.modules.audit_router import router as audit_router
from app.modules.bizdoc.router import router as bizdoc_router
from app.modules.dingtalk.router import router as dingtalk_router
from app.modules.contract.router import router as contract_router
from app.modules.contract.support import router as contract_customer_router
from app.modules.product_insight.router import router as product_insight_router
from app.modules.customer.router import router as customer_router
from app.modules.customer.contacts_router import router as contacts_router
from app.modules.customer.io_router import router as customer_io_router
from app.modules.customer.tags_router import router as customer_tags_router
from app.modules.erp.router import router as erp_router
from app.modules.followup.router import router as followup_router
from app.modules.oa.product_code import router as product_code_router
from app.modules.inquiry.router import router as inquiry_router
from app.modules.file.router import router as file_router
from app.modules.lead.router import router as lead_router
from app.modules.lead.io_router import router as lead_io_router
from app.modules.library.router import router as library_router
from app.modules.order.router import jst_router as order_router
from app.modules.shipment.router import router as shipment_router
from app.modules.notification.router import router as notification_router
from app.modules.payment.router import jst_router as payment_router
from app.modules.pricing.logistics_router import router as logistics_router
from app.modules.pricing.router import router as pricing_router
from app.modules.product.router import router as product_router
from app.modules.product.io_router import router as product_io_router
from app.modules.satisfaction.router import router as satisfaction_router
from app.modules.public_pool.router import router as public_pool_router
from app.modules.quote.router import router as quote_router
from app.modules.recycle.router import router as recycle_router
from app.modules.sample.router import router as sample_router
from app.modules.sample.dingtalk import router as sample_dingtalk_router
from app.modules.task.router import router as task_router
from app.modules.timeline.router import router as timeline_router
from app.modules.user.router import router as user_router
from app.modules.company.router import router as company_router
from app.modules.settings.router import router as settings_router
from app.modules.search.router import router as search_router
from app.modules.wecom.router import router as wecom_router

# 应用日志（含 crm.scheduler 的 INFO）：uvicorn 只配它自己的 logger，
# 不加这个，应用侧 INFO 日志（如"定时任务已启动"）会静默丢弃
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)


# HTTP 请求日志可能带钉钉 access_token 查询参数，不记录完整请求 URL。
logging.getLogger('httpx').setLevel(logging.WARNING)
logging.getLogger('httpcore').setLevel(logging.WARNING)


class DingTalkAuthorizationAccessLog(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) == 5 and isinstance(args[2], str):
            path = args[2].partition('?')[0]
            if path in {
                f'{settings.api_prefix}/auth/dingtalk/callback',
                f'{settings.api_prefix}/auth/dingtalk/oa-authorize',
                f'{settings.api_prefix}/oa/approval-read/callback',
            }:
                record.args = (*args[:2], path, *args[3:])
        return True


logging.getLogger('uvicorn.access').addFilter(DingTalkAuthorizationAccessLog())


@asynccontextmanager
async def lifespan(app: FastAPI):
    configure_archive_access(app, settings)
    # 调度器要等事件循环就绪（AsyncIOScheduler 挂在应用自己的 loop 上）
    from app.core.scheduler import start_scheduler, stop_scheduler
    from app.modules.erp.adapter import reset_adapters
    from app.modules.wecom.client import reset_client
    try:
        from app.modules.analytics import performance_snapshot
        start_scheduler()
        performance_snapshot.start()
        try:
            yield
        finally:
            await performance_snapshot.stop()
    finally:
        try:
            stop_scheduler()
        finally:
            try:
                await reset_adapters()
            finally:
                await reset_client()


app = FastAPI(
    lifespan=lifespan,
    title=f"{settings.app_name} API",
    version="1.1.0",
    docs_url="/docs" if settings.debug else None,
    redoc_url=None,
    # float→Decimal 专项批1：金额按 Decimal 原值渲染精确 JSON 数字，
    # 不再走默认编码器的 Decimal→float（大额会差一分）。见 core/jsonio。
    default_response_class=DecimalJSONResponse,
)

# B24-01：allow_credentials=True 时来源不能用 *（CORS 规范禁止，浏览器也会拒）。
# 配了 * 属于误配：忽略它并告警，提示配置明确来源，避免"看似放开实则全拒"。
_cors_origins = settings.cors_origin_list
if "*" in _cors_origins:
    logging.getLogger(__name__).warning(
        "CORS 配置含 * 且启用 allow_credentials，不符合规范；已忽略 *，请配置明确来源"
    )
    _cors_origins = [o for o in _cors_origins if o != "*"]

# B11-11：钉钉扫码登录的回调地址用请求 Host 拼，应用层按白名单再守一道
# （名单为空 = 不启用，见 core/auth_host_guard）。放在 CORS 之前注册，
# 让 CORS 成为外层：被拦下的 400 也带上跨域头。
app.add_middleware(ReadPerformanceMiddleware, prefix=settings.api_prefix)
app.middleware("http")(auth_callback_host_guard)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.middleware("http")
async def protect_approval_read_responses(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith((f"{settings.api_prefix}/oa/approval-read/", f"{settings.api_prefix}/oa/employee/")):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
    return response


register_exception_handlers(app)

app.include_router(oa_tasks_router)
app.include_router(oa_employee_router, prefix=settings.api_prefix)
app.include_router(oa_metrics_router)
app.include_router(oa_archive_router)
app.include_router(oa_approval_read_router, prefix=settings.api_prefix)
app.include_router(auth_router, prefix=settings.api_prefix)
# 注意顺序：/customers/export 必须注册在 /customers/{id} 之前，
# 否则会被动态路由抢先匹配（这个坑在 /products/for-pricing 上踩过一次）
app.include_router(customer_io_router, prefix=settings.api_prefix)
# 同理：/tags、/customers/deduplicate、/customers/merge、/customers/batch-* 也要在
# /customers/{customer_id} 之前注册，否则会被动态路由抢先匹配
app.include_router(customer_tags_router, prefix=settings.api_prefix)
# /contacts/deduplicate、/contacts/{id}/wecom、/contacts/{id}/followups 同样要在
# /contacts/{contact_id} 之前注册，否则会被当成 id 解析
app.include_router(contacts_router, prefix=settings.api_prefix)
app.include_router(customer_router, prefix=settings.api_prefix)
# /products/export、/skus/export 同样要排在
# /products/{product_id}、/skus/{sku_id} 之前
app.include_router(product_io_router, prefix=settings.api_prefix)
app.include_router(product_router, prefix=settings.api_prefix)
app.include_router(public_pool_router, prefix=settings.api_prefix)
app.include_router(satisfaction_router, prefix=settings.api_prefix)
app.include_router(user_router, prefix=settings.api_prefix)
# /leads/export 必须在 /leads/{lead_id} 之前
app.include_router(lead_io_router, prefix=settings.api_prefix)
app.include_router(lead_router, prefix=settings.api_prefix)
app.include_router(followup_router, prefix=settings.api_prefix)
app.include_router(product_code_router, prefix=settings.api_prefix)
app.include_router(inquiry_router, prefix=settings.api_prefix)
app.include_router(task_router, prefix=settings.api_prefix)
app.include_router(timeline_router, prefix=settings.api_prefix)
app.include_router(pricing_router, prefix=settings.api_prefix)
# 注意顺序：/logistics/rates 等静态路径必须在 /logistics/quotes/{id} 之前注册，
# 否则会被动态路由抢先匹配（这个坑在 /customers/export 上踩过两次）
app.include_router(logistics_router, prefix=settings.api_prefix)
app.include_router(quote_router, prefix=settings.api_prefix)
if settings.costing_enabled:
    from app.modules.quote.costing_router import router as costing_router
    app.include_router(costing_router, prefix=settings.api_prefix)
# 回收站：跨模块的"看被删的 + 捡回来"。前缀独立（/recycle-bin），
# 不会和任何 /xxx/{id} 动态路由抢匹配。
app.include_router(recycle_router, prefix=settings.api_prefix)
app.include_router(sample_router, prefix=settings.api_prefix)
app.include_router(sample_dingtalk_router, prefix=settings.api_prefix)
app.include_router(approval_router, prefix=settings.api_prefix)
app.include_router(approval_rules_router, prefix=settings.api_prefix)  # 规则接口自带静态/动态顺序，见 rules_router 模块注释


app.include_router(order_router, prefix=settings.api_prefix)
app.include_router(shipment_router, prefix=settings.api_prefix)
app.include_router(payment_router, prefix=settings.api_prefix)
app.include_router(analytics_router, prefix=settings.api_prefix)
app.include_router(sales_planning_router, prefix=f"{settings.api_prefix}/sales-planning")
app.include_router(notification_router, prefix=settings.api_prefix)
app.include_router(audit_router, prefix=settings.api_prefix)
app.include_router(file_router, prefix=settings.api_prefix)
app.include_router(settings_router, prefix=settings.api_prefix)
app.include_router(company_router, prefix=settings.api_prefix)
app.include_router(search_router, prefix=settings.api_prefix)
app.include_router(agent_router, prefix=settings.api_prefix)
app.include_router(wecom_router, prefix=settings.api_prefix)
app.include_router(erp_router, prefix=settings.api_prefix)
app.include_router(contract_customer_router, prefix=settings.api_prefix)
app.include_router(contract_router, prefix=settings.api_prefix)
app.include_router(library_router, prefix=settings.api_prefix)
app.include_router(bizdoc_router, prefix=settings.api_prefix)
app.include_router(dingtalk_router, prefix=settings.api_prefix)
app.include_router(cases_router, prefix=settings.api_prefix)
app.include_router(product_insight_router, prefix=settings.api_prefix)


@app.get("/health", tags=["System"])
async def health() -> dict:
    """无鉴权探活端点（监控/负载均衡用）。

    附带数据库连通性检查：进程活着但数据库连不上必须能被监控区分出来，
    否则"后端还在跑但业务全挂"这种状态不会被告警。
    """
    from sqlalchemy import text

    from app.core.database import SessionLocal

    db_ok = True
    try:
        async with SessionLocal() as session:
            # B24-02：显式超时，慢 DB 不拖住探活
            await asyncio.wait_for(session.execute(text("SELECT 1")), timeout=5)
    except Exception:
        db_ok = False
        # B24-02：留日志，运维能看到 DB 故障原因
        logging.getLogger(__name__).warning("health 数据库检查失败", exc_info=True)
    return ok(
        {
            "status": "up" if db_ok else "degraded",
            "app": settings.app_name,
            "database": "ok" if db_ok else "error",
        }
    )
