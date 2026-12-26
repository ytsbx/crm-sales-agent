"""现行快递试算接口。原费率计算仅保留内部兼容调用。"""

from decimal import Decimal

from fastapi import APIRouter, Depends, Query, Request
from starlette.concurrency import run_in_threadpool
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import write_audit
from app.core.database import get_db
from app.core.config import get_settings
from app.modules.pricing.freight_history import billed_company, find_freight_bills
from app.modules.pricing.freight_projection import estimate_from_file
from app.core.deps import CurrentUser, client_ip, require_permission
from app.core.errors import AppError, ErrorCode
from app.core.response import ok
from app.modules.pricing import logistics as svc
from app.modules.pricing.freight_inquiry import router as inquiry_router
from app.modules.pricing.logistics_schema import (
    LogisticsCalculateRequest,
)
from app.modules.pricing.express_freight import ExpressEstimateRequest, ExpressBatchEstimateRequest, WeightEstimateRequest

router = APIRouter(tags=["Logistics"])
router.include_router(inquiry_router)


@router.get("/logistics/express-catalog")
async def express_catalog(_: CurrentUser = Depends(require_permission("product:view"))):
    from app.modules.pricing.express_freight import public_catalog
    settings = get_settings()
    return ok({**public_catalog(), "freight_history_available": bool(settings.freight_history_file),
               "freight_projection_available": bool(settings.freight_projection_file)})


@router.get("/logistics/freight-history")
async def freight_history(
    sku_id: int,
    province: str,
    city: str,
    origin: str,
    quantity: int = Query(gt=0, le=1_000_000),
    package_count: int | None = Query(default=None, gt=0, le=100_000),
    volume_m3: float | None = Query(default=None, gt=0, le=100_000),
    company: str | None = Query(default=None, max_length=100),
    _: CurrentUser = Depends(require_permission("product:view")),
    session: AsyncSession = Depends(get_db),
):
    from app.modules.product.service import require_available_sku

    settings = get_settings()
    path = settings.freight_history_file
    if not path:
        return ok({"available": False, "records": []})
    sku = await require_available_sku(session, sku_id)
    sku_codes = {code for code in (sku.sku_code, sku.jst_id) if code}
    bills, companies = await run_in_threadpool(find_freight_bills, path, sku_codes, province, city, quantity, origin, company)
    projection = await run_in_threadpool(
        estimate_from_file, settings.freight_projection_file, sku_codes=sku_codes,
        package_count=package_count, history_path=path,
        sku_name=sku.name or "", province=province, city=city, quantity=quantity, volume=volume_m3, origin=origin,
    )
    return ok({
        "available": True,
        "records": [
            {**bill.model_dump(mode="json"), "billed_company": billed_company(bill.billed_carrier)}
            for bill in bills
        ],
        "companies": companies,
        "projection": projection,
    })


@router.post("/logistics/express-estimate")
async def express_estimate(payload: ExpressEstimateRequest | WeightEstimateRequest,
                           _: CurrentUser = Depends(require_permission("product:view"))):
    from app.modules.pricing.express_freight import estimate
    return ok(estimate(payload))


def _packaging_cm(length, width, height):
    """产品中心存毫米，物流输入为厘米。保留原始精度，不用商品尺寸推算包装。"""
    return {
        key: value / 10 if value is not None and value > 0 else None
        for key, value in (('length_cm', length), ('width_cm', width), ('height_cm', height))
    }


@router.get("/logistics/express-packaging/{sku_id}")
async def express_packaging(sku_id: int,
                            _: CurrentUser = Depends(require_permission("product:view")),
                            session: AsyncSession = Depends(get_db)):
    from app.modules.product.service import require_available_sku
    from app.modules.pricing.express_freight import parcel_contract, parcel_adjustment
    sku = await require_available_sku(session, sku_id)
    from app.modules.product.packing_links import complete, view
    sku = await view(session, sku)

    # 整组选择，避免把快递包装的一条边与产品中心内箱的另外两条边拼在一起。
    size_source = None
    sides = (None, None, None)
    for source, prefix in (('express', 'express'), ('inner', 'bulk')):
        dims = tuple(getattr(sku, f'{prefix}_{axis}', None) for axis in ('length', 'width', 'height'))
        if complete(dims):
            size_source, sides = source, dims
            break

    weight_source = None
    weight = None
    for source in ('express', 'unit'):
        candidate = getattr(sku, f'{source}_gross_weight', None)
        if candidate is not None and candidate > 0:
            weight_source, weight = source, candidate
            break

    return ok({
        'computed_net_kg': sku.unit_net_weight if getattr(sku, 'computed_net', False) else None,
        **_packaging_cm(*sides),
        'single_size_source': size_source,
        'weight_kg': weight,
        'single_weight_source': weight_source,
        'sku_weight_kg': sku.weight,
        'parcel_adjustment': parcel_adjustment(sku) if getattr(sku, 'sku_code', None) else None,
        'parcel_contract': parcel_contract(getattr(sku, 'sku_code', None)),
        'unit': sku.unit,
        'carton_qty': sku.carton_qty if sku.carton_qty and sku.carton_qty > 0 else None,
        'carton': {
            **_packaging_cm(sku.carton_length, sku.carton_width, sku.carton_height),
            'weight_kg': sku.carton_weight if sku.carton_weight and sku.carton_weight > 0 else None,
        },
        # 多种装法只供本次手选，不擅选第一种，也不借用其他商品的整箱重量。
        'carton_options': [
            {**_packaging_cm(length, width, height), 'carton_qty': qty}
            for length, width, height, qty in (getattr(sku, 'packing_choices', None) or ())
            if complete((length, width, height, qty))
        ],
    })


