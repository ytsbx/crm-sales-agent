"""Optional hints for OA reviewers. Never create a SKU or bind a quote."""
import re
from os.path import commonprefix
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


def series_hint(reference, combo, rows, parts, taken, exclude):
    """Infer only a two-digit run proven by catalog members. History can veto, never seed it."""
    def stop(reason):
        return dict(code=None, reason=reason)

    if not re.fullmatch(r"[A-Za-z0-9]{3,62}[0-9]{2}", reference):
        return stop("无法区分款号、规格和序号")
    prefix = reference[:-2]
    if re.search(r"(?:PCS?|PACK|SET|BOX|KG|ML|CM|MM|X)$", prefix, re.I):
        return stop("末尾数字可能表示数量或尺寸")
    family = re.compile(re.escape(prefix) + r"[0-9]{2}", re.I)
    group = [r for r in rows if family.fullmatch(r.sku_code)]
    if not any(r.sku_code == reference for r in group):
        return stop("参考商品已变化")
    first = group[0]
    if (not first.style or not first.category or any(
            r.product_id != first.product_id or r.category != first.category or r.style != first.style or bool(r.bundle) != combo or
            not r.sku_code.startswith(prefix) or not r.enabled or not r.name
            for r in group)):
        return stop("同前缀商品的款号、分类、类型或启用状态不一致")
    numbers = sorted(int(r.sku_code[-2:]) for r in group)
    if len(group) < 3 or numbers != list(range(1, len(group)+1)):
        return stop("同系列未找到从 01 开始的至少三个连续编号")
    if combo:
        main = prefix[2:]
        if not prefix.startswith("99") or not any(
                r.sku_code == main and r.product_id == first.product_id and r.enabled and not r.bundle
                for r in rows):
            return stop("未能核实组合编码与主商品的对应关系")
        bases = set()
        accessory_names = set()
        variants = set()
        for r in group:
            components = parts.get(r.id, {})
            base, sep, accessories = normalize("NFKC", r.name).partition("+")
            if (not sep or not accessories.strip() or not base.strip() or
                    components.get(main) != 1 or len(components) < 2 or
                    any(q is None or q <= 0 for q in components.values())):
                return stop("主商品或配件明细不完整")
            bases.add(_compact(base))
            accessory_names.add(re.sub(r"[0-9]+", "", _compact(accessories)))
            variants.add(frozenset(components))
        if len(bases) != 1 or not all(bases) or len(variants) < 2 or len(accessory_names) < 2:
            return stop("主商品名称不一致，或仅有包装数量差异")
        rule = f"组合前缀 99 + 主商品 {main} + 两位序号"
    else:
        names = [_compact(r.name) for r in group]
        # A repeating part after a colour/variant label can encode a component
        # (e.g. odd footstools, even sofa bodies), not a free serial.
        components = {re.sub(r"【[^】]*】", "", r.name).strip() for r in group}
        if 1 < len(components) < len(group):
            return stop("同款存在交替出现的不同部件，无法确定下一编号")
        if (prefix != first.style or len(commonprefix(names)) < 5 or
                len(set(names)) < 3 or any(re.search(r"\d", normalize("NFKC", r.name)) for r in group)
                or len({r.specification or "" for r in group}) != 1):
            return stop("无法确认尾号与商品规格、型号或包装数量无关")
        rule = f"款号 {prefix} + 两位序号"
    last = numbers[-1]
    if any(family.fullmatch(c) and int(c[-2:]) not in numbers for c in taken):
        return stop("历史记录或其他申请中还有同系列编码，无法确认下一个序号")
    pending = {int(c[-2:]) for c in exclude if family.fullmatch(c)}
    if pending and sorted(pending) != list(range(last+1, last+1+len(pending))):
        return stop("本次申请中的同系列编号不连续")
    following = last + 1 + len(pending)
    if following > 99:
        return stop("两位序号已用完")
    candidate = f"{prefix}{following:02d}"
    if candidate.upper() in taken:
        return stop("建议编码已被占用")
    note = f"，本次申请已使用至 {following-1:02d}" if pending else ""
    return dict(code=candidate, reason=f"{rule}。同系列从 {prefix}01 连续到 {prefix}{last:02d}{note}，建议使用 {candidate}",
                main_code=main if combo else None)


