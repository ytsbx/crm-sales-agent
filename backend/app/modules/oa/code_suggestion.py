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
from app.modules.product.service import SKU_AVAILABLE_STATUSES, choice_image_columns, reference_images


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


async def combo_sequence(session, reference, taken):
    """Only extend established zero-padded bundle series, never a quantity suffix."""
    match = re.fullmatch(r"([A-Za-z0-9]*[0-9]{3,}[A-Za-z]+)([0-9]{2,4})", reference)
    if not match:
        return None
    prefix, digits = match.groups()
    if re.search(r"(?:PCS?|PACK|SET|BOX|KG|ML|CM|MM|X)$", prefix, re.I):
        return None
    family = re.compile(re.escape(prefix) + r"([0-9]{%d})" % len(digits), re.I)
    rows = await session.execute(select(Sku.sku_code, Sku.name).where(
        Sku.sku_code.istartswith(prefix, autoescape=True),
        Sku.jst_bundle_code.is_not(None), Sku.jst_bundle_code != ""))
    numbers = set()
    bases = set()
    compositions = set()
    for code, name in rows:
        member = family.fullmatch(code)
        if not member:
            continue
        number = int(member[1])
        parts = re.split(r"[+＋]", name or "")
        if len(parts) < 2 or not parts[0].strip():
            return None
        # A family differing only in counts may encode the pack size.
        compositions.add(re.sub(r"[0-9０-９\s]+", "", "+".join(parts[1:])))
        bases.add(parts[0].strip())
        numbers.add(number)
    if len(bases) != 1 or len(compositions) < 2 or len(numbers) < 3 or min(numbers) != 1 or max(numbers) != len(numbers):
        return None
    occupied = numbers | {int(m[1]) for code in taken if (m := family.fullmatch(code))}
    highest = max(occupied)
    if 0 in occupied or highest != len(occupied) or highest + 1 >= 10 ** len(digits):
        return None
    return prefix + str(highest + 1).zfill(len(digits))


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


def _compact(value):
    return re.sub(r"[^a-z0-9\u3400-\u9fff]", "", normalize("NFKC", value or "").lower().replace("×", "x").replace("*", "x"))


def _name_score(query, name):
    if not name:
        return 0
    if query == name:
        return 1
    if min(len(query), len(name)) >= 2 and (query in name or name in query):
        return .7 + .25 * min(len(query), len(name)) / max(len(query), len(name))
    def pairs(s):
        return {s[i:i+2] for i in range(len(s)-1)}
    a, b = pairs(query), pairs(name)
    return 2 * len(a & b) / max(1, len(a) + len(b))


def _spec_score(size, spec, name):
    key = _compact(size)
    if key and key == _compact(spec):
        return 1
    if len(key) >= 2 and not any(c.isdigit() for c in key) and key in _compact(name):
        return .9
    numbers = re.findall(r"\d+(?:\.\d+)?", normalize("NFKC", size))
    if not numbers:
        return 0
    values = re.findall(r"\d+(?:\.\d+)?", normalize("NFKC", (spec or "") + " " + name))
    if not values:
        return 0
    return .8 if any(values[i:i+len(numbers)] == numbers for i in range(len(values))) else -.4


async def automatic_reference(session, name, size, customized, exclude):
    """Rank visible catalog items only; use history solely to skip occupied numbers."""
    query = _compact(name)
    if len(query) < 2 or not _compact(size):
        return None
    stmt = select(Sku.id, Sku.sku_code, Sku.name, Product.name, Sku.specification).join(Product).where(
        Sku.deleted_at.is_(None), Product.deleted_at.is_(None),
        Sku.status.in_(SKU_AVAILABLE_STATUSES), Product.status.in_(SKU_AVAILABLE_STATUSES),
        Sku.jst_enabled == 1, Sku.jst_id.is_not(None), Sku.jst_id != "")
    ranked = []
    for key, code, sku, product, spec in await session.execute(stmt):
        score = max(_name_score(query, _compact(value)) for value in (sku, product))
        if score < .55 or not next_code(code, set()):
            continue
        fit = _spec_score(size, spec, f"{sku or ''} {product}")
        score += .45 * fit + (.04 if code.upper().startswith("DZ") == customized else 0)
        ranked.append((score, key, code, sku or product, spec))
    if not ranked:
        return None
    taken = await taken_codes(session)
    taken.update(value.upper() for value in exclude)
    checked = set()
    for _, key, ref, title, spec in sorted(ranked, reverse=True):
        family = re.sub(r"[0-9]+", lambda m: "#" * len(m[0]), ref.upper(), count=1)
        if family in checked:
            continue
        checked.add(family)
        candidate = next_code(ref, taken)
        if candidate:
            photo, style, product = (await session.execute(
                select(Sku.source_image_url, *choice_image_columns()).join(Product).where(Sku.id == key)
            )).one()
            return dict(id=key, code=ref, name=title, spec=spec, suggested=candidate,
                        source_image_url=photo, reference_images=reference_images(style, product))
    return None
