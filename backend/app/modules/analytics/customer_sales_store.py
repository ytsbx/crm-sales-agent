"""按出库单持久化独立成交行。当前可见性、特殊单和费用商品始终按查询时的数据判断。"""
import asyncio
from datetime import timedelta
from types import SimpleNamespace

from sqlalchemy import Text, and_, cast, delete, func, insert, literal, null, or_, select, text
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.orm import aliased

from app.core.config import settings
from app.core.errors import AppError
from app.core.timebase import now_business
from app.modules.integration.model import ExternalRecord
from app.modules.order.distribution_evidence import KIND, SYSTEM
from app.modules.order.jst_order_store import JstOrder
from app.modules.shipment.model import JstShipment
from app.modules.shipment.outbound_cost import daily_fee_item
from app.modules.shipment.service import BOARD_VOID_STATUSES

from .customer_orders import is_distribution_shipment
from .customer_product_sales import _check_currency, _lines, _live_rows
from .model import CustomerSaleLine as Line

# 成交规则或依赖字段变化时升级版本。旧版本自动走实时核算。
_VERSION = 1
_BATCH = 1000


async def _plan_for_scope(session):
    # 单客户可从几张到数万张出库。复用月报的通用计划会让全历史查询反复扫描整表。
    # 两个设置都只在本次事务生效，连接回池后恢复。
    await session.execute(text("SET LOCAL jit = off"))
    await session.execute(text("SET LOCAL plan_cache_mode = force_custom_plan"))


async def projection_available(session):
    if session.get_bind().dialect.name != "postgresql":
        return False
    if not await session.scalar(text("SELECT to_regclass('customer_sale_lines') IS NOT NULL")):
        return False
    await _plan_for_scope(session)
    return True


def _sources(*columns, shipment=JstShipment):
    """与 lookup 一致，仅缺少聚水潭原单时取已核实的分销价格凭证。"""
    s, o, e = shipment, JstOrder, ExternalRecord
    return (select(*columns).select_from(s)
            .outerjoin(o, s.o_id == o.order_id)
            .outerjoin(e, and_(
                o.order_id.is_(None), e.system_type == SYSTEM, e.shop_id == "*",
                e.object_type == KIND, e.currency == "CNY",
                e.external_id == e.dedupe_key, e.dedupe_key == cast(s.o_id, Text))))


def _candidates(shipment=JstShipment):
    """只缓存单批次。即使兄弟批次已作废，也不跳过原单的跨员工归属核验。"""
    s, o, e = shipment, JstOrder, ExternalRecord
    peer = aliased(JstShipment)
    # 完整核价输入的变化标识。不能只看同步时间、raw_digest 或单据创建日期。
    signature = func.md5(cast(func.json_build_array(
        literal(_VERSION), literal(settings.jst_shipment_drp_keyword),
        s.io_id, s.o_id, s.shop_id, s.order_type, s.drp_co_id_from, s.amount_status,
        func.md5(cast(s.raw, Text)), o.order_id, func.md5(cast(o.payload, Text)),
        func.md5(cast(e.payload, Text)),
    ), Text))
    return _sources(s.id, s.o_id, signature.label("signature"), shipment=s).where(
        s.o_id > 0, s.status.notin_(BOARD_VOID_STATUSES), s.customer_id.is_not(None),
        ~select(peer.id).where(peer.o_id == s.o_id, peer.id != s.id).exists(),
    )


def sales_with_projection(visible, owners):
    """同一 SQL 快照内对可见记录互斥分流。后台换批、转交或补单不会漏算或重复算。"""
    # OFFSET 0 保留子查询边界。否则 PostgreSQL 可能将单批次反连接估为一行，
    # 对每张出库单重扫整个可见集合。兄弟批次仍在全部出库单中核验。
    scoped = select(JstShipment).join(visible, visible.c.id == JstShipment.id).offset(0).subquery()
    candidates = _candidates(aliased(JstShipment, scoped)).subquery()
    hits = (select(candidates.c.id, candidates.c.o_id).join(Line, and_(
        Line.shipment_id == candidates.c.id, Line.position == 0, Line.signature == candidates.c.signature,
    ))).cte()
    # 用集合差集，防止低估客户规模时对两批明细做两两比较。
    pending = select(visible).except_(select(hits)).cte()
    live = _live_rows(pending, owners).order_by(None)
    # 保留同一批次内的首个有效名称。按单价归并后，再与实时部分一起挑最新名称。
    named = Line.name.is_not(None) & (Line.name != "")
    names = func.array_agg(aggregate_order_by(Line.name, Line.shipment_id.desc(), Line.position)).filter(named)
    summary = func.json_build_array(
        Line.distribution, Line.state, Line.code, names[1], func.max(Line.shipment_id).filter(named),
        cast(func.sum(Line.quantity), Text), cast(Line.price, Text), cast(func.sum(Line.amount), Text),
    )
    cached = (select(*(null() for _ in live.selected_columns), summary)
              .select_from(Line).join(hits, hits.c.id == Line.shipment_id)
              .where(Line.state != "empty")
              .group_by(Line.distribution, Line.state, Line.code, Line.price))
    return (live.add_columns(null().label("summary")).union_all(cached)
            .order_by(live.selected_columns.o_id.desc(), live.selected_columns.id.desc()))


