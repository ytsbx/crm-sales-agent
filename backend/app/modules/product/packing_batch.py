"""同款包装维护：先核对本次范围，再在同一事务内写入独立的商品值。"""
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from types import SimpleNamespace

from sqlalchemy import select

from app.core.errors import AppError, ErrorCode
from . import packing_links as packing
from .model import Product, Sku


def conflict():
    raise AppError(ErrorCode.VERSION_CONFLICT, "商品或包装资料已变化，请刷新后重新核对", 409)


def changed_groups(row, payload):
    """编辑长、宽、高中的一项时，其他商品收到预览中的完整尺寸。"""
    for key, old in payload.expected_fields.items():
        try:
            if getattr(row, key) != (Decimal(old) if old is not None else None):
                conflict()
        except InvalidOperation:
            conflict()
    patch = payload.changes.model_dump(exclude_unset=True)
    result = {}
    for group, keys in packing.GROUPS.items():
        if not set(keys).intersection(patch):
            continue
        values = {k: patch.get(k, getattr(row, k)) for k in keys}
        if any(v is not None for v in values.values()) and not packing.complete(values.values()):
            if group == "carton_qty":
                raise AppError(ErrorCode.PARAM_ERROR, "装箱数请填写正整数，清空请留空", 422)
            label = "内箱" if group == "bulk" else "外箱"
            raise AppError(ErrorCode.PARAM_ERROR, f"{label}长、宽、高请全部填写正数，或全部清空", 422)
        result.update(values)
    return result


def version(row, operation, cross=None):
    # 同时绑定此次操作、商品身份及旧值。清空再重填为相同尺寸也要重新确认。
    state = (operation, row.id, row.product_id, row.sku_code, row.name, row.color,
             row.source_image_url, row.updated_at, row.specification, row.material, row.unit,
             packing.values(row, packing.FIELDS), packing.values(row, packing._SPEC_FIELDS),
             row.manual_fields, cross)
    return sha256(repr(state).encode()).hexdigest()


async def prepare(session, sku_id, payload):
    """预览不加锁、不写入。确认时按产品、SKU 的统一锁序重新读取并验证。"""
    preview = payload.targets is None
    chosen = {t.id: t.version for t in payload.targets or []}
    if sku_id in chosen or len(chosen) != len(payload.targets or []):
        raise AppError(ErrorCode.PARAM_ERROR, "请勿重复选择商品", 422)
    stmt = packing.live().order_by(Sku.id).execution_options(populate_existing=True)
    if preview:
        source_product = select(Sku.product_id).where(Sku.id == sku_id).scalar_subquery()
        stmt = stmt.where(Sku.product_id == source_product)
    else:
        ids = [sku_id, *chosen]
        products = select(Product.id).where(Product.id.in_(
            select(Sku.product_id).where(Sku.id.in_(ids))
        )).order_by(Product.id).with_for_update()
        locked = (await session.scalars(products)).all()
        stmt = stmt.where(Sku.product_id.in_(locked), Sku.id.in_(ids)).with_for_update(of=Sku)
    rows = {r.id: r for r in (await session.scalars(stmt)).all()}
    source = rows.pop(sku_id, None)
    if not source or source.jst_bundle_code or (not preview and set(rows) != set(chosen)):
        conflict()
    patch = changed_groups(source, payload)
    operation = tuple((k, None if v is None else Decimal(v).normalize()) for k, v in patch.items())
    baseline = version(source, operation)
    if not preview and baseline != payload.baseline:
        conflict()
    peers = [row for row in rows.values() if packing.batch_peer(source, row)
             and any(getattr(row, k) != v for k, v in patch.items())]
    # 跨款只复制完整内箱，不传外箱和装箱数，也不允许跨款清空。
    inner = {k: patch[k] for k in packing.INNER if k in patch}
    copies = {}
    if inner and packing.complete(inner.values()) and (preview or len(peers) != len(chosen)):
        proposed = SimpleNamespace(**{**vars(source), **patch})
        copies = await packing.copy_candidates(session, proposed)
    if preview:
        meta = {source.id: {"version": baseline}}
        for row in peers:
            meta[row.id] = {"version": version(row, baseline)}
        for key, (row, info) in copies.items():
            meta[key] = {"style_code": info["style_code"], "size_label": info["size_label"],
                         "version": version(row, baseline, info["copy_version"])}
        return source, peers, copies, patch, meta
    peer_ids = {r.id for r in peers}
    for key, expected in chosen.items():
        if key not in peer_ids and key not in copies:
            conflict()
        cross = copies[key][1]["copy_version"] if key in copies else None
        if expected != version(rows[key], baseline, cross):
            conflict()
    return source, [(row, inner if row.id in copies else patch) for row in rows.values()], patch
