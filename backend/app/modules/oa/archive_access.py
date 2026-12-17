"""OA 归档读取，凭据、授权范围和 CRM 数据权限均须通过。"""
from dataclasses import dataclass
from hmac import compare_digest
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, PositiveInt, SecretStr, TypeAdapter, ValidationError, model_validator
from sqlalchemy import select

from app.core.deps import CurrentUser
from app.core.draft_visibility import draft_scope
from app.core.errors import AppError
from app.modules.quote.model import Quote, QuoteVersion
from app.modules.quote.service import get_visible_quote
from app.modules.user.model import User
from app.modules.user.service import get_user_roles_and_permissions, resolve_data_scope

from .handoff_models import Comparison, Fulfillment
from .metric_router import MetricAccess, MetricQuery, metric_access, request_ref
from .result_archive import key_for, latest, stream_key
from .sales_metric import Ref, SalesMetric

router = APIRouter()


@dataclass(frozen=True)
class Grant:
    token: SecretStr
    tenant: str
    metrics: MetricQuery | None = None
    orders: frozenset[str] = frozenset()
    quotes: frozenset[tuple[str, int, int, str]] = frozenset()
    quote_reader_id: int | None = None
    metric_reader_id: int | None = None
    order_reader_id: int | None = None
    recheck_crm: bool = False


class ArchiveScope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    metrics: MetricQuery | None = None
    metric_reader_id: PositiveInt | None = None
    orders: frozenset[Ref] = frozenset()
    order_reader_id: PositiveInt | None = None
    quotes: frozenset[tuple[Ref, int, int, Literal["display", "ai"]]] = frozenset()
    quote_reader_id: PositiveInt | None = None

    @model_validator(mode="after")
    def validate_scope(self):
        if not (self.metrics or self.orders or self.quotes):
            raise ValueError("至少配置一种归档读取范围")
        for enabled, reader in ((self.metrics, self.metric_reader_id),
                                (self.orders, self.order_reader_id),
                                (self.quotes, self.quote_reader_id)):
            if bool(enabled) != bool(reader):
                raise ValueError("读取范围与 CRM 人员必须成对配置")
        if self.metrics and (self.metrics.entity_ref != "company"
                             or self.metrics.rule_version != 1
                             or self.metrics.period_start >= self.metrics.period_end):
            raise ValueError("一期仅开放有效期间的公司销售净额规则 1")
        if any(not x.isascii() or not x.isdecimal() or not 0 < int(x) <= 2**63 - 1
               or str(int(x)) != x for x in self.orders):
            raise ValueError("履约范围须使用聚水潭订单内部单号")
        if any(not 0 < base < current <= 9007199254740991
               for _, base, current, _ in self.quotes):
            raise ValueError("报价版本范围不合法")
        return self


def configured_grant(settings):
    if not settings.oa_archive_enabled:
        return None
    secret = settings.oa_archive_token.get_secret_value()
    existing = {
        settings.oa_task_token.get_secret_value(), settings.oa_task_lookup_token.get_secret_value(),
        settings.oa_sso_service_token.get_secret_value(), settings.oa_oidc_client_secret.get_secret_value(),
        settings.oa_approval_evidence_token.get_secret_value(), settings.oa_integration_secret,
        settings.oa_legacy_integration_secret, settings.jwt_secret,
    }
    if len(secret) < 32 or not secret.isascii() or not secret.isprintable() or any(
            c.isspace() for c in secret) or secret in existing:
        raise RuntimeError("OA 归档须使用独立的随机服务令牌")
    try:
        tenant = TypeAdapter(SalesMetric.model_fields["tenant_id"].rebuild_annotation()).validate_python(
            settings.oa_tenant_id)
        scope = ArchiveScope.model_validate(settings.oa_archive_scope)
    except ValidationError:
        raise RuntimeError("OA 归档企业或授权范围配置无效") from None
    return Grant(token=settings.oa_archive_token, tenant=tenant, metrics=scope.metrics,
                 orders=scope.orders, quotes=scope.quotes, quote_reader_id=scope.quote_reader_id,
                 metric_reader_id=scope.metric_reader_id, order_reader_id=scope.order_reader_id,
                 recheck_crm=True)


def configure_archive_access(app, settings):
    grant = configured_grant(settings)
    if grant:
        from app.core.database import SessionLocal
        install_archive_access(app, grant, SessionLocal)


async def archive_reader(session, user_id):
    if user_id is None:
        return None
    actor = await session.scalar(select(User).where(User.id == user_id, User.status == "active"))
    if actor is None:
        return None
    roles, permissions = await get_user_roles_and_permissions(session, actor.id)
    return CurrentUser(actor, permissions, [r.code for r in roles], resolve_data_scope(roles))


async def metric_reader(session, user_id):
    user = await archive_reader(session, user_id)
    if user and user.data_scope == "all" and user.has("customer:view"):
        if "admin" in user.roles or ("sales_manager" in user.roles and user.has("task:manage")):
            return user
    return None


