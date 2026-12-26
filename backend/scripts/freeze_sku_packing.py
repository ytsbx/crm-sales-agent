"""同款改为按次勾选前的一次性切换。仅限旧服务和同步任务停写时执行。

在 backend 目录使用新版代码运行 python -m scripts.freeze_sku_packing 预览。
核准本次预览后，加 --apply --confirm <预览摘要> 执行。禁止作为定时任务运行。
"""
import argparse
import asyncio
from collections import Counter
from datetime import UTC, datetime
from hashlib import sha256
import json
from types import SimpleNamespace

from sqlalchemy import select, text

from app.core.audit import AuditLog, write_audit
from app.modules.product import packing_links as packing
from app.modules.product.bundles import _components_by_bundle
from app.modules.product.field_overrides import mark_manual_override
from app.modules.product.master import require_local_editable
from app.modules.product.model import Product, Sku


_ACTION = "freeze_sku_packing_v1"
_FIELDS = (*packing.FIELDS, "unit_net_weight", "unit_gross_weight")


def _display(row, extra):
    return tuple(extra.get(k, getattr(row, k)) for k in _FIELDS)


async def _catalog(session):
    stmt = (select(Sku).join(Product).where(Product.deleted_at.is_(None), Sku.in_catalog())
            .order_by(Sku.id).execution_options(populate_existing=True))
    return (await session.scalars(stmt)).all()


async def _read(session, rows, *, legacy):
    result = {}
    for pos in range(0, len(rows), 2000):
        result.update(await packing.overlays(session, rows[pos:pos + 2000], legacy=legacy))
    return result


async def _snapshot(session, rows, old):
    """在内存中先固化普通单品，再判断组合中哪些值仍能由真实主品提供。"""
    projected = {r.id: SimpleNamespace(**vars(r)) for r in rows}
    patches = {}
    kits = [r for r in rows if r.jst_bundle_code]
    grouped = {}
    for pos in range(0, len(kits), 2000):
        grouped.update(await _components_by_bundle(session, kits[pos:pos + 2000]))
    for row in sorted(rows, key=lambda r: bool(r.jst_bundle_code)):
        if (row.manual_fields or {}).get("packing_frozen"):
            raise ValueError("已有切换快照但缺少完成记录，请先核实历史操作")
        expected = old[row.id]
        current = projected[row.id]
        inherited = {}
        if row.jst_bundle_code:
            inherited, main = packing.derive(current, grouped.get(row.id, []), projected)
            base = main if main and packing.vacant(current, packing.INNER) else current
            # 手选外箱方案不影响展示值，只有主品的直接继承需要在此处计算。
            packing.resolve(current, main, packing.values(base, packing.INNER), {}, inherited)
        fields = {}
        for key in packing.FIELDS:
            if key not in expected or inherited.get(key) == expected[key]:
                continue
            if getattr(row, key) is not None or expected[key] <= 0:
                raise ValueError(f"{row.sku_code} 旧显示值无法安全保留")
            fields[key] = expected[key]
            setattr(current, key, expected[key])
        if _display(current, inherited) != _display(row, expected):
            raise ValueError(f"{row.sku_code} 切换前后展示不一致，已中止")
        detach = not row.jst_bundle_code and bool(
            {"packing_parent", "packing_hold"}.intersection(row.manual_fields or {}))
        if fields or detach:
            await require_local_editable(session, row, fields)
            patches[row.id] = fields
    return patches


async def freeze(session, *, confirm=None):
    """默认纯读取。调用方提供独立事务，任何异常均须回滚。"""
    if session.get_bind().dialect.name == "postgresql":
        if confirm is None:
            await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        else:
            await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
            await session.execute(text(
                "LOCK TABLE products, skus, sku_bundle_components, sku_identity_sources, "
                "sku_field_authorities IN SHARE ROW EXCLUSIVE MODE NOWAIT"))
    done = await session.scalar(select(AuditLog.id).where(
        AuditLog.business_type == "sku_packing", AuditLog.business_id == 0,
        AuditLog.action == _ACTION).limit(1))
    if done:
        # 不能因重复执行把新版用户已经主动清空的字段再次补上。
        return {"status": "already_applied", "changed": 0}

    rows = await _catalog(session)
    old = await _read(session, rows, legacy=True)
    patches = await _snapshot(session, rows, old)
    expected = {r.id: _display(r, old[r.id]) for r in rows}
    fingerprint = sha256()
    counts = Counter()
    for row in rows:
        patch = patches.get(row.id)
        item = (row.id, row.sku_code, row.product_id, row.jst_bundle_code,
                packing.values(row, _FIELDS), row.manual_fields, expected[row.id], patch)
        fingerprint.update(json.dumps(item, sort_keys=True, default=str).encode())
        if patch is not None:
            counts["bundle" if row.jst_bundle_code else "single"] += 1
            counts.update(g for g, keys in packing.GROUPS.items() if set(keys).intersection(patch))
    summary = {"rows": len(rows), "changed": len(patches),
               "counts": dict(counts), "digest": fingerprint.hexdigest()}
    if confirm is None:
        return {"status": "preview", **summary}
    if confirm != summary["digest"]:
        raise ValueError("预览摘要不一致，请重新预览和确认")

    now = datetime.now(UTC)
    async with session.begin_nested():
        for row in rows:
            if row.id not in patches:
                continue
            fields = patches[row.id]
            meta = dict(row.manual_fields or {})
            before = {"packing_parent": meta.get("packing_parent"), "packing_hold": meta.get("packing_hold"),
                      "values": dict.fromkeys(fields), "sources": old[row.id].get("packing_sources", {})}
            if not row.jst_bundle_code:
                meta.pop("packing_parent", None)
                meta.pop("packing_hold", None)
            if fields:
                meta["packing_frozen"] = sorted(g for g, keys in packing.GROUPS.items()
                                                if set(keys).intersection(fields))
            row.manual_fields = meta
            for key, value in fields.items():
                setattr(row, key, value)
                mark_manual_override(row, key, user_id=None, at=now)
            await write_audit(session, operator_id=None, source="SYSTEM", action=_ACTION,
                              business_type="sku", business_id=row.id, before=before,
                              after={"values": fields, "packing_frozen": meta.get("packing_frozen")})
        await session.flush()
        updated = await _catalog(session)
        visible = await _read(session, updated, legacy=False)
        if expected != {r.id: _display(r, visible[r.id]) for r in updated}:
            raise ValueError("核对未通过，切换后展示值发生变化，已中止")
        await write_audit(session, operator_id=None, source="SYSTEM", action=_ACTION,
                          business_type="sku_packing", business_id=0, after=summary)
        await session.flush()
    return {"status": "verified", **summary}


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--confirm", help="经核准的预览摘要")
    args = parser.parse_args()
    if args.apply != (args.confirm is not None) or args.apply and not args.confirm:
        parser.error("正式写入需要同时指定 --apply 及 --confirm <预览摘要>")
    from app.core.database import SessionLocal
    async with SessionLocal.begin() as session:
        report = await freeze(session, confirm=args.confirm)
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
