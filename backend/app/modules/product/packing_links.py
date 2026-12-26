"""单品箱规按次选择，组合可跟随主品，包装资料不回写聚水潭。"""
from collections import defaultdict
from decimal import Decimal
from hashlib import sha256
import re
import unicodedata
from types import SimpleNamespace

from sqlalchemy import select

from .model import Product, Sku
from .packing_match import match_key, size_label
from .sku_sheet import FIELDS, version

INNER, OUTER = FIELDS[:3], FIELDS[3:6]
GROUPS = {'bulk': INNER, 'carton': OUTER, 'carton_qty': ('carton_qty',)}
_SPEC_FIELDS = ("length", "width", "height", "package_type", "standard_package", "material_attributes")
# 组合、手工关联和同内箱判断共用这组字段，避免读取整条商品档案。
PACKING_COLUMNS = (
    Sku.id, Sku.jst_bundle_code, Sku.source_image_url, Sku.manual_fields,
    Sku.sku_code, Sku.product_id, Sku.color, Sku.name, Sku.specification,
    Sku.material, Sku.unit, Sku.unit_net_weight, Sku.unit_gross_weight,
    *(getattr(Sku, key) for key in (*FIELDS, *_SPEC_FIELDS)),
)


def values(row, keys):
    return tuple(getattr(row, k) for k in keys)


def complete(dims):
    return all(v is not None and v > 0 for v in dims)


def vacant(row, keys):
    # 旧版对清空的箱规也留下人工标记。只对整组空白的箱规放行，净重等其它字段仍尊重标记。
    if keys in GROUPS.values():
        return all(getattr(row, k) is None for k in keys)
    marked = (row.manual_fields or {}).get("fields") or {}
    return all(getattr(row, k) is None and k not in marked for k in keys)


def release_empty_groups(row, edited):
    """手填替换该组旧快照；整组清空时同时释放人工值和固定状态。"""
    meta = dict(row.manual_fields or {})
    fields = dict(meta.get('fields') or {})
    held = dict(meta.get('packing_hold') or {})
    frozen = set(meta.get('packing_frozen') or [])
    edited = set(edited)
    released = []
    for group, keys in GROUPS.items():
        if not edited.intersection(keys):
            continue
        frozen.discard(group)
        if not vacant(row, keys):
            continue
        for key in keys:
            fields.pop(key, None)
        held.pop(group, None)
        released.append(group)
    if released or frozen != set(meta.get('packing_frozen') or []):
        if frozen:
            meta['packing_frozen'] = sorted(frozen)
        else:
            meta.pop('packing_frozen', None)
        if "fields" in meta:
            meta["fields"] = fields
        if "packing_hold" in meta:
            meta["packing_hold"] = held
        row.manual_fields = meta
    return released


def family(row):
    # 聚水潭部分花色只出现在商品名末尾，保留款号、尺寸、结构和材质。
    def normalize(text):
        text = re.sub(r'[;；\s]+', '', unicodedata.normalize('NFKC', text or '')).lower().replace('×', '*')
        color = re.sub(r'\s+', '', row.color or '').lower()
        return text.replace(color, '') if color and not re.search(r'\d', color) else text
    name = normalize(row.name)
    spec = normalize(row.specification)
    structural = tuple(k for k in ('塑料','不锈钢','铝合金','牛津布','加厚','保温','常规','单包','双层','三层','无盖','带盖','扇形','圆形','方形','定制') if k in name)
    size = re.findall(r'\d+(?:\.\d+)?(?:\*\d+(?:\.\d+)?){1,2}', name)
    if not spec and size and '浴桶' in name and '牛津布' in name:
        spec = name.split('牛津布')[0] + '牛津布'
    return row.product_id, spec or name, tuple(size), structural, row.material, row.unit


def same_family(a, b):
    if a.product_id != b.product_id:
        return False
    if family(a) == family(b):
        return True
    # 同款的花色有时只写在标题中。补充候选仍需核对结构、尺寸和已填的标配。
    if values(a, _SPEC_FIELDS) != values(b, _SPEC_FIELDS):
        return False
    key = match_key(a)
    return key is not None and key == match_key(b)


