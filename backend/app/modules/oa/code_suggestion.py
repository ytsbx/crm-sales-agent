"""Optional hints for OA reviewers. Never create a SKU or bind a quote."""
import re
from unicodedata import normalize
from sqlalchemy import select, text, union_all

from app.core.errors import AppError, ErrorCode
from app.modules.dingtalk.model import OaInstance
from app.modules.product.model import (
    Product, Sku, SkuIdentitySource, SkuBundleComponent, SkuMasterVersion, ProductNameChange, JstWritebackJob,
)
from app.modules.quote.model import QuoteItem
from app.modules.shipment.model import JstShipmentItem
from app.modules.product.service import SKU_AVAILABLE_STATUSES


def next_code(reference, taken):
    # Only the first series number changes. Never increment a pack size like -12.
    match = re.fullmatch(r"([A-Za-z]*-?)([0-9]{3,12})([A-Za-z]*(?:[-_][A-Za-z0-9]+)*)", reference)
    if not match:
        return None
    prefix, digits, suffix = match.groups()
    # Continue past the highest known number of this exact format, never fill old gaps.
    family = re.compile(re.escape(prefix) + r"([0-9]{%d})" % len(digits) + re.escape(suffix), re.I)
    highest = int(digits)
    for code in taken:
        same = family.fullmatch(code)
        if same:
            highest = max(highest, int(same[1]))
    if highest + 1 >= 10 ** len(digits):
        return None
    return prefix + str(highest + 1).zfill(len(digits)) + suffix


async def historical_codes(session):
    # Retrieve distinct identifiers only; order details never leave the database.
    if session.get_bind().dialect.name == "postgresql":
        query = """SELECT DISTINCT code FROM jst_orders o
            CROSS JOIN LATERAL json_array_elements(o.payload->'items') AS i
            CROSS JOIN LATERAL unnest(ARRAY[i->>'sku', i->>'bundle']) AS code
            WHERE code IS NOT NULL"""
    else:
        query = """SELECT DISTINCT json_extract(i.value, k.value)
            FROM jst_orders o, json_each(o.payload,'$.items') i, json_each('["$.sku","$.bundle"]') k"""
    return (await session.scalars(text(query))).all()


async def taken_codes(session):
    columns = (Sku.sku_code, Sku.jst_id, Sku.jst_bundle_code, Product.jst_style_code,
               SkuIdentitySource.external_code, SkuIdentitySource.superseded_by_code,
               SkuBundleComponent.component_code, JstShipmentItem.sku_id, JstWritebackJob.jst_sku_id,
               QuoteItem.sku_code_snapshot, QuoteItem.fulfillment_sku_code,
               SkuMasterVersion.values["sku_code"].as_string())
    history = union_all(*(select(c) for c in columns),
                        *(select(c).where(ProductNameChange.field_name == "sku_code")
                          for c in (ProductNameChange.local_name, ProductNameChange.external_name))).subquery()
    codes = (await session.scalars(select(history.c[0]).distinct())).all()
    taken = {normalize("NFKC", str(c)).strip().upper()
             for c in [*codes, *await historical_codes(session)] if c}
    snapshots = await session.scalars(select(OaInstance.form_snapshot).where(
        OaInstance.oa_type == "product_code",
        OaInstance.status.notin_(("withdrawn", "rejected", "not_sent", "failed", "skipped"))))
    for snapshot in snapshots:
        taken.update(item["code"].upper() for item in (snapshot or {}).get("_suggestions", []))
    return taken


async def references(session, ids, combo):
    source = Sku.jst_bundle_code if combo else Sku.jst_id
    return dict((await session.execute(select(Sku.id, Sku.sku_code).join(Product).where(
        Sku.id.in_(ids), Sku.deleted_at.is_(None), Product.deleted_at.is_(None),
        Sku.status.in_(SKU_AVAILABLE_STATUSES), Product.status.in_(SKU_AVAILABLE_STATUSES),
        Sku.jst_enabled == 1, source.is_not(None), source != ""
    ))).all())


async def check_suggestions(session, form):
    hints = []
    for combo, lines in ((False, form.basic_items), (True, form.combo_items)):
        selected = [(n, line.suggestion) for n, line in enumerate(lines, 1) if line.suggestion]
        if not selected:
            continue
        valid = await references(session, [hint.reference_id for _, hint in selected], combo)
        for n, hint in selected:
            if valid.get(hint.reference_id) != hint.reference_code:
                raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "参考商品已变化或类型不符，请重新选择", 409)
            hints.append(dict(line=("组合" if combo else "基础") + f"商品第{n}行", code=hint.code,
                              reference=hint.reference_code))
    if hints:
        # The receipt is committed before the first call to upload attachments.
        if session.get_bind().dialect.name == "postgresql":
            await session.execute(text("SELECT pg_advisory_xact_lock(44027, 12101)"))
        taken = await taken_codes(session)
        for hint in hints:
            code = hint["code"].upper()
            if code in taken:
                raise AppError(ErrorCode.STATUS_NOT_ALLOWED,
                               f'{hint["line"]}推荐编码 {hint["code"]} 已存在或重复，请修改后重新确认', 409)
            taken.add(code)
    return hints
