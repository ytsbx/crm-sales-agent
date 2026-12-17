"""Run with backend/.venv/bin/python ops/qa/costing_server.py"""
import os
import sys
from contextlib import asynccontextmanager
from decimal import Decimal
from html import escape
from pathlib import Path
from typing import Literal

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT/'backend/tests'), str(ROOT/'backend')]
os.environ['DATABASE_URL'] = 'postgresql+asyncpg://isolated@127.0.0.1:1/never_used'
from test_batch7_cost_lifecycle import case, build
from conftest import make_user
from app.modules.quote import router, service
from app.modules.quote.model import QuoteItem
from app.modules.sample.sources import load_source
from app.modules.sample.model import SampleRequest, SampleItem
from app.modules.quote.costing import SampleEstimate, sample_trial, sample_context, calculate, PurchaseQuantity
from app.core.response import ok, page_data
from app.core.errors import AppError

USER = make_user(1, permissions=("quote:view", "quote:manage", "price:manage", "sample:view", "customer:view"), data_scope="all")
DIST = Path(os.environ.get("DIST_DIR", ROOT / "frontend/dist"))
FORMAL = os.environ.get("FORMAL_UI") == "1"
from app.modules.quote.costing import Estimate, Strict, metadata, trial, quote_requirements


@asynccontextmanager
async def lifespan(app):
    fixture = case.__wrapped__()
    raw, db, quote, version = next(fixture)
    try:
        metadata.create_all(raw.get_bind())
        item = await build(raw, db, version, cost="complete")
        item.quantity = Decimal("100")
        item.spec_snapshot = "70 × 65 cm"
        item.unit_snapshot = "个"
        second = await build(raw, db, version, cost="absent")
        second.quantity = Decimal("25")
        second.spec_snapshot = "90 × 80 cm"
        second.unit_snapshot = "个"
        await service.recalc_version(db, version)
        raw.commit()
        source = await load_source(db, USER, quote_version_id=version.id)
        lines = {line["source_item_id"]: line for line in source["items"]}
        line = lines[item.id]
        app.state.lines = lines
        app.state.source = source
        app.state.sample = dict(id=1, customer_id=quote.customer_id, customer_name=source["customer_name"],
            source_context=source["source"], status="pending", status_label="待审核", version=1,
            created_at=version.created_at, owner_id=1, shipments=[], items=[
            dict(id=1, sku_id=item.sku_id, sku_code=line["sku_code"], sku_name=line["name"],
                 source_snapshot=line, specification=item.spec_snapshot, quantity=1, original_quantity=100)])
        SampleItem.__table__.create(raw.get_bind(), checkfirst=True)
        request = SampleRequest(id=2, owner_id=1, customer_id=quote.customer_id)
        sample_line = SampleItem(id=2, sample_request_id=2, quantity=Decimal(1),
                                 item_name="定制折叠浴桶", specification="80 × 65 cm", craft="高频热合")
        raw.add_all([request, sample_line])
        raw.commit()
        app.state.independent = dict(id=request.id, customer_id=request.customer_id,
            customer_name=source["customer_name"], status="pending", status_label="待审核",
            version=request.version, created_at=request.created_at, owner_id=1, shipments=[],
            items=[dict(id=sample_line.id, sample_request_id=request.id, sku_name=sample_line.item_name,
                        specification=sample_line.specification, craft=sample_line.craft, quantity=1)])
        app.state.args = db, USER, version.id, item.id
        yield
    finally:
        fixture.close()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])


@app.exception_handler(AppError)
@app.exception_handler(PermissionError)
@app.exception_handler(ValueError)
async def trial_error(request, exc):
    await request.app.state.args[0].rollback()
    if isinstance(exc, AppError):
        status = exc.http_status
    else:
        status = 403 if isinstance(exc, PermissionError) else 409
    return JSONResponse({"detail": "无核价权限" if status == 403 else "核价资料不可用，请刷新"}, status_code=status)


class Action(Strict):
    mode: Literal["preview", "save", "confirm"]
    revision: int
    data: Estimate


if FORMAL:
    from app.core.database import get_db
    from app.core.deps import get_current_user
    from app.modules.quote.costing_router import router as costing_router
    from app.core.errors import register_exception_handlers
    register_exception_handlers(app)

    async def qa_db():
        try:
            yield app.state.args[0]
        except Exception:
            await app.state.args[0].rollback()
            raise

    app.dependency_overrides[get_db] = qa_db
    app.dependency_overrides[get_current_user] = lambda: USER
    app.include_router(costing_router, prefix="/api/v1")

app.mount("/assets", StaticFiles(directory=DIST/"assets"))

@app.get("/")
async def index():
    return RedirectResponse("/quotes/1")

@app.get("/costing/{path:path}")
@app.get("/quotes/1")
@app.get("/samples/1")
@app.get("/samples/2")
async def spa():
    if FORMAL:
        return FileResponse(DIST/"index.html")
    return HTMLResponse((DIST/"index.html").read_text().replace("<head>", '<head><meta name="crm-costing-trial">'))

# Shell-only fixtures for this isolated preview. No live CRM endpoints are mounted.
@app.get("/tianchu-logo.svg")
async def logo():
    return FileResponse(DIST/"tianchu-logo.svg")

@app.get("/favicon.ico")
async def favicon():
    return FileResponse(DIST/"favicon.svg")