async def order_reader(session, user_id):
    user = await archive_reader(session, user_id)
    if user and user.data_scope == "all" and user.has("order:view"):
        return user
    return None


async def can_read_cost(session, grant, subject, base, current):
    user = await archive_reader(session, grant.quote_reader_id)
    if user is None or not user.has("price:manage") or not user.has("quote:view"):
        return False
    quote_id = await session.scalar(select(Quote.id).join(
        QuoteVersion, Quote.current_version_id == QuoteVersion.id).where(
        Quote.quote_no == subject, Quote.deleted_at.is_(None),
        QuoteVersion.quote_id == Quote.id, QuoteVersion.version_no == current))
    if quote_id is None:
        return False
    try:
        await get_visible_quote(session, user, quote_id)
    except AppError as exc:
        if exc.http_status in (403, 404):
            return False
        raise
    visible = await session.scalars(select(QuoteVersion.id).where(
        QuoteVersion.quote_id == quote_id, QuoteVersion.version_no.in_((base, current)),
        draft_scope(QuoteVersion, user.id),
    ))
    return len(visible.all()) == 2


def credentials(request, grant):
    tokens = request.headers.getlist("authorization")
    secret = grant.token.get_secret_value()
    return bool(secret.strip() and len(tokens) == 1 and compare_digest(
        tokens[0].encode(), ("Bearer " + secret).encode()))


def install_archive_access(app, grant, session_factory):
    async def authorize(request: Request):
        if not grant.metrics or not credentials(request, grant):
            return None
        q = grant.metrics
        if grant.recheck_crm:
            async with session_factory() as session:
                if not await metric_reader(session, grant.metric_reader_id):
                    return None

        async def read():
            key = stream_key(grant.tenant, "sales_net", q.entity_ref, q.period_start.isoformat(),
                             q.period_end.isoformat(), q.rule_version)
            async with session_factory() as session:
                return await latest(session, key, SalesMetric)
        return MetricAccess(grant.tenant, q, read)

    app.dependency_overrides[metric_access] = authorize
    app.state.oa_archive = (grant, session_factory)


async def lookup(request, subject, model):
    request_id = uuid4().hex
    headers = {"Cache-Control": "no-store"}

    def error(status, code, text):
        return JSONResponse(dict(request_id=request_id, message_id=None, error_code=code,
            message=text, retryable=False, retry_after_seconds=None, issues=[]),
            status_code=status, headers=headers)

    config = getattr(request.app.state, "oa_archive", None)
    if not config:
        return error(403, "CAPABILITY_DISABLED", "读取尚未启用")
    grant, sessions = config
    if not credentials(request, grant):
        return error(401, "UNAUTHENTICATED", "缺少有效凭据")
    params = request.query_params

    def number(name):
        value = int(params[name])
        if not 0 <= value <= 9007199254740991 or str(value) != params[name]:
            raise ValueError
        return value

    try:
        ids = request.headers.getlist("x-request-id")
        if len(ids) != 1 or len(params.multi_items()) != len(params):
            raise ValueError
        request_id = request_ref.validate_python(ids[0])
        request_ref.validate_python(subject)
        if model is Comparison:
            if set(params) != {"base_version", "current_version", "purpose"}:
                raise ValueError
            base, current = number("base_version"), number("current_version")
            if params["purpose"] not in ("display", "ai") or base >= current:
                raise ValueError
            allowed = (subject, base, current, params["purpose"]) in grant.quotes
            key = stream_key(grant.tenant, "comparison", subject, base, current)
        else:
            if set(params) != {"from_revision"}:
                raise ValueError
            revision = number("from_revision")
            allowed = subject in grant.orders
            key = stream_key(grant.tenant, "fulfillment", subject)
    except (ValueError, KeyError):
        return error(400, "BAD_REQUEST", "请求编号或查询参数无效")
    if not allowed:
        return error(403, "FORBIDDEN", "查询超出授权范围")
    async with sessions() as session:
        if model is Fulfillment and grant.recheck_crm and not await order_reader(session, grant.order_reader_id):
            return error(403, "FORBIDDEN", "无权查看商业履约")
        if model is Comparison and not await can_read_cost(session, grant, subject, base, current):
            return error(403, "FORBIDDEN", "无权查看当前报价成本")
        row = await latest(session, key, model)
    if row is None:
        return error(404, "EVIDENCE_REQUIRED", "缺少已核实的完整凭证")
    if key_for(grant.tenant, row) != key:
        return error(409, "OBJECT_MISMATCH", "凭证与查询对象不一致")
    if model is Fulfillment and revision > row.revision:
        return error(409, "REVISION_CONFLICT", "请求版本高于当前版本")
    return JSONResponse(row.model_dump(mode="json"), headers=headers)


@router.get("/integration/v1/commercial-fulfillments/{order_no}", response_model=Fulfillment)
async def fulfillment(order_no: str, request: Request):
    return await lookup(request, order_no, Fulfillment)


@router.get("/integration/v1/quote-comparisons/{quote_ref}", response_model=Comparison)
async def comparison(quote_ref: str, request: Request):
    return await lookup(request, quote_ref, Comparison)
