"""归档聚胜算订单利润原始凭证。仅写独立来源记录，事务由调用方管理。"""
from datetime import UTC, datetime, timedelta
import re

import profit_compare as pc
from supply_profit import KIND, complete_batch


def _identity(key, target, channel):
    from app.modules.shipment.service import _digest

    ship, actual, tracking, day = target
    if actual != channel or str(ship.o_id) != key or not ship.shop_id or not ship.io_id:
        raise ValueError('渠道或订单身份不符')
    pc.check_currency({}, ship)
    raw = ship.raw or {}
    columns = dict(o_id=key, io_id=ship.io_id, shop_id=ship.shop_id, l_id=tracking,
                   drp_co_id_from=ship.drp_co_id_from, order_type=ship.order_type, status='Confirmed')
    for name, expected in columns.items():
        if raw.get(name) not in (None, '') and str(raw[name]).strip() != str(expected):
            raise ValueError('出库原文与订单身份不符')
    # 历史行 raw_digest 可为空，重新摘要可在 ORM 原地刷新前固定查询时的明细。
    return (ship.id, ship.io_id, ship.shop_id, ship.drp_co_id_from, ship.order_type,
            ship.raw_digest, _digest(raw), tracking, day)


async def _recheck(session, keys, captured):
    from sqlalchemy import select
    from app.modules.integration.model import ExternalRecord as E
    from app.modules.order.jst_order_store import JstOrder as O
    from app.modules.shipment.model import JstShipment as S

    ids = sorted(map(int, keys))
    # 仅在网页读取结束后短暂锁定核对的原单及出库。刷新同一会话的旧 ORM 对象。
    stmt = (select(S).join(O, O.order_id == S.o_id)
            .where(S.o_id.in_(ids), S.status == 'Confirmed',
                   S.updated_at <= captured, O.synced_at <= captured)
            .order_by(S.o_id, S.id).with_for_update(read=True, of=(S, O))
            .execution_options(populate_existing=True))
    ships = list(await session.scalars(stmt))
    if [s.o_id for s in ships] != ids:
        raise ValueError('原单或出库已变化，需重新查询')
    changed = await session.scalar(select(E.id).where(
        E.system_type == 'jushuitan', E.object_type == 'order_after_sale',
        E.order_key.in_(list(keys)), E.last_seen_at > captured).limit(1))
    if changed is not None:
        raise ValueError('售后已更新，需重新查询')
    skipped = {}
    current = await pc.scope(session, ids, skipped=skipped)
    if skipped or set(current) != set(keys):
        raise ValueError('订单超出核查范围')
    return current


async def save_evidence(session, channel, targets, rows, captured):
    """以查询开始时间防止覆盖新凭证。整批先验证，返回本事务中实际写入的内部单号。"""
    from sqlalchemy.dialects.postgresql import insert
    from app.modules.integration.model import ExternalRecord as E
    from app.modules.erp.collection import record_digest

    now = datetime.now(UTC)
    if (not isinstance(captured, datetime) or captured.utcoffset() is None
            or not now - timedelta(days=7) <= captured <= now):
        raise ValueError('采集时间无效或已过期')
    if (channel not in ('供销', '线下', '定制') or not 1 <= len(targets) <= 25
            or not complete_batch(rows, targets)
            or not all(re.fullmatch('[1-9][0-9]{0,17}', k) for k in targets)):
        raise ValueError('渠道、批次或单号不完整')
    before = {k: _identity(k, v, channel) for k, v in targets.items()}
    current = await _recheck(session, targets.keys(), captured)
    verified = {}
    for row in rows:
        key = row['oid']
        target = current[key]
        if _identity(key, target, channel) != before[key]:
            raise ValueError('订单或出库身份已变化')
        try:
            verified[key] = pc.live_report(row, target, require_cost=False)
        except (TypeError, AttributeError) as exc:
            raise ValueError('来源凭证格式无效') from exc

    saved = []
    for key in sorted(verified):
        ship, _, _, day = current[key]
        payload = dict(verified[key], outbound=str(ship.io_id), shipmentDay=str(day))
        record = dict(system_type='jushuitan', object_type=pc.SAMPLE_KIND if payload.get('zeroSample') else KIND, shop_id=ship.shop_id,
                      external_id=key, dedupe_key=key, currency='CNY', payload=payload)
        digest = record_digest(record)
        stmt = insert(E).values(**record, raw_digest=digest, first_seen_at=captured,
                                last_seen_at=captured, collected_count=1)
        stmt = stmt.on_conflict_do_update(
            constraint='uq_external_records_dedupe',
            set_=dict(payload=payload, raw_digest=digest, last_seen_at=captured,
                      collected_count=E.collected_count + 1),
            where=(E.last_seen_at < captured) & (E.external_id == key) & (E.currency == 'CNY')
        ).returning(E.id)
        if await session.scalar(stmt) is not None:
            saved.append(key)
    return saved
