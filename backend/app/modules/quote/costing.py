"""定制核价版本与明细。损耗按定额加成试算。"""
from decimal import Decimal as D, ROUND_HALF_UP, localcontext
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import JSON, Column, Integer, MetaData, Table, String, insert, select, ForeignKeyConstraint

from sqlalchemy import BigInteger, DateTime, func
from sqlalchemy.exc import IntegrityError
from app.core.errors import AppError, ErrorCode

from . import service
from .model import QuoteItem

metadata = MetaData()
sheets = Table("costing_sheets", metadata,
               Column("sheet_key", String(80), primary_key=True),
               Column("revision", Integer, primary_key=True),
               Column("created_by", BigInteger, nullable=False),
               Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
               Column("payload", JSON, nullable=False))
materials = Table("costing_sheet_items", metadata,
                  Column("sheet_key", String(80), primary_key=True),
                  Column("revision", Integer, primary_key=True),
                  Column("position", Integer, primary_key=True),
                  Column("line", JSON, nullable=False),
                  ForeignKeyConstraint(["sheet_key", "revision"],
                                       ["costing_sheets.sheet_key", "costing_sheets.revision"]))


async def _latest(db, key):
    row = (await db.execute(select(sheets).where(sheets.c.sheet_key == key)
                            .order_by(sheets.c.revision.desc()).limit(1))).first()
    if row is None:
        return None
    lines = (await db.scalars(select(materials.c.line).where(
        materials.c.sheet_key == key, materials.c.revision == row.revision
    ).order_by(materials.c.position))).all()
    if not lines or len(lines) != len(row.payload["rows"]):
        raise ValueError("核价明细缺失，请核对")
    return {**row.payload, "data": {**row.payload["data"], "lines": list(lines)}}


Amount = Annotated[D, Field(ge=0, max_digits=12, decimal_places=4)]
Name = Annotated[str, Field(min_length=1, max_length=64)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, revalidate_instances="always")


class Line(Strict):
    category: Literal["主料", "配件", "加工", "人工", "包装", "运费"]
    code: Name
    name: Name
    unit: Name
    usage: Amount = Field(gt=0)
    loss: Amount = Field(le=100)
    price: Amount
    source: Name


class Estimate(Strict):
    currency: Literal["CNY"]
    process: Name
    sample_round: int = Field(ge=1, le=999)
    suggested_price: Amount
    lines: list[Line] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def unique(self):
        if len({line.code for line in self.lines}) != len(self.lines):
            raise ValueError("材料或费用编码重复")
        return self


def rounded(value, places="0.01"):
    return str(value.quantize(D(places), rounding=ROUND_HALF_UP))


def _usage(line):
    return line.usage * (1 + line.loss / 100)


def calculate(data, quantity, previous=None):
    with localcontext() as ctx:
        ctx.prec = 60
        return _calculate(data, quantity, previous)


def _calculate(data, quantity, previous):
    old = {x.code: x for x in previous.lines} if previous else {}
    rows, changes, needs = [], [], []
    total = D(0)
    categories = {}
    for line in data.lines:
        usage = _usage(line)
        cost = usage * line.price
        total += cost
        categories[line.category] = categories.get(line.category, D(0)) + cost
        rows.append(rounded(cost, "0.0001"))
        if quantity is not None and line.category in ("主料", "配件", "包装"):
            needs.append(dict(code=line.code, name=line.name, unit=line.unit,
                              amount=rounded(usage * quantity, "0.0001")))
        before = old.pop(line.code, None)
        if previous and before is None:
            changes.append(dict(kind="added", name=line.name, cost=rounded(cost, "0.0001")))
        elif before and (before.unit, before.category, before.name) != (line.unit, line.category, line.name):
            changes.append(dict(kind="replaced", name=line.name, old_name=before.name,
                                cost=rounded(cost - _usage(before) * before.price, "0.0001")))
        if before and (before.unit, before.category, before.name) == (line.unit, line.category, line.name):
            diff = line.usage - before.usage
            delta = cost - _usage(before) * before.price
            if diff or before.price != line.price or before.loss != line.loss:
                changes.append(dict(name=line.name, usage=str(diff), unit=line.unit,
                                    percent=rounded(diff * 100 / before.usage),
                                    price=str(line.price - before.price),
                                    loss=str(line.loss - before.loss), cost=rounded(delta, "0.0001")))
    for removed in old.values():
        changes.append(dict(kind="removed", name=removed.name,
                            cost=rounded(-_usage(removed) * removed.price, "0.0001")))
    return dict(rows=rows, changes=changes, needs=needs, single=rounded(total, "0.0001"),
                categories={key: rounded(value, "0.0001") for key, value in categories.items()},
                batch=rounded(total * quantity) if quantity is not None else None)


