"""独立核价。仅保存估算，不回写正式报价、订单或审批。"""
from contextlib import contextmanager
from typing import Literal

from fastapi import APIRouter, Depends, Response
from pydantic import Field, ValidationError

from app.core.audit import write_audit
from app.core.database import get_db
from app.core.deps import require_permission
from app.core.errors import AppError, ErrorCode
from app.core.response import ok
from app.modules.product.model import Sku
from . import costing as cost
from .model import Quote, QuoteItem, QuoteVersion

router = APIRouter(prefix="/costing", tags=["定制核价"])
Kind = Literal["quote", "sample"]
ACCESS = Depends(require_permission("price:manage"))
DB = Depends(get_db)


class Action(cost.Strict):
    mode: Literal["save", "confirm", "preview"]
    revision: int = Field(ge=0, strict=True)
    data: dict


class Forecast(cost.Strict):
    quantity: cost.PurchaseQuantity | None = None


class Explain(cost.Strict):
    revision: int = Field(gt=0, strict=True)


@contextmanager
def checked(response):
    response.headers["Cache-Control"] = "no-store"
    try:
        yield
    except PermissionError as exc:
        raise AppError(ErrorCode.FORBIDDEN, "无核价权限", 403) from exc
    except ValidationError as exc:
        raise AppError(ErrorCode.PARAM_ERROR, "请检查人民币金额、材料编码、数量及损耗率", 422) from exc
    except ValueError as exc:
        raise AppError(ErrorCode.VERSION_CONFLICT, str(exc), 409) from exc


def source(kind):
    return cost.trial if kind == "quote" else cost.sample_trial


@router.get("/{kind}/{parent}/{item}")
async def read(kind: Kind, parent: int, item: int, response: Response, db=DB, user=ACCESS):
    with checked(response):
        sheet = await source(kind)(db, user, parent, item)
        if kind == "quote":
            version = await db.get(QuoteVersion, parent)
            quote = await db.get(Quote, version.quote_id)
            line = await db.get(QuoteItem, item)
            labels = [line.sku_name_snapshot, line.sku_code_snapshot or line.inquiry_no_snapshot, line.spec_snapshot]
            attributes = dict(origin=f"报价 {quote.quote_no} · V{version.version_no}",
                              back=f"/quotes/{quote.id}?version={parent}",
                              quantity=format(line.quantity, "f"), unit=line.unit_snapshot,
                              process=None, sample_round=None)
        else:
            ctx = await cost.sample_context(db, user, parent, item)
            sku = await db.get(Sku, ctx["sku_id"]) if ctx["sku_id"] else None
            labels = [ctx["name"] or (sku.name if sku else None), sku.sku_code if sku else None, ctx["spec"]]
            attributes = dict(origin=f"打样申请 #{parent} · V{ctx['sample_version']}",
                              back=f"/samples/{parent}", quantity=None, unit=None,
                              process=ctx["craft"], sample_round=None)
        return ok(dict(sheet=sheet, label=" · ".join(filter(None, labels)) or f"明细 #{item}", **attributes))


@router.post("/{kind}/{parent}/{item}")
async def write(kind: Kind, parent: int, item: int, body: Action, response: Response, db=DB, user=ACCESS):
    with checked(response):
        schema = cost.Estimate if kind == "quote" else cost.SampleEstimate
        data = schema.model_validate(body.data)
        persist = body.mode != "preview"
        result = await source(kind)(db, user, parent, item, data,
                                    body.revision if persist else None, body.mode == "confirm")
        if persist:
            await write_audit(db, operator_id=user.id, action="costing_" + body.mode,
                              business_type="costing_sheet", business_id=item,
                              after={"number": result["number"], "revision": result["revision"]})
            await db.commit()
        return ok(result)


@router.get("/quote/{parent}/{item}/requirements")
async def requirements(parent: int, item: int, response: Response, db=DB, user=ACCESS):
    with checked(response):
        await cost.trial(db, user, parent, item)
        return ok(await cost.quote_requirements(db, user, parent))


@router.post("/sample/{parent}/{item}/forecast")
async def forecast(parent: int, item: int, body: Forecast, response: Response, db=DB, user=ACCESS):
    with checked(response):
        saved = await cost.sample_trial(db, user, parent, item)
        if not saved or not saved["confirmed"]:
            raise ValueError("请先确认核价")
        return ok(cost.calculate(cost.SampleEstimate.model_validate(saved["data"]), body.quantity))


@router.post("/{kind}/{parent}/{item}/explain")
async def explain(kind: Kind, parent: int, item: int, body: Explain, response: Response, db=DB, user=ACCESS):
    from .costing_explain import explain as explain_sheet

    with checked(response):
        saved = await source(kind)(db, user, parent, item)
        if not saved or saved["revision"] != body.revision:
            raise ValueError("核价单已更新，请刷新")
        return ok({"explanation": await explain_sheet(saved)})
