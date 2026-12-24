"""只在读取时解析箱规关联。SKU 原值和人工清空标记优先，绝不回写聚水潭。"""
from collections import defaultdict
from decimal import Decimal
import re
import unicodedata
from types import SimpleNamespace

from sqlalchemy import select

from .model import Product, Sku
from .sku_sheet import FIELDS

INNER, OUTER = FIELDS[:3], FIELDS[3:6]


def values(row, keys):
    return tuple(getattr(row, k) for k in keys)


def complete(dims):
    return all(v is not None and v > 0 for v in dims)


def vacant(row, keys):
    marked = (row.manual_fields or {}).get("fields") or {}
    return all(getattr(row, k) is None and k not in marked for k in keys)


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
    if not vacant(row, INNER):
        return None
    source = sources.get((row.manual_fields or {}).get('packing_parent'))
    if source and not source.jst_bundle_code and family(row) == family(source) and complete(values(source, INNER)):
        return source


def resolve(row, parent, inner, plans, result):
    sources = {}
    if complete(inner) and vacant(row, INNER):
        result.update(zip(INNER, inner))
        sources['bulk'] = parent.sku_code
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
    if len(options) == 1:
        plan = options[0]
        label = parent.sku_code if use_parent else '同内箱'
        if outer_free:
            result.update(zip(OUTER, plan[:3]))
            sources['carton'] = label
        if qty_free and plan[3]:
            result['carton_qty'] = plan[3]
            sources['carton_qty'] = label
    elif len(options) > 1 and (outer_free or qty_free):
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


async def overlays(session, rows, grouped=None, *, main_items=None):
    bundles = [r for r in rows if r.jst_bundle_code]
    if grouped is None and bundles:
        from .bundles import _components_by_bundle
        grouped = await _components_by_bundle(session, bundles)
    grouped = grouped or {}
    ids = {c['sku_id'] for items in grouped.values() for c in items if c['sku_id']}
    lookup = {}
    if ids:
        lookup = {s.id:s for s in (await session.scalars(select(Sku).where(Sku.id.in_(ids)))).all()}
    links = {(r.manual_fields or {}).get('packing_parent') for r in [*rows, *lookup.values()]} - {None}
    sources = {s.id:s for s in (await session.scalars(live().where(Sku.id.in_(links)))).all()} if links else {}
    out, pending = {}, {}
    for row in rows:
        result, tub = derive(row, grouped.get(row.id, []), lookup)
        if main_items is not None and row.jst_bundle_code and not row.source_image_url:
            main_items[row.id] = tub or image_main(grouped.get(row.id, []), lookup)
        held = (row.manual_fields or {}).get('packing_hold') or {}
        if held:
            result['packing_held'] = [g for g in GROUPS if g in held and not any(
                k in ((row.manual_fields or {}).get('fields') or {}) for k in GROUPS[g])]
        out[row.id] = result
        parent = tub or linked_inner(row, sources)
        base = parent if parent and vacant(row, INNER) else row
        base = linked_inner(base, sources) or base
        pending[row.id] = (row, parent, values(base, INNER), result)
    sizes = {inner for _, _, inner, _ in pending.values() if complete(inner)}
    plans = defaultdict(set)
    if sizes:
        fields = [getattr(Sku,k) for k in FIELDS]
        stmt = live().with_only_columns(*fields, maintain_column_froms=True).where(
            fields[0].in_({dim[0] for dim in sizes}), *(f > 0 for f in fields[3:])).distinct()
        for record in (await session.execute(stmt)).all():
            plans[record[:3]].add(record[3:])
    for row, parent, inner, result in pending.values():
        resolve(row, parent, inner, plans, result)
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


def eligible(source, target):
    return (source.id != target.id and not target.jst_bundle_code and not source.jst_bundle_code
            and bool(family(source)[1]) and family(source) == family(target)
            and complete(values(source, INNER)) and vacant(target, INNER)
            and not (target.manual_fields or {}).get("packing_parent"))


GROUPS = {'bulk': INNER, 'carton': OUTER, 'carton_qty': ('carton_qty',)}


async def dependents(session, source):
    """同款直接关联和以该商品为主件的在售组合，不计独立维护的内箱。"""
    from .bundles import _components_by_bundle
    from .model import SkuBundleComponent, SkuIdentitySource
    if source.jst_bundle_code:
        return []
    peers = (await session.scalars(live().where(
        Sku.product_id == source.product_id, Sku.jst_bundle_code.is_(None)))).all()
    linked = [r for r in peers if vacant(r, INNER) and family(r) == family(source)
              and (r.manual_fields or {}).get('packing_parent') == source.id]
    roots = [source, *linked]
    codes = {r.sku_code for r in roots}
    ids = {r.id for r in roots}
    codes.update((await session.scalars(select(SkuIdentitySource.external_code).where(
        SkuIdentitySource.sku_id.in_(ids), SkuIdentitySource.system_type == 'JST',
        SkuIdentitySource.shop_id == '*', SkuIdentitySource.match_status.in_(('matched','renamed'))))).all())
    related = select(SkuBundleComponent.bundle_sku_id).where(SkuBundleComponent.component_code.in_(codes))
    bundles = [r for r in (await session.scalars(live().where(
        Sku.jst_bundle_code.is_not(None), Sku.id.in_(related)))).all() if vacant(r, INNER)]
    grouped = await _components_by_bundle(session, bundles)
    part_ids = {i['sku_id'] for items in grouped.values() for i in items if i['sku_id']}
    lookup = {s.id:s for s in (await session.scalars(select(Sku).where(Sku.id.in_(part_ids)))).all()} if part_ids else {}
    for row in bundles:
        _, main = derive(row, grouped.get(row.id, []), lookup)
        if main and main.id in ids:
            linked.append(row)
    return [{'code':r.sku_code, 'name':r.name, 'bundle':bool(r.jst_bundle_code)} for r in linked]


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