def _guard(db, user):
    if not all(user.has(p) for p in ("quote:view", "price:manage", "quote:manage")):
        raise PermissionError("无核价权限")


async def _line(db, model, item_id, writing):
    if not writing:
        return await db.get(model, item_id)
    return await db.scalar(select(model).where(model.id == item_id).with_for_update()
                           .execution_options(populate_existing=True))


async def trial(db, user, version_id, item_id, data=None, revision=None, confirm=False):
    _guard(db, user)
    writing = revision is not None
    version = await service.get_visible_version(db, user, version_id, for_update=writing)
    quote = await service.get_visible_quote(db, user, version.quote_id)
    item = await _line(db, QuoteItem, item_id, writing)
    if not item or item.quote_version_id != version.id or quote.current_version_id != version.id:
        raise ValueError("请使用当前报价版本")
    if version.currency != "CNY" or item.quantity <= 0:
        raise ValueError("仅支持人民币及正数数量")
    context = dict(customer=quote.customer_id, quote=quote.id, version=version.id,
                   sku_id=item.sku_id, inquiry_id=item.inquiry_id, sku=item.sku_code_snapshot, spec=item.spec_snapshot, unit=item.unit_snapshot,
                   quantity=str(item.quantity.normalize().quantize(D("0.001"))),
                   name=item.sku_name_snapshot, inquiry_no=item.inquiry_no_snapshot,
                   master_version=item.master_version_no, pricing_basis=version.pricing_basis,
                   invoice_type=version.invoice_type,
                   tax=(format(version.invoice_tax_rate, ".2f")
                        if version.invoice_tax_rate is not None else None))
    if revision is not None:
        await service.ensure_version_editable(version)
        if quote.status != "draft" or version.approval_status != "not_submitted" or version.accepted_at:
            raise AppError(ErrorCode.QUOTE_VERSION_LOCKED, "仅当前草稿可编辑核价单", 409)
    if data is not None:
        data = Estimate.model_validate(data)
    return await _sheet(db, user.id, f"Q-{version_id}-{item_id}", context, item.quantity, data, revision, confirm)


async def _sheet(db, actor_id, key, context, quantity, data, revision, confirm):
    saved = await _latest(db, key)
    if saved and saved["context"] != context:
        raise ValueError("报价资料已变化，请重新核价")
    if data is None:
        return saved
    prior = type(data)(**saved["data"]) if saved and saved["data"]["process"] == data.process else None
    result = dict(comparable=prior is not None, number=key, context=context, data=data.model_dump(mode="json"),
                  revision=saved["revision"] if saved else 0, confirmed=confirm,
                  **calculate(data, quantity, prior))
    result["comparison_revision"] = saved["revision"] if prior else None
    # 只改变确认状态不构成新的业务差异，沿用已保存的比较基准。
    if confirm and prior == data:
        for field in ("changes", "comparable", "comparison_revision"):
            result[field] = saved.get(field)
    if not confirm and not isinstance(data, SampleEstimate):
        result.pop("needs")
    if revision is None:
        return result
    if revision != result["revision"] or (saved and saved["confirmed"]):
        raise ValueError("核价单已确认或已更新，请刷新")
    result["revision"] += 1
    header = {**result, "data": data.model_dump(mode="json", exclude={"lines"})}
    try:
        async with db.begin_nested():
            await db.execute(insert(sheets).values(sheet_key=key, revision=result["revision"],
                                                    payload=header, created_by=actor_id))
            await db.execute(insert(materials), [
                dict(sheet_key=key, revision=result["revision"], position=i, line=line)
                for i, line in enumerate(result["data"]["lines"])
            ])
    except IntegrityError as exc:
        if (getattr(exc.orig, "sqlstate", None) == "23505"
                or getattr(exc.orig, "sqlite_errorname", None) == "SQLITE_CONSTRAINT_PRIMARYKEY"):
            raise AppError(ErrorCode.VERSION_CONFLICT, "核价单已更新，请刷新", 409) from exc
        raise
    return result