def batch_peer(source, target):
    """双向筛选同款单品；已填、空白、曾经关联均可按次选择。"""
    if (source.id == target.id or source.jst_bundle_code or target.jst_bundle_code
            or not family(source)[1] or not same_family(source, target)):
        return False
    # 旧规则在有独立规格栏时会忽略名称中的管型、款式版本等差别。
    def features(row):
        name = re.sub(r"\s+", "", unicodedata.normalize("NFKC", row.name or "")).lower().replace("号", "#")
        return re.findall(r"方管|圆管|扁管|椭圆管|一体|分体|真空|压缩|单包|双包|[a-z0-9]+版|\d+#", name)
    if features(source) != features(target):
        return False
    return all(a == b or a in (None, "", {}) or b in (None, "", {})
               for a, b in zip(values(source, _SPEC_FIELDS), values(target, _SPEC_FIELDS)))


def main_tub(parts, *, for_image=False):
    main = None
    for sku, qty in parts:
        name = sku.name or ''
        if for_image and re.fullmatch(r'(?:沐浴用品)?浴盐', name.strip()):
            continue
        # “浴桶【立体保温盖】”是盖子，“空气浴桶（含收纳袋+常规包装）”是主品。
        if re.match(r'^\d+#浴桶【立体保温盖】', name):
            continue
        name = re.sub(r'[（(]含收纳袋[+＋]常规包装[）)]$', '', name)
        if re.search(r'浴袋|保温盖|收纳袋', name) and not re.search(r'羽绒服|[+＋]|浴桶【|泡脚桶【', name):
            continue
        # 已核实的泡澡桶主品仅标为三角支架，不能将单卖支架一并纳入。
        tub = re.search(r'浴桶|泡澡桶|充气浴缸|泡脚桶|洗澡桶|泡浴桶', name) or (
            sku.sku_code == '3203FZYSG' and name.startswith('【三角支架】方形高低'))
        if main or qty != 1 or not tub or re.search(r'浴袋|保温盖|收纳袋|配件|支架单卖', name):
            return None
        main = sku
    return main if len(parts) > 1 else None


def derive(row, components, lookup):
    result = {}
    parts = [(lookup.get(c['sku_id']), Decimal(c['quantity'])) for c in components]
    if not parts or len({s.id for s, _ in parts if s}) != len(parts) or any(not s or s.jst_bundle_code or q <= 0 for s, q in parts):
        return result, None
    if vacant(row, ('unit_net_weight',)) and complete(s.unit_net_weight for s, _ in parts):
        result['unit_net_weight'] = sum(s.unit_net_weight * q for s, q in parts)
        result['computed_net'] = True
    return result, main_tub(parts)


def linked_inner(row, sources):
    seen = {row.id}
    while vacant(row, INNER):
        source = sources.get((row.manual_fields or {}).get('packing_parent'))
        if not source or source.id in seen or source.jst_bundle_code or not same_family(row, source):
            return None
        if complete(values(source, INNER)):
            return source
        seen.add(source.id)
        row = source
    return None


def resolve(row, parent, inner, plans, result, *, legacy=False):
    sources = {}
    if complete(inner) and vacant(row, INNER):
        result.update(zip(INNER, inner))
        sources['bulk'] = parent.sku_code
        result['packing_sources'] = sources
    if not complete(inner):
        return
    options = set(plans.get(inner, ()))
    use_parent = parent and values(parent, INNER) == inner and complete(values(parent, OUTER))
    if use_parent:
        # 主件有独立装箱方案时以主件为准，不从别的商品拼接装箱数。
        options = {values(parent, OUTER) + (parent.carton_qty,)}
    options = [p for p in options if all(getattr(row, k) in (None, v) for k, v in zip(FIELDS[3:], p))]
    outer_free = vacant(row, OUTER)
    qty_free = vacant(row, ('carton_qty',))
    if not outer_free and not complete(values(row, OUTER)):
        return
    if len(options) == 1 and (legacy or use_parent):
        plan = options[0]
        label = parent.sku_code if use_parent else '同内箱'
        if outer_free:
            result.update(zip(OUTER, plan[:3]))
            sources['carton'] = label
        if qty_free and plan[3]:
            result['carton_qty'] = plan[3]
            sources['carton_qty'] = label
    elif options and (outer_free or qty_free):
        result['packing_choices'] = sorted(options)
    if sources:
        result['packing_sources'] = sources


def live():
    return select(Sku).join(Product).where(Product.deleted_at.is_(None), Sku.available_for_sale())