@router.post("/logistics/express-batch-estimate")
async def express_batch_estimate(payload: ExpressBatchEstimateRequest,
                                 user: CurrentUser = Depends(require_permission("product:view")),
                                 session: AsyncSession = Depends(get_db)):
    from app.modules.pricing.express_freight import estimate_batch
    from app.modules.pricing.freight_feedback import apply_feedback
    return ok(await apply_feedback(session, user, payload, estimate_batch(payload)))


async def calculate(
    payload: LogisticsCalculateRequest,
    request: Request,
    user: CurrentUser = Depends(require_permission("product:view")),
    session: AsyncSession = Depends(get_db),
):
    """物流试算：算出计费重与费用。

    默认只算不落库；`save=true` 时把选中方案落成一条记录（PRD 要求"方案列表"，
    ER §10 要求留痕），并把该费用回填给调用方，供报价明细使用。
    """
    prepared = await svc.prepare(
        session,
        sku_id=payload.sku_id,
        quantity=payload.quantity,
        origin=payload.origin,
        destination=payload.destination,
        shipping_method=payload.shipping_method,
        volume_override=payload.volume_override,
        weight_override=payload.weight_override,
        packaging_mode=payload.packaging_mode,
    )

    options = prepared["options"]
    if not options and payload.selected_rate_id is None:
        return ok(
            {
                **prepared,
                "selected": None,
                "quoted_id": None,
            },
            "没有可用的运费费率",
        )

    selected = None
    if payload.selected_rate_id is not None:
        selected = next((opt for opt in options if opt["rate_id"] == payload.selected_rate_id), None)
        if selected is None:
            raise AppError(ErrorCode.PARAM_ERROR, "这条承运方案已不可用，请重新试算", 409)
    elif payload.selected_provider:
        selected = next(
            (opt for opt in options if opt["provider"] == payload.selected_provider), None
        )
        if selected is None:
            raise AppError(
                ErrorCode.PARAM_ERROR,
                f"承运商「{payload.selected_provider}」没有匹配到方案",
                422,
            )
    else:
        selected = options[0]

    quoted_id = None
    if payload.save:
        if payload.expected_amount is not None and Decimal(selected["amount_exact"]) != payload.expected_amount:
            raise AppError(ErrorCode.PARAM_ERROR, "这条方案的运费已变化，请重新试算后再保存", 409)
        quote = await svc.save_quote(
            session,
            user=user,
            prepared=prepared,
            option=selected,
            customer_id=payload.customer_id,
            opportunity_id=payload.opportunity_id,
        )
        quoted_id = quote.id
        await write_audit(
            session,
            operator_id=user.id,
            action="create",
            business_type="logistics_quote",
            business_id=quote.id,
            after=svc.serialize_quote(quote),
            ip=client_ip(request),
        )
        await session.commit()

    return ok(
        {
            "sku": prepared["sku"],
            "quantity": prepared["quantity"],
            "quantity_exact": prepared["quantity_exact"],
            "origin": prepared["origin"],
            "destination": prepared["destination"],
            "shipping_method": payload.shipping_method,
            "package_type": payload.package_type,
            "measures": prepared["measures"],
            "options": options,
            "selected": selected,
            "quoted_id": quoted_id,
            "warnings": prepared["warnings"],
            # 命中级别（见 `logistics.match_rates`）：1 = 精确命中，≥2 = 放宽过。
            # 页面据此提示"这条可能不属于这次要发的地方"；核价估算也认它
            # （别让调用方去认提示文字 —— 文案一改就悄悄失效）。
            "match_level": prepared["match_level"],
        }
    )


__all__ = ["router", "Decimal"]