async def quote_requirements(db, user, version_id):
    """按报价数量汇总已确认的材料。缺行时不输出不完整的备料总量。"""
    _guard(db, user)
    version = await service.get_visible_version(db, user, version_id)
    quote = await service.get_visible_quote(db, user, version.quote_id)
    if quote.current_version_id != version.id or version.currency != "CNY":
        raise ValueError("仅支持当前人民币报价")
    items = await service.version_items(db, version.id)
    if not items:
        raise ValueError("报价明细为空")
    pending, totals = [], {}
    with localcontext() as ctx:
        ctx.prec = 60
        for item in items:
            saved = await trial(db, user, version.id, item.id)
            if not saved or not saved["confirmed"]:
                pending.append(item.id)
                continue
            data = Estimate(**saved["data"])
            for line in data.lines:
                if line.category not in ("主料", "配件", "包装"):
                    continue
                key = line.code, line.name, line.unit, line.category
                totals[key] = totals.get(key, D(0)) + _usage(line) * item.quantity
        needs = [] if pending else [
            dict(code=code, name=name, unit=unit, category=category, amount=rounded(amount, "0.0001"))
            for (code, name, unit, category), amount in sorted(totals.items())
        ]
    return dict(version=version.version_no, pending=pending, count=len(items), needs=needs)


async def sample_context(db, user, sample_id, item_id, *, writing=False):
    """未引自报价的样品按申请及明细定位，禁止通过 SKU 猜测来源。"""
    from app.modules.sample import service as samples
    from app.modules.sample.model import SampleItem

    _guard(db, user)
    if not user.has("sample:view"):
        raise PermissionError("无权查看样品")
    sample = await samples.get_visible_or_404(db, user, sample_id, for_update=writing)
    item = await _line(db, SampleItem, item_id, writing)
    if not item or item.sample_request_id != sample.id:
        raise ValueError("样品明细不属于本次申请")
    if (sample.source_context or {}).get("type") == "quote_version":
        raise ValueError("请从来源报价打开核价单")
    return dict(sample_id=sample.id, sample_version=sample.version, customer=sample.customer_id,
                sample_item_id=item.id, sku_id=item.sku_id, inquiry_id=item.inquiry_id,
                spec=item.specification, name=item.item_name, craft=item.craft,
                drawing=item.drawing_version, material=item.material,
                sample_quantity=str(item.quantity.quantize(D("0.001"))))


PurchaseQuantity = Annotated[D, Field(gt=0, max_digits=16, decimal_places=3)]


class SampleEstimate(Estimate):
    expected_quantity: PurchaseQuantity | None = None


async def sample_trial(db, user, sample_id, item_id, data: SampleEstimate | None = None,
                       revision=None, confirm=False):
    context = await sample_context(db, user, sample_id, item_id, writing=revision is not None)
    if data is not None:
        data = SampleEstimate.model_validate(data)
    quantity = data.expected_quantity if data is not None else None
    return await _sheet(db, user.id, f"S-{sample_id}-{item_id}", context, quantity, data, revision, confirm)