def image_main(components, lookup):
    """图片可忽略浴盐等赠品，不改变箱规和重量的主件判定。"""
    parts = [(lookup.get(c['sku_id']), Decimal(c['quantity'])) for c in components]
    if not parts or any(not sku or sku.jst_bundle_code or qty <= 0 for sku, qty in parts):
        return None
    if len(parts) == 1:
        return parts[0][0]
    # 保持原组件数条件，避免去除赠品后误取唯一剩下的配件。
    return main_tub(parts, for_image=True)


async def _packing_rows(session, stmt, ids):
    # 一套可含多个独立子件。即使父级已分页，子件和关联来源仍可能超过驱动参数上限。
    rows = {}
    ids = list(ids)
    stmt = stmt.with_only_columns(*PACKING_COLUMNS, maintain_column_froms=True)
    for start in range(0, len(ids), 8000):
        batch = await session.execute(stmt.where(Sku.id.in_(ids[start:start + 8000])))
        rows.update((s.id, s) for s in batch)
    return rows


async def ancestors(session, rows):
    """切换时按层读取旧版原关联，中间款手填时阻断继承。"""
    sources = {}
    while rows:
        ids = {(r.manual_fields or {}).get('packing_parent') for r in rows
               if vacant(r, INNER)} - {None} - sources.keys()
        if not ids:
            break
        found = await _packing_rows(session, live(), ids)
        sources.update(found)
        rows = found.values()
    return sources


async def overlays(session, rows, grouped=None, *, main_items=None, legacy=False):
    """legacy 仅供停服切换时核对旧版显示结果使用。"""
    bundles = [r for r in rows if r.jst_bundle_code]
    lookup = {}
    if grouped is None and bundles:
        from .bundles import _components_by_bundle
        grouped = await _components_by_bundle(session, bundles, resolved=lookup)
    elif grouped:
        ids = {c['sku_id'] for items in grouped.values() for c in items if c['sku_id']}
        lookup = await _packing_rows(session, select(Sku), ids)
    grouped = grouped or {}
    sources = await ancestors(session, [*rows, *lookup.values()]) if legacy else {}
    out, pending = {}, {}
    for row in rows:
        result, tub = derive(row, grouped.get(row.id, []), lookup)
        if main_items is not None and row.jst_bundle_code and not row.source_image_url:
            main_items[row.id] = tub or image_main(grouped.get(row.id, []), lookup)
        held = (row.manual_fields or {}).get('packing_hold') or {}
        if held and (legacy or row.jst_bundle_code):
            result['packing_held'] = [g for g in GROUPS if g in held and complete(values(row, GROUPS[g])) and not any(
                k in ((row.manual_fields or {}).get('fields') or {}) for k in GROUPS[g])]
        out[row.id] = result
        parent = tub or (linked_inner(row, sources) if legacy else None)
        base = parent if parent and vacant(row, INNER) else row
        if legacy:
            base = linked_inner(base, sources) or base
        pending[row.id] = (row, parent, values(base, INNER), result)
    sizes = {inner for _, _, inner, _ in pending.values() if complete(inner)}
    plans = defaultdict(set)
    if sizes:
        fields = [getattr(Sku,k) for k in FIELDS]
        # 固化旧版自动值只为保留原商品显示，不能凭空新增一条同内箱推荐。
        stmt = live().with_only_columns(*fields, maintain_column_froms=True).where(
            fields[0].in_({dim[0] for dim in sizes}), *(f > 0 for f in fields[3:]),
            Sku.manual_fields['packing_frozen'].as_string().is_(None)).distinct()
        for record in (await session.execute(stmt)).all():
            plans[record[:3]].add(record[3:])
    for row, parent, inner, result in pending.values():
        resolve(row, parent, inner, plans, result, legacy=legacy)
    return out


async def view(session, sku):
    if not isinstance(sku, Sku):
        return sku
    extra = (await overlays(session, [sku]))[sku.id]
    return SimpleNamespace(**{**vars(sku), **extra}) if extra else sku


def edit_values(changes, extra):
    """编辑关联尺寸的一个边时保留另外两边，导入未变的关联值不转为手工值。"""
    result = dict(changes)
    for group in (INNER, OUTER):
        if set(group).intersection(changes) and all(k in extra for k in group):
            for k in group:
                result.setdefault(k, extra[k])
    return result


def _copy_snapshot(row):
    return (row.id, row.product_id, row.name, row.specification, row.color, row.material,
            row.unit, row.source_image_url, row.updated_at, version({
                "sku_code": row.sku_code, **{k: getattr(row, k) for k in FIELDS}
            }))


