"""仅由隔离应用显式安装，未提供授权时不读取归档。"""
from dataclasses import dataclass
from hmac import compare_digest
from uuid import uuid4

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import SecretStr
from sqlalchemy import select

from app.core.deps import CurrentUser
from app.core.errors import AppError
from app.modules.quote.model import Quote, QuoteVersion
from app.modules.quote.service import get_visible_quote
from app.modules.user.model import User
from app.modules.user.service import get_user_roles_and_permissions, resolve_data_scope

from .handoff_models import Comparison, Fulfillment
from .metric_router import MetricAccess, MetricQuery, metric_access, request_ref
from .result_archive import key_for, latest, stream_key
from .sales_metric import SalesMetric

router = APIRouter()


@dataclass(frozen=True)
class Grant:
    token: SecretStr
    tenant: str
    metrics: MetricQuery | None = None
    orders: frozenset[str] = frozenset()
    quotes: frozenset[tuple[str, int, int, str]] = frozenset()
    quote_reader_id: int | None = None


async def can_read_cost(session, grant, subject, current):
    # 服务凭据仅限定最大范围，读取归档也要复查当前员工权限和报价可见性
    if grant.quote_reader_id is None:
        return False
    actor = await session.scalar(select(User).where(
        User.id == grant.quote_reader_id, User.status == "active"))
    if actor is None:
        return False
    roles, permissions = await get_user_roles_and_permissions(session, actor.id)
    user = CurrentUser(actor, permissions, [r.code for r in roles], resolve_data_scope(roles))
    if not user.has("price:manage") or not user.has("quote:view"):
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
    return True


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
        if model is Comparison and not await can_read_cost(session, grant, subject, current):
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