def catalog_columns():
    from sqlalchemy import and_
    return (Sku.id, Sku.sku_code, Sku.name, Sku.specification, Sku.product_id,
            Product.jst_style_code.label("style"), Product.product_category_code.label("category"),
            Sku.jst_bundle_code.label("bundle"), and_(
                Sku.deleted_at.is_(None), Product.deleted_at.is_(None), Sku.jst_enabled == 1,
                Product.status.in_(SKU_AVAILABLE_STATUSES), Sku.status.in_(SKU_AVAILABLE_STATUSES),
                Sku.jst_bundle_code.is_not(None) | (Sku.jst_id.is_not(None) & (Sku.jst_id != "")),
            ).label("active"), Sku.manual_fields)


async def catalog_rows(session, condition):
    from types import SimpleNamespace
    rows = await session.execute(select(*catalog_columns()).join(Product).where(condition))
    return [SimpleNamespace(**r._mapping, enabled=r.active and "crm_code" not in (r.manual_fields or {})) for r in rows]


async def recommend_series(session, code, combo, exclude):
    prefix = code[:-2]
    if len(prefix) < 3:
        return dict(code=None, reason="无法识别商品系列")
    condition = Sku.sku_code.istartswith(prefix, autoescape=True)
    if combo:
        condition |= Sku.sku_code == prefix[2:]
    rows = await catalog_rows(session, condition)
    parts = {}
    if combo:
        stmt = select(SkuBundleComponent).where(SkuBundleComponent.bundle_sku_id.in_([r.id for r in rows]))
        for p in await session.scalars(stmt):
            parts.setdefault(p.bundle_sku_id, {})[p.component_code] = p.quantity
    return series_hint(code, combo, rows, parts, await taken_codes(session), exclude)


async def automatic_combo(session, main_code, exclude):
    """Use a real bundle from this main SKU's series, never a nearby code."""
    if not re.fullmatch(r"[a-zA-Z0-9]{3,60}", main_code):
        return None
    prefix = "99" + main_code.upper()
    ref = (await session.execute(select(Sku.id, Sku.sku_code).where(
        Sku.sku_code.ilike(prefix + "01"), Sku.jst_bundle_code.is_not(None)
    ))).one_or_none()
    if not ref:
        return None
    hint = await recommend_series(session, ref.sku_code, True, exclude)
    if not hint["code"] or hint["main_code"].upper() != main_code.upper():
        return None
    return dict(id=ref.id, code=ref.sku_code, suggested=hint["code"])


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
    rows = await session.execute(select(Sku.id, Sku.sku_code, Sku.manual_fields).join(Product).where(
        Sku.id.in_(ids), Sku.deleted_at.is_(None), Product.deleted_at.is_(None),
        Sku.status.in_(SKU_AVAILABLE_STATUSES), Product.status.in_(SKU_AVAILABLE_STATUSES),
        Sku.jst_enabled == 1, source.is_not(None), source != ""
    ))
    return {key: code for key, code, fields in rows if "crm_code" not in (fields or {})}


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
        # A basic suggestion can be the main SKU in a combined application.
        main_codes = {normalize("NFKC", item.primary_product_code).strip().upper()
                      for item in form.combo_items}
        # The receipt is committed before the first call to upload attachments.
        if session.get_bind().dialect.name == "postgresql":
            await session.execute(text("SELECT pg_advisory_xact_lock(44027, 12101)"))
        taken = await taken_codes(session)
        for hint in hints:
            code = hint["code"].upper()
            if code in taken or (hint["line"].startswith("组合") and code in main_codes):
                raise AppError(ErrorCode.STATUS_NOT_ALLOWED,
                               f'{hint["line"]}推荐编码 {hint["code"]} 已存在或重复，请更换编码', 409)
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
    rows = await catalog_rows(session, Sku.jst_bundle_code.is_(None))
    ranked = []
    for row in rows:
        if not row.enabled or row.sku_code.upper().startswith("DZ") != customized:
            continue
        title = _compact(row.name)
        score = _name_score(query, title)
        fit = _spec_score(size, row.specification, row.name or "")
        if score >= .7 and fit >= .8:
            ranked.append((score + .45 * fit, row))
    if not ranked:
        return None
    ranked.sort(key=lambda pair: pair[0], reverse=True)
    best, ref = ranked[0]
    if any(r.product_id != ref.product_id or r.sku_code[:-2] != ref.sku_code[:-2]
           for score, r in ranked[1:] if best - score < .1):
        return None
    # Never switch to a less relevant product just because its series is easier to extend.
    hint = await recommend_series(session, ref.sku_code, False, exclude)
    photo, style, product = (await session.execute(
        select(Sku.source_image_url, *choice_image_columns()).join(Product).where(Sku.id == ref.id)
    )).one()
    return dict(id=ref.id, code=ref.sku_code, name=ref.name, spec=ref.specification,
                suggested=hint["code"], reason=hint["reason"],
                source_image_url=photo, reference_images=reference_images(style, product))
