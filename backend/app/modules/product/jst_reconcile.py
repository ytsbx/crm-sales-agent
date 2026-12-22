"""Recheck CRM's linked SKUs and bundles independently of the incremental cursor."""
import json
import logging

from sqlalchemy import select

from app.core.audit import write_audit
from app.core.database import SessionLocal
from app.modules.product.jst_sync import _read_catalog
from app.modules.product.model import Sku, SkuIdentitySource as Source

log = logging.getLogger(__name__)


async def lookup(codes, kind):
    return await _read_catalog('--kind', kind, '--check-codes', json.dumps(codes, ensure_ascii=False))


async def checked(reader, codes):
    return validate_identities(await reader(codes), codes)


def validate_identities(rows, codes):
    result = {}
    if not isinstance(rows, list):
        raise ValueError('商品核对返回异常')
    for row in rows:
        code, uid, state = row['sku_id'], row['autoid'], row['enabled']
        if (code not in codes or code in result or not (str(uid or '').isdigit() or uid == code)
                or type(state) is not int or state not in (-1, 0, 1)):
            raise ValueError('商品核对身份或状态异常')
        result[code] = (str(uid), state)
    return result


def scope(kind):
    key, other = (Sku.jst_id, Sku.jst_bundle_code) if kind == 'sku' else (Sku.jst_bundle_code, Sku.jst_id)
    return (select(Sku.id, Sku.sku_code, key, Source.last_seen_at, Sku.status, Sku.jst_enabled)
            .join(Source, Source.sku_id == Sku.id)
            .where(Sku.deleted_at.is_(None), key.is_not(None),
                   other.is_(None), ((Sku.status == 'active') & (Sku.jst_enabled == 1)) |
                   ((Sku.status == 'disabled') & Sku.jst_enabled.in_((-1, 0, 1))),
                   Source.system_type == 'JST', Source.shop_id == '*', Source.match_status == 'matched',
                   Source.external_code == Sku.sku_code).order_by(Sku.id))


async def reconcile_catalog(*, sessions=SessionLocal, reader=None, dry_run=False, kind='sku'):
    if kind not in ('sku', 'bundle'):
        raise ValueError('未知商品类型')
    if reader is None:
        from functools import partial
        reader = partial(lookup, kind=kind)
    async with sessions() as session:
        initial = (await session.execute(scope(kind))).all()
    eligible = [r for r in initial if r[1].strip() and ',' not in r[1]]
    report = dict(kind=kind, checked=len(eligible), skipped=len(initial)-len(eligible), conflicts=[], disabled=[], candidates=[])
    pending = []
    control = None
    for offset in range(0, len(eligible), 50):
        batch = eligible[offset:offset+50]
        found = await checked(reader, [r[1] for r in batch])
        for row in batch:
            _, code, uid, _, status, enabled = row
            if code in found and found[code][0] != uid:
                report['conflicts'].append(code)
            elif found.get(code) == (uid, 1):
                control = (code, uid)
            elif status == 'disabled' and found.get(code) == (uid, enabled):
                continue
            else:
                pending.append((row, found.get(code)))
    # Never infer a mass delisting from loss of access or a changed query scope.
    if pending and (not control or len(pending) > max(1, len(eligible)//20)):
        raise ValueError('聚水潭商品差异异常，已暂停自动停用，请检查授权和返回范围')
    confirmed = []
    for row, expected in pending:
        code = row[1]
        if (await checked(reader, [code])).get(code) != expected:
            report['conflicts'].append(code)
            continue
        probe = await checked(reader, [control[0], code])
        if probe.get(control[0]) != (control[1], 1) or probe.get(code) != expected:
            raise ValueError('商品核对结果不一致，本轮未更新')
        confirmed.append((row, expected))
        report['candidates'].append(code)
    if confirmed and not dry_run:
        async with sessions() as session:
            for row, expected in confirmed:
                sku_id, code, uid, _, status, enabled = row
                current = (await session.execute(scope(kind).where(Sku.id == sku_id).with_for_update())).one_or_none()
                if current != row:
                    report['conflicts'].append(code)
                    continue
                sku = await session.get(Sku, sku_id)
                sku.status = 'jst_missing' if expected is None else 'disabled'
                # Absence blocks local new business only. Never invent an ERP status.
                if expected is not None:
                    sku.jst_enabled = expected[1]
                await write_audit(session, operator_id=None, action='jst_catalog_disable',
                                  business_type='sku', business_id=sku_id, source='SYSTEM',
                                  before=dict(status=status, jst_enabled=enabled),
                                  after=dict(status=sku.status, code=code, uid=uid,
                                             reason='missing' if expected is None else 'inactive',
                                             jst_enabled=sku.jst_enabled))
                report['disabled'].append(code)
            await session.commit()
    log.info('聚水潭商品核对 %s', report)
    return report