def _facts(row, stamp, now):
    sid, oid, io_id, shop, kind, drp, status, currency, items, order, evidence = row
    ship = SimpleNamespace(id=sid, o_id=oid, io_id=io_id, shop_id=shop, order_type=kind,
                           drp_co_id_from=drp, amount_status=status, raw={"currency": currency, "items": items})
    base = dict(shipment_id=sid, signature=stamp, checked_at=now, distribution=is_distribution_shipment(ship))
    payload = order if order is not None else evidence
    payload = payload or {}
    try:
        _check_currency(currency)
        _check_currency(payload.get("currency"), payload.get("unsupported_currency"))
    except AppError:
        # 只保存错误标识，查询这一范围时仍明确拒绝，不因个别异常阻塞其他客户。
        state = "currency"
    else:
        lines = _lines([ship], payload)
        state = "incomplete" if lines is None else "empty"
        # 商品名称是源单字段。可变的费用 SKU 清单在每次读取时过滤。
        sales = [line for line in lines or [] if not daily_fee_item({"name": line.name})]
        if sales:
            return [dict(base, position=i, state="sale", code=line.code, name=line.name,
                         quantity=line.qty, price=line.price, amount=line.amount)
                    for i, line in enumerate(sales)]
    return [dict(base, position=0, state=state, code=None, name=None, quantity=None, price=None, amount=None)]


async def sync(session, now):
    """调用方提供可重复读事务。新单、修订、过期行原子替换，不使用时间戳水位。"""
    if not await session.scalar(text("SELECT pg_try_advisory_xact_lock(12126001)")):
        return None
    await _plan_for_scope(session)
    await session.execute(text("SET LOCAL max_parallel_workers_per_gather = 0"))
    current = _candidates().cte()
    saved = select(Line.shipment_id, Line.signature, Line.checked_at).where(Line.position == 0).cte()
    changes = (select(func.coalesce(current.c.id, saved.c.shipment_id), current.c.signature)
               .select_from(current.join(saved, current.c.id == saved.c.shipment_id, full=True))
               .where(or_(current.c.signature.is_distinct_from(saved.c.signature),
                          saved.c.checked_at < now - timedelta(days=7), saved.c.checked_at > now)))
    keys = (await session.execute(changes)).all()
    s = JstShipment
    for offset in range(0, len(keys), _BATCH):
        stamps = dict(keys[offset:offset+_BATCH])
        await session.execute(delete(Line).where(Line.shipment_id.in_(stamps.keys())))
        ids = [sid for sid, stamp in stamps.items() if stamp is not None]
        if ids:
            stmt = _sources(s.id, s.o_id, s.io_id, s.shop_id, s.order_type, s.drp_co_id_from,
                            s.amount_status, s.q_currency, s.raw["items"], JstOrder.payload,
                            ExternalRecord.payload).where(s.id.in_(ids))
            facts = [fact for row in await session.execute(stmt) for fact in _facts(row, stamps[row.id], now)]
            await session.execute(insert(Line.__table__), facts)
        await asyncio.sleep(0)
    if len(keys) >= _BATCH:
        # 首次建表和大批重算后立刻刷新统计，避免在自动分析前选错连接顺序。
        await session.execute(text("ANALYZE customer_sale_lines"))
    return len(keys)


async def refresh():
    from app.core.database import SessionLocal
    async with SessionLocal.begin() as session:
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        return await sync(session, now_business())
