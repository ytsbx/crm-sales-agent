"""按出库批次增量核算。只复用独立批次，跨单归集始终由原算法整组处理。"""
import asyncio
import json
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal

from sqlalchemy import BigInteger, String, case, delete, func, insert, select, text

from app.core.config import settings
from app.core.timebase import BUSINESS_TZ
from app.modules.shipment.model import JstShipment as S
from app.modules.shipment.outbound_cost import fee_codes
from app.modules.shipment.service import (
    _board_amounts, _board_filters, _board_source, _prepare_board_read, daily_fee_ids,
)
from .model import CustomerMarginFact as Fact

_BATCH = 1000
_MIN_WINDOW = 3000
_VERSION = 1  # 计算规则、依赖关系或输出格式变更时递增。
_RECHECK = timedelta(days=7)

# 仅用同库短期行版本做变化检测，不能拿原单时间当水位。xmin 配合 ctid
# 识别同事务多次修订；重建、逻辑恢复后的新表文件也使旧结果失效。
# 成员检查跨全部日期和负责人。新增关联单、共享运单或售后立即改走实时路径。
# sales_review 只在生成时查原文，改动 payload 必然改变原单版本，读取时不重复解析。
_SIGNATURES = """
WITH evidence AS (
  SELECT e.external_id,
         string_agg(concat_ws('/',e.id,e.xmin,e.ctid,
             CASE WHEN e.object_type='shipment_profit_review'
                  THEN e.last_seen_at >= :cutoff END), ',' ORDER BY e.id) AS versions,
         bool_or(e.object_type='pending_supply_due') AS pending
    FROM external_records e
   WHERE e.system_type='jushuitan' AND e.object_type IN
         ('shipment_profit_review','supply_profit_review','supply_order_paid_export',
          'pending_supply_due','source_only_profit_review','parcel_profit_review')
   GROUP BY e.external_id
)
SELECT s.id, md5(concat_ws('|', cast(:rules AS text), s.id,s.xmin,s.ctid,o.order_id,o.xmin,o.ctid,
       b.xmin,b.ctid,ev.versions)) AS signature
  FROM margin_visible v
  JOIN jst_shipments s ON s.id=v.id
  JOIN jst_orders o ON o.order_id=s.o_id
  LEFT JOIN jst_freight_bills b ON b.io_id=s.io_id
  LEFT JOIN evidence ev ON ev.external_id=cast(s.o_id AS text)
 WHERE s.status='Confirmed' AND s.o_id>0 AND s.io_date < :midnight
   AND trim(s.q_created)<>''
   AND coalesce(s.labels,'') NOT LIKE '%撤销发货%'
   AND o.q_original_order_id IS NULL AND o.q_service_parent_id IS NULL
   AND (:reading OR o.payload->>'sales_review' IS NULL) AND ev.pending IS NOT TRUE
   AND s.o_id NOT IN (SELECT o_id FROM jst_shipments WHERE o_id IS NOT NULL
                      GROUP BY o_id HAVING count(*)>1)
   AND coalesce(s.q_l_id,'') NOT IN (SELECT q_l_id FROM jst_shipments WHERE q_l_id<>''
                                     GROUP BY q_l_id HAVING count(*)>1)
   AND s.o_id NOT IN (SELECT q_original_order_id FROM jst_orders WHERE q_original_order_id IS NOT NULL)
   AND cast(s.o_id AS text) NOT IN (
       SELECT q_service_parent_id FROM jst_orders WHERE q_service_parent_id IS NOT NULL
       UNION ALL SELECT order_key FROM external_records WHERE system_type='jushuitan'
           AND object_type='order_after_sale' AND order_key IS NOT NULL)
   AND s.o_id NOT IN (SELECT business_id FROM audit_logs WHERE business_type='special_order_review'
                      AND business_id IS NOT NULL)
   AND (o.q_is_split='false' OR o.q_is_split IS NULL OR (
       o.q_is_split='true' AND s.shop_id<>'0' AND o.q_source_group<>''
       AND o.q_source_group NOT IN (SELECT q_source_group FROM jst_orders WHERE q_source_group<>''
                                    GROUP BY q_source_group HAVING count(*)>1)
       AND coalesce(o.q_split_receipt,'') NOT IN (SELECT q_split_receipt FROM jst_orders WHERE q_split_receipt<>''
                                     GROUP BY q_split_receipt HAVING count(*)>1)))
"""