async def copy_candidates(session, source):
    """只在预览或确认内箱变更时查询。跨款候选永不进入读取时的自动关联。"""
    dims = values(source, INNER)
    if source.jst_bundle_code or not complete(dims):
        return {}
    key = match_key(source)
    if not key:
        return {}
    product = (await session.execute(select(
        Product.product_category_code, Product.style_category_code, Product.jst_style_code
    ).where(Product.id == source.product_id, Product.status == "active",
            Product.deleted_at.is_(None)))).one_or_none()
    if product is None:
        return {}
    group = (product.product_category_code, product.style_category_code, product.jst_style_code)
    if not all((s or "").strip() for s in group):
        return {}
    # 读取列值，避免复用会话内未勾选商品的过期实例而漏判冲突。
    stmt = live().with_only_columns(
        *PACKING_COLUMNS, Sku.jst_id, Sku.updated_at, Product.jst_style_code, maintain_column_froms=True,
    ).where(
        Product.product_category_code == product.product_category_code,
        Product.style_category_code == product.style_category_code,
        Product.status == "active", Sku.jst_bundle_code.is_(None),
    ).order_by(Sku.product_id, Sku.id)
    candidates = {}
    specs = values(source, _SPEC_FIELDS)
    source_snapshot = (group, specs, _copy_snapshot(source))
    for row in await session.execute(stmt):
        if row.id == source.id or values(row, _SPEC_FIELDS) != specs or match_key(row) != key:
            continue
        # 同一组中哪怕只有一条已录尺寸与当前值矛盾，也不推荐整组。
        if any(v is not None and v != d for v, d in zip(values(row, INNER), dims)):
            return {}
        flags = row.manual_fields or {}
        style = row.jst_style_code
        # 旧版固定后又手工清空时可能残留固定记录。空值上的人工标记证明已执行过清空。
        held = (flags.get("packing_hold") or {}).get("bulk")
        if (row.product_id == source.product_id or not (style or "").strip()
                or style.strip().casefold() == product.jst_style_code.strip().casefold()
                or not vacant(row, INNER) or flags.get("packing_parent")
                or (held and not set(INNER).intersection(flags.get("fields") or {}))):
            continue
        if warnings({**dict(zip(INNER, dims)), **{k: getattr(row, k) for k in FIELDS[3:]}}):
            continue
        snapshot = (source_snapshot, style, _copy_snapshot(row))
        candidates[row.id] = (row, {
            "style_code": style, "size_label": size_label(row),
            "copy_version": sha256(repr(snapshot).encode()).hexdigest(),
        })
    return candidates


async def dependents(session, source, *, main_items=None):
    """仅返回会跟随该主品的在售组合，同款单品互不跟随。"""
    from .bundles import _components_by_bundle
    from .model import SkuBundleComponent, SkuIdentitySource
    if source.jst_bundle_code:
        return []
    linked = []
    codes = {source.sku_code}
    codes.update((await session.scalars(select(SkuIdentitySource.external_code).where(
        SkuIdentitySource.sku_id == source.id, SkuIdentitySource.system_type == 'JST',
        SkuIdentitySource.shop_id == '*', SkuIdentitySource.match_status.in_(('matched','renamed'))))).all())
    related = select(SkuBundleComponent.bundle_sku_id).where(SkuBundleComponent.component_code.in_(codes))
    bundles = [r for r in (await session.scalars(live().where(
        Sku.jst_bundle_code.is_not(None), Sku.id.in_(related)))).all() if vacant(r, INNER)]
    lookup = {}
    grouped = await _components_by_bundle(session, bundles, resolved=lookup)
    for row in bundles:
        _, main = derive(row, grouped.get(row.id, []), lookup)
        if main and main.id == source.id:
            linked.append(row)
            if main_items is not None:
                main_items[row.id] = main
    return linked


def warnings(row):
    from math import prod
    result = []
    inner, outer = [[Decimal(str(row.get(k) or 0)) for k in fields] for fields in (INNER, OUTER)]
    if complete(inner) and complete(outer):
        if any(i > o for i,o in zip(sorted(inner), sorted(outer))):
            result.append('内箱尺寸超过外箱')
        elif row.get('carton_qty') and prod(inner)*row['carton_qty'] > prod(outer):
            result.append('按装箱数计算的内箱总体积超过外箱体积')
    if row.get('unit_gross_weight') and row.get('unit_net_weight') and Decimal(str(row['unit_gross_weight'])) < Decimal(str(row['unit_net_weight'])):
        result.append('单件毛重小于净重')
    return result