@app.get("/api/v1/customers/1")
async def customer():
    return ok(dict(id=1, name=app.state.source["customer_name"]))

@app.get("/api/v1/notifications/unread-count")
async def unread():
    return ok(dict(count=0))

@app.get("/api/v1/quote-versions/1/price-drift")
async def drift():
    return ok(dict(any_drift=False, items=[]))

@app.get("/api/v1/pricing/sku-options")
async def options():
    return ok([])

@app.get("/api/v1/auth/me")
async def me():
    return ok(dict(id=USER.id, username=USER.username, name=USER.name, roles=USER.roles,
                   permissions=sorted(USER.permissions), data_scope=USER.data_scope,
                   department_id=None, initial_password_pending=False))

@app.get("/api/v1/quotes/1/versions")
async def versions():
    return await router.list_versions(1, USER, app.state.args[0])

@app.get("/api/v1/quote-versions/1")
async def detail():
    return await router.get_version(1, USER, app.state.args[0])

@app.get("/api/v1/samples")
async def samples():
    return ok(page_data([app.state.sample, app.state.independent], 2, 1, 20))

@app.get("/api/v1/samples/1")
async def sample():
    return ok(app.state.sample)

@app.get("/api/v1/samples/2")
async def independent():
    return ok(app.state.independent)


class SampleAction(Action):
    data: SampleEstimate


def independent_args(sample_id, item):
    if (sample_id, item) != (2, 2):
        raise HTTPException(404)
    return *app.state.args[:2], sample_id, item


@app.get("/trial/sample/{sample_id}/{item}/")
async def independent_page(sample_id: int, item: int):
    context = await sample_context(*independent_args(sample_id, item))
    label = "　·　".join(filter(None, [app.state.independent["customer_name"], context["name"], context["spec"]]))
    html = Path(__file__).with_name("costing.html").read_text()
    return HTMLResponse(html.replace("{{label}}", escape(label))
                        .replace("{{origin}}", f"打样申请 #{sample_id}")
                        .replace("{{nav}}", f'<a href="/samples/{sample_id}">返回样品</a>')
                        .replace("{{batch_label}}", "预计整批成本")
                        .replace("{{purchase}}", '<label>预计采购量<input inputmode="decimal" id="purchase" placeholder="选填"></label>'))


@app.get("/trial/sample/{sample_id}/{item}/sheet")
async def sample_read(sample_id: int, item: int):
    return await sample_trial(*independent_args(sample_id, item))


@app.post("/trial/sample/{sample_id}/{item}/sheet")
async def sample_write(sample_id: int, item: int, action: SampleAction):
    args = independent_args(sample_id, item)
    try:
        result = await sample_trial(*args, action.data,
                                    None if action.mode == "preview" else action.revision,
                                    action.mode == "confirm")
        await args[0].commit()
        return result
    except ValueError as exc:
        await args[0].rollback()
        raise HTTPException(409, str(exc)) from exc


class Forecast(Strict):
    quantity: PurchaseQuantity | None = None


@app.post("/trial/sample/{sample_id}/{item}/forecast")
async def forecast(sample_id: int, item: int, payload: Forecast):
    saved = await sample_trial(*independent_args(sample_id, item))
    if not saved or not saved["confirmed"]:
        raise HTTPException(409)
    return calculate(SampleEstimate(**saved["data"]), payload.quantity)


def check(version: int, item: int):
    if version != app.state.args[2] or item not in app.state.lines:
        raise HTTPException(404)

@app.get("/trial/{version}/{item}/")
async def page(version: int, item: int):
    check(version, item)
    await trial(*app.state.args[:2], version, item)
    source = app.state.source
    line = app.state.lines[item]
    context = source["source"]
    label = "　·　".join(filter(None, [source["customer_name"], line["name"],
                                    line["sku_code"], line["specification"]]))
    record = await app.state.args[0].get(QuoteItem, item)
    quantity = format(record.quantity.normalize(), "f")
    unit = record.unit_snapshot or ""
    html = Path(__file__).with_name("costing.html").read_text()
    return HTMLResponse(html.replace("{{batch_label}}", "整批成本 · 报价数量 " + escape(quantity + unit))
                        .replace("{{purchase}}", "")
                        .replace("{{nav}}", '<a href="/quotes/1">返回报价</a>　<a href="/samples/1">查看样品</a>')
                        .replace("{{origin}}", escape(f'报价 {context["no"]} · V{context["version"]}'))
                        .replace("{{label}}", escape(label)))


@app.get("/trial/{version}/{item}/sheet")
async def read(version: int, item: int):
    check(version, item)
    return await trial(*app.state.args[:2], version, item)


@app.get("/trial/{version}/{item}/requirements")
async def requirements(version: int, item: int):
    check(version, item)
    try:
        return await quote_requirements(*app.state.args[:2], version)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.post("/trial/{version}/{item}/sheet")
async def write(version: int, item: int, action: Action):
    check(version, item)
    db = app.state.args[0]
    try:
        result = await trial(*app.state.args[:2], version, item, action.data,
                             None if action.mode == "preview" else action.revision,
                             action.mode == "confirm")
        await db.commit()
        return result
    except ValueError as exc:
        await db.rollback()
        raise HTTPException(409, str(exc)) from exc


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("TRIAL_PORT", 5275)))