async def available(session):
    return session.get_bind().dialect.name == "postgresql" and await session.scalar(
        text("SELECT to_regclass('customer_margin_facts') IS NOT NULL"))


async def _current(session, visible, now, *, reading=False):
    files = await session.scalar(text("""
        SELECT concat_ws('/',pg_relation_filenode('jst_shipments'),
            pg_relation_filenode('jst_orders'),pg_relation_filenode('jst_freight_bills'),
            pg_relation_filenode('external_records'))
    """))
    rules = json.dumps([_VERSION, files, settings.jst_shipment_offline_prefixes,
                        sorted(await fee_codes(session))], ensure_ascii=False)
    day = now.astimezone(BUSINESS_TZ).date()
    return (text(_SIGNATURES).bindparams(rules=rules, reading=reading, cutoff=now-timedelta(days=7),
                midnight=datetime.combine(day, time.min, BUSINESS_TZ))
            .columns(id=BigInteger, signature=String).add_cte(visible).cte("margin_current"))


async def _batch_query(session, stmt):
    # 大量排除条件使 PG 低估结果为 1 行，可能为每一单重复聚合全部凭证。
    # 仅这条批量比对语句优先用哈希或合并连接，随后恢复原计划设置。
    # 多个并行进程可能各自对相同凭证重复排序。仅在本语句合并扫描，限制排序内存。
    previous = (await session.execute(text("""
        SELECT current_setting('enable_nestloop'), current_setting('max_parallel_workers_per_gather'),
               current_setting('work_mem')
    """))).one()
    await session.execute(text("""
        SELECT set_config('enable_nestloop','off',true), set_config('max_parallel_workers_per_gather','0',true),
               set_config('work_mem','16MB',true)
    """))
    result = await session.execute(stmt)
    await session.execute(text("""
        SELECT set_config('enable_nestloop',:nest,true), set_config('max_parallel_workers_per_gather',:workers,true),
               set_config('work_mem',:memory,true)
    """), dict(nest=previous[0], workers=previous[1], memory=previous[2]))
    return result


def _encode(ship, amounts):
    net, first, refunds, costs, fees, personal, _, reports = amounts
    sid = ship.id
    data = dict(cost=costs.get(sid), fee=fees[sid])
    if sid in net:
        data["net"] = net[sid]
    if ship.o_id in first:
        if first[ship.o_id] != sid:
            raise ValueError("独立出库单首批不一致")
        data["first"] = True
    if sid in refunds:
        data["refund"] = refunds[sid]
    if sid in personal:
        data["personal"] = personal[sid]
    if sid in reports:
        report = reports[sid]
        data["report"] = {k: report[k] for k in (
            "product_gross", "company_return", "company_only", "adjustment") if k in report}
    return json.dumps(data, default=str, separators=(",", ":"))


def _money(value):
    return None if value is None else Decimal(value)


def restore(saved, amounts):
    net, first, refunds, costs, fees, personal, _, reports = amounts
    for ship, data in saved:
        sid = ship.id
        costs[sid], fees[sid] = _money(data["cost"]), _money(data["fee"])
        if "net" in data:
            net[sid] = Decimal(data["net"])
        if data.get("first"):
            first[ship.o_id] = sid
        if "refund" in data:
            refunds[sid] = Decimal(data["refund"])
        if "personal" in data:
            personal[sid] = tuple(map(_money, data["personal"]))
        if "report" in data:
            reports[sid] = {k: _money(v) if k in ("product_gross", "adjustment") else v
                            for k, v in data["report"].items()}


