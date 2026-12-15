"""Scoped whole-shipment carrier inquiries. Never used as a settled bill."""
from contextlib import asynccontextmanager
from datetime import timedelta, timezone
import logging
from decimal import Decimal
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import write_audit
from app.core.database import get_db
from app.core.data_scope import scoped_owner_ids
from app.modules.pricing.inquiry_rates import analyze, by_provider
from app.core.deps import CurrentUser, client_ip, require_permission
from app.core.errors import AppError, ErrorCode
from app.core.response import ok
from app.modules.pricing.express_freight import destinations
from app.modules.pricing.model import LogisticsQuote as LQ

@asynccontextmanager
async def inquiry_jobs(_app):
    from app.core.config import settings
    from app.core.scheduler import scheduler

    job = None
    if settings.scheduler_enabled and scheduler.running:
        job = scheduler.add_job(daily_evaluation, "cron", hour=6, minute=40,
                                id="freight_inquiry_evaluation", replace_existing=True,
                                max_instances=1, coalesce=True, misfire_grace_time=3600)
    try:
        yield
    finally:
        if job is not None and scheduler.running and scheduler.get_job(job.id) is job:
            job.remove()


router = APIRouter(lifespan=inquiry_jobs)
METHOD = "大件物流人工询价"


class Route(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    sku_id: int = Field(gt=0, le=2**63-1)
    origin: Literal["山东", "金华"]
    province: str = Field(min_length=1, max_length=30)
    city: str = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def check_city(self):
        if self.city not in destinations().get(self.province, []):
            raise ValueError("请选择对应省份下的城市")
        return self


class PackingSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")
    package_count: int = Field(gt=0, le=1000000)
    length_cm: Decimal | None = Field(None, gt=0, le=1000, decimal_places=3)
    width_cm: Decimal | None = Field(None, gt=0, le=1000, decimal_places=3)
    height_cm: Decimal | None = Field(None, gt=0, le=1000, decimal_places=3)
    weight_kg: Decimal | None = Field(None, gt=0, le=10000, decimal_places=3)


class QuoteTrial(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["single", "carton", "manual"]
    packing: list[PackingSnapshot] = Field(max_length=2)


class Inquiry(Route):
    quote_trial: QuoteTrial | None = None
    request_id: UUID
    quantity: Decimal = Field(gt=0, le=1000000, decimal_places=3)
    packages: int | None = Field(None, gt=0, le=1000000, strict=True)
    volume: Decimal | None = Field(None, gt=0, le=100000, decimal_places=6)
    gross_kg: Decimal | None = Field(default=None, gt=0, le=10**9, decimal_places=3)
    weight_source: Literal["packaging", "manual"] | None = None
    provider: str = Field(min_length=1, max_length=64)
    amount: Decimal = Field(ge=0, max_digits=14, decimal_places=2)
    currency: Literal["CNY"]
    reference: tuple[int, int] | None = None

    @model_validator(mode="after")
    def check_range(self):
        if self.quote_trial is None and (not self.volume or not self.packages or self.packages > 100000):
            raise ValueError("请填写有效的包裹数和体积")
        if self.quote_trial and self.quote_trial.packing:
            if sum(p.package_count for p in self.quote_trial.packing) != self.packages:
                raise ValueError("包装明细与总包数不符")
        if (self.gross_kg is None) != (self.weight_source is None):
            raise ValueError("毛重和来源需同时提供")
        if self.reference and not 0 <= self.reference[0] <= self.reference[1] <= 10**14:
            raise ValueError("参考区间无效")
        return self


def display(row):
    data = row.raw_data
    time = row.created_at
    if time.tzinfo is None:
        time = time.replace(tzinfo=timezone.utc)
    return dict(id=row.id, date=time.astimezone(timezone(timedelta(hours=8))).date().isoformat(),
                quantity=data["quantity"], packages=data["packages"], volume=data["volume"],
                gross_kg=data.get("gross_kg"), weight_source=data.get("weight_source"),
                provider=row.provider, amount=f"{row.amount:.2f}", reference=data.get("reference"))


def personal(user):
    return select(LQ).where(LQ.shipping_method == METHOD, LQ.created_by == user.id, LQ.currency == "CNY")


async def visible(session, user, route):
    owners = await scoped_owner_ids(session,user)
    stmt = select(LQ).where(LQ.shipping_method == METHOD, LQ.currency == "CNY",
                            LQ.created_by.is_not(None), LQ.sku_id == route.sku_id,
                            LQ.origin == route.origin, LQ.destination == f"{route.province}/{route.city}")
    if owners is not None:
        stmt = stmt.where(LQ.created_by.in_(owners))
    return stmt.order_by(LQ.created_at.desc(), LQ.id.desc())


@router.get("/logistics/freight-inquiries")
async def recent(route: Route = Query(), user: CurrentUser = Depends(require_permission("product:view")),
                 session: AsyncSession = Depends(get_db)):
    stmt = await visible(session,user,route)
    rows = (await session.execute(stmt.limit(5))).scalars()
    return ok([display(row) if row.created_by == user.id else dict(display(row),shared=True) for row in rows])


class Comparison(Route):
    low: int | None = Field(default=None, ge=0, le=10**14)
    high: int | None = Field(default=None, ge=0, le=10**14)
    volume: Decimal | None = Field(default=None, gt=0, le=100000, decimal_places=6)
    gross_kg: Decimal | None = Field(default=None, gt=0, le=10**9, decimal_places=3)


@router.get("/logistics/freight-inquiries/comparison")
async def compare_prices(route: Comparison = Query(), user: CurrentUser = Depends(require_permission("product:view")),
                         session: AsyncSession = Depends(get_db)):
    stmt = await visible(session,user,route)
    rows = (await session.execute(stmt)).scalars().all()
    ref = None
    if route.low is not None and route.high is not None and route.low <= route.high:
        ref = [route.low,route.high]
    return ok(by_provider(rows, route.volume, route.gross_kg, ref))


async def evaluate_snapshot(session):
    # Scheduled audit uses separate owner groups. No global prices enter scoped user results.
    rows = (await session.execute(select(LQ).where(
        LQ.shipping_method == METHOD, LQ.currency == "CNY", LQ.created_by.is_not(None)
    ))).scalars()
    groups = {}
    for row in rows:
        key = (row.created_by, row.sku_id, row.origin, row.destination, row.provider)
        groups.setdefault(key, []).append(row)
    stats = [analyze(group,None,None) for group in groups.values()]
    validated = [r for r in stats if "mae" in r]
    count = sum(r["tested"] for r in validated)
    weighted_mae = {
        field: str(round(sum(Decimal(r["mae"][field])*r["tested"] for r in validated)/count, 2))
        for field in ("volume", "gross_kg") if count
    }
    return dict(groups=len(stats), validated=len(validated), mae=weighted_mae,
                held=sum(r["held"] for r in stats), tested=sum(r["tested"] for r in stats))


async def daily_evaluation():
    from app.core.database import SessionLocal

    async with SessionLocal() as session:
        stats = await evaluate_snapshot(session)
    logging.getLogger("crm.scheduler").info("物流询价分组回测 %s",stats)


@router.post("/logistics/freight-inquiries")
async def save(payload: Inquiry, request: Request, user: CurrentUser = Depends(require_permission("product:view")),
               session: AsyncSession = Depends(get_db)):
    from app.modules.product.service import require_available_sku

    sku = await require_available_sku(session, payload.sku_id)
    if (sku.unit or "件") == "件" and payload.quantity != int(payload.quantity):
        raise AppError(ErrorCode.PARAM_ERROR, "商品件数应为正整数", 422)
    data = payload.model_dump(mode="json")
    if payload.quote_trial is None:
        data.pop("quote_trial")
    if payload.gross_kg is None:
        # Keep previously submitted requests idempotent across upgrades.
        data.pop("gross_kg")
        data.pop("weight_source")
    if session.get_bind().dialect.name == "postgresql":
        await session.execute(text("SELECT pg_advisory_xact_lock(:key)"),
                              {"key": payload.request_id.int % (2**63)})
    prior = (await session.execute(personal(user).where(
        LQ.raw_data["request_id"].as_string() == data["request_id"]))).scalar_one_or_none()
    if prior:
        if prior.raw_data != data:
            raise AppError(ErrorCode.VERSION_CONFLICT, "本次询价已保存，请重新录入", 409)
        return ok(display(prior))
    row = LQ(sku_id=sku.id, quantity=payload.quantity, origin=payload.origin,
             destination=f"{payload.province}/{payload.city}", shipping_method=METHOD,
             volume=payload.volume, provider=payload.provider, amount=payload.amount,
             currency="CNY", raw_data=data, created_by=user.id)
    session.add(row)
    await session.flush()
    result = display(row)
    await write_audit(session, operator_id=user.id, action="create", business_type="freight_inquiry",
                      business_id=row.id, after=data, ip=client_ip(request))
    await session.commit()
    return ok(result)