async def load(session, stmt, customer_id=None):
    """权限、日期、签名与结果在同一条 SQL 中判断。命中时不拉取原始单据。"""
    # 小范围直接核算更快，避免单日或个人报表为核对关联扫描全表。
    ids = stmt.with_only_columns(S.id)
    if not await session.scalar(ids.offset(_MIN_WINDOW - 1).limit(1)):
        ships = (await session.scalars(stmt.order_by(S.id))).all()
        return ships, ships, []
    now = datetime.now(UTC)
    visible = ids.cte("margin_visible")
    current = await _current(session, visible, now, reading=True)
    hits = (select(current.c.id, Fact.result).select_from(current)
            .join(Fact, Fact.shipment_id == current.c.id)
            .where(Fact.signature == current.c.signature,
                   Fact.checked_at.between(now - _RECHECK, now)).cte("margin_hits"))
    # 钻取时该客户的凭证详情必须从原始记录读取；其他独立单无需返回。
    live_row = hits.c.id.is_(None)
    if customer_id is not None:
        live_row = live_row | (S.customer_id == customer_id)
    query = (select(S.id, S.o_id, S.io_id, S.customer_id, S.sales_owner_id,
                    S.status, S.shop_id, S.shop_name, S.labels, S.io_date, S.order_type,
                    S.drp_co_id_from, S.so_id, S.pay_amount, S.buyer_paid_amount, S.amount_status,
                    S.free_amount, S.freight, S.q_created, S.q_currency, S.q_l_id,
                    S.raw_digest, S.updated_at, S.jst_modified,
                    case((live_row, S.raw)).label("raw"), hits.c.result).select_from(S)
             .join(visible, visible.c.id == S.id)
             .outerjoin(hits, hits.c.id == S.id).order_by(S.id))
    if customer_id is not None:
        query = query.where(live_row)
    ships, live, saved = [], [], []
    for row in await _batch_query(session, query):
        if row.result is None or customer_id is not None:
            live.append(row)
        else:
            data = json.loads(row.result)
            if data.get("excluded"):
                continue
            saved.append((row, data))
        ships.append(row)
    return ships, live, saved


async def sync(session, now):
    """全历史比较，只有新增、变化、到期和退出适用范围的批次需要写入。"""
    from .customer_margin import financials

    if not await session.scalar(text("SELECT pg_try_advisory_xact_lock(12126002)")):
        return None
    await _prepare_board_read(session)
    await session.execute(text("SET LOCAL max_parallel_workers_per_gather = 0"))
    visible = (select(S.id).select_from(_board_source()).where(*_board_filters(None, joined_order=True))
               .cte("margin_visible"))
    current = await _current(session, visible, now)
    changes = (select(func.coalesce(current.c.id, Fact.shipment_id), current.c.signature)
               .select_from(current.join(Fact, current.c.id == Fact.shipment_id, full=True))
               .where(current.c.signature.is_distinct_from(Fact.signature)
                      | ~Fact.checked_at.between(now - _RECHECK, now)))
    keys = (await _batch_query(session, changes)).all()
    for offset in range(0, len(keys), _BATCH):
        stamps = dict(keys[offset:offset + _BATCH])
        await session.execute(delete(Fact).where(Fact.shipment_id.in_(stamps)))
        ids = [sid for sid, stamp in stamps.items() if stamp is not None]
        if not ids:
            continue
        rows = (await session.scalars(select(S).where(S.id.in_(ids)).order_by(S.id))).all()
        excluded = await daily_fee_ids(session, rows)
        differences = {}
        amounts = await financials(session, [s for s in rows if s.id not in excluded],
                                   _board_amounts, differences=differences)
        if differences:
            raise ValueError("独立出库单存在跨单差异")
        facts = [dict(shipment_id=s.id, signature=stamps[s.id], checked_at=now,
                      result='{"excluded":true}' if s.id in excluded else _encode(s, amounts))
                 for s in rows]
        await session.execute(insert(Fact.__table__), facts)
        await asyncio.sleep(0)
    if len(keys) >= _BATCH:
        await session.execute(text("ANALYZE customer_margin_facts"))
    return len(keys)


async def refresh():
    from app.core.database import SessionLocal
    async with SessionLocal.begin() as session:
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        return await sync(session, datetime.now(UTC))
