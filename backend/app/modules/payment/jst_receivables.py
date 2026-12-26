"""One current receivable per original ERP order, calculated from its unique outbound slips."""

import asyncio
import re
from collections import defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from sqlalchemy import Boolean, cast, case, func, select, text

from app.core.data_scope import scoped_owner_ids
from app.core.timebase import to_business
from app.modules.contact_util import mask_contact_value
from app.modules.customer.model import Customer
from app.modules.order.jst_order_store import JstOrder, confirmed_outbound_filters, original_order_id, shipment_order_key
from app.modules.order.jst_paid import exported_supply_totals, needs_supply_export, paid_value
from app.modules.order.model import SalesOrder
from app.modules.payment import jst_legacy_sandbox
from app.modules.payment.model import ReceivablePlan
from app.modules.shipment.model import AMOUNT_VERIFIED, JstShipment


ZERO = Decimal(0)
CENT = Decimal(".01")
CANCELLED = ("Cancelled", "SentCancelled", "Delete")
# 财务确认自 2026-12-20 起逐单补打月结收款标签；此前未打标的订单保留为历史记录，
# 不再当作当前月结未结清，也不进入待核实队列。
MONTHLY_SETTLEMENT_CUTOFF = date(2026, 12, 20)


def money(value) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() and number >= ZERO else None


def display(amount: Decimal) -> str:
    return format(amount.quantize(CENT, rounding=ROUND_HALF_UP), "f")


def _party_name(value: str | None) -> str | None:
    """买家和收件人仅用于辨认，名称中夹带的联系方式仍需打码。"""
    value = (value or "").strip()
    if not value or value == "0":
        return None
    value = re.sub(r"[\w.%+-]+@[\w.-]+\.\w+", lambda m: mask_contact_value(m.group(), "email"), value)
    return re.sub(r"\d(?:[\s()（）.+‐‑–—-]*\d){6,}", lambda m: mask_contact_value(m.group()), value)


def _buyer_accounts(slips):
    return list(dict.fromkeys(name for slip in slips if (name := _party_name(slip.shop_buyer_id))))


def monthly_order(snapshot, slips):
    if "monthly_billing" in snapshot:
        return snapshot["monthly_billing"] is True
    # Older snapshots discarded order labels. A shipment can identify terms,
    # but its labels can never confirm collection.
    return snapshot.get("channel") == "业务月结" or any(
        "月结（业务用）" in {v.strip() for v in (s.labels or "").replace("，", ",").split(",")}
        for s in slips
    )


def payment_status(amount, received, issues, *, refund=ZERO, adjusted=False):
    """聚水潭付款状态仅作展示，不作为财务核销凭证。"""
    if issues or amount is None or received is None:
        return "待核实"
    if adjusted:
        return "涉及调账"
    if refund > ZERO:
        return "有退款"
    due, paid = Decimal(display(amount)), Decimal(display(received))
    if paid > due:
        return "超付"
    if not due:
        return "无需付款"
    if paid == due:
        return "已付清"
    return "部分付款" if paid else "未付款"


def summarize_batches(batches, snapshot: dict, *, include_parties=False) -> tuple[Decimal | None, list[str], list[dict]]:
    issues = []
    entries = []
    freight_parts = []
    goods_after_discount = ZERO
    if snapshot.get("unsupported_currency"):
        return None, ["订单币种不支持，仅接受人民币"], []
    for batch in batches:
        raw = batch.raw or {}
        currency = str(raw.get("currency") or "CNY").strip().upper()
        pay = money(batch.pay_amount)
        freight = money(batch.freight) if batch.freight is not None else ZERO
        verified = (currency in {"CNY", "RMB"} and batch.amount_status == AMOUNT_VERIFIED
                    and pay is not None and freight is not None and pay >= freight)
        entries.append({
            "outbound_no": str(batch.io_id),
            "confirmed_date": to_business(batch.io_date).date().isoformat(),
            "amount_excluding_freight": display(pay - freight) if verified else None,
            "source_freight": display(freight) if verified else None,
        })
        if include_parties:
            entries[-1].update(buyer_account=_party_name(batch.shop_buyer_id),
                               receiver_name=_party_name(batch.receiver_name))
        if not verified:
            issues.append(f"出库单 {batch.io_id} 的金额待核")
            continue
        goods_after_discount += pay - freight
        if freight > ZERO:
            freight_parts.append(freight)

    freight = sum(freight_parts, ZERO)
    order_freight = money(snapshot.get("freight"))
    if len(freight_parts) > 1 and order_freight is not None and all(
        part == order_freight for part in freight_parts
    ):
        freight = order_freight
    elif ((len(freight_parts) > 1 and order_freight is None)
          or (order_freight is not None and freight > order_freight)):
        issues.append("多批运费的分摊金额待核")
        freight = ZERO

    amount = goods_after_discount + freight
    order_total = money(snapshot.get("amount"))
    if order_total is not None and Decimal(display(amount)) > Decimal(display(order_total)):
        issues.append("已出库金额超过聚水潭原订单应付")
        return None, issues, entries
    if all(entry["amount_excluding_freight"] is None for entry in entries):
        return None, issues, entries
    return amount, issues, entries


def _visible_roots(owner_ids, order_no=None, channel=None, *, page_ids=None):
    from app.modules.order.jst_order_store import (
        center_scope, daily_fee_flag, offline_flag, quote_submission_filter, shipment_candidate_ids, supply_flag,
    )
    key = shipment_order_key()
    physical_status = JstOrder.q_status
    batches = (select(
        key.label("root"), JstShipment.id.label("batch_id"), JstShipment.io_date,
        JstShipment.sales_owner_id,
        (cast(JstOrder.q_is_split, Boolean).is_(True) & original_order_id().is_(None)).label("unlinked_split"),
    ).outerjoin(JstOrder, JstOrder.order_id == JstShipment.o_id)
        .where(*confirmed_outbound_filters(), JstShipment.o_id.is_not(None),
               ~((cast(JstOrder.q_replacement_only, Boolean).is_(True))
                 & func.coalesce(JstShipment.order_type, "").contains("补发订单")
                 & (JstOrder.q_service_parent_id.is_not(None))
                 & (JstOrder.q_service_case_id.is_not(None))),
               physical_status.is_(None) | physical_status.not_in(CANCELLED)))
    if page_ids is not None:
        batches = batches.where(key.in_(page_ids))
    candidates = [int(order_no)] if order_no else page_ids
    if candidates and len(candidates) <= 6000:
        # 按原单定位全部子单后再做完整归属、结算范围核验。
        batches = batches.where(JstShipment.o_id.in_(shipment_candidate_ids(candidates)))
    if channel == "center":
        batches = batches.add_columns(supply_flag(), offline_flag(), daily_fee_flag())
    elif channel == "quote":
        batches = batches.where(quote_submission_filter(key))
    elif channel:
        supply = ((func.coalesce(JstOrder.q_channel, "") == "供销分销") |
                  func.coalesce(JstShipment.order_type, "").contains("供销Plus"))
        batches = batches.add_columns(case((supply, 1), else_=0).label("supply"),
                                      case((JstOrder.quote_version_id.is_not(None), 1), else_=0).label("quoted"))
    if order_no:
        batches = batches.where(key == int(order_no))

    batch_rows = batches.cte("receivable_batches")
    root_status = JstOrder.q_status
    roots = (select(batch_rows.c.root, func.max(batch_rows.c.io_date).label("last_shipment"))
             .outerjoin(JstOrder, JstOrder.order_id == batch_rows.c.root)
             .where(root_status.is_(None) | root_status.not_in(CANCELLED))
             .group_by(batch_rows.c.root))
    if channel == "center":
        roots = roots.having(center_scope(batch_rows, quote_submission_filter(batch_rows.c.root).is_(True)))
    elif channel and channel != "quote":
        quoted = select(JstOrder.order_id).where(JstOrder.quote_version_id.is_not(None)).correlate(None)
        distribution = ((func.max(batch_rows.c.supply) == 1) & (func.max(batch_rows.c.quoted) == 0)
                        & batch_rows.c.root.not_in(quoted))
        roots = roots.having(distribution if channel == "distribution" else ~distribution)
    if owner_ids is not None:
        # Showing a partial order would disclose or understate the full balance.
        allowed = case((batch_rows.c.sales_owner_id.in_(owner_ids), 1), else_=0)
        roots = roots.having(func.min(allowed) == 1)
    return batch_rows, roots.subquery()


async def _possible_pending(session, ordered, groups):
    """Eliminate only roots that cannot have a positive balance, before split checks."""
    from app.core.config import settings

    # Read the same JSON scalars as the detail path. A missing figure may come
    # from a supply export, but a recorded figure is never overridden by it.
    query = ordered.outerjoin(JstOrder, JstOrder.order_id == groups.c.root).add_columns(
        JstOrder.payload["amount"], JstOrder.payload["paid_amount"])
    rows = (await session.execute(query)).all()
    missing = [oid for oid, due, paid in rows if due is None or paid is None]
    exports = {}
    for offset in range(0, len(missing), 1000):
        exports.update(await exported_supply_totals(session, set(missing[offset:offset + 1000])))
    candidates = []
    for oid, due, paid in rows:
        if oid == settings.jst_legacy_sandbox_order_id:
            candidates.append(oid)
            continue
        export_paid, export_due = exports.get(oid, (None, None))
        amount = export_due if due is None else paid_value(due)
        received = export_paid if paid is None else paid_value(paid)
        if amount is not None and received is not None and amount > received:
            candidates.append(oid)
    return candidates


# Coalesce only simultaneous unrestricted list scans. Never share ORM sessions,
# resolved payment details, scoped queries, or results after a scan finishes.
_pending_scans: dict[tuple, asyncio.Future] = {}


async def _pending_candidates(session, ordered, groups, owner_ids, order_no):
    if owner_ids is not None or order_no or session.get_bind().dialect.name != "postgresql":
        return await _possible_pending(session, ordered, groups)
    loop = asyncio.get_running_loop()
    key = (loop, session.get_bind())
    running = _pending_scans.get(key)
    if running is not None:
        result = await asyncio.shield(running)
        if result is not None:
            return result
        # The first request failed or disconnected. Use this request's own session.
        return await _possible_pending(session, ordered, groups)
    running = _pending_scans[key] = loop.create_future()
    try:
        result = await _possible_pending(session, ordered, groups)
        running.set_result(result)
        return result
    finally:
        _pending_scans.pop(key, None)
        if not running.done():
            running.set_result(None)


async def page_payment_statuses(session, owner_ids, order_ids):
    """Resolve the visible page in one batch with the same checks as the payment center."""
    if not order_ids:
        return {}
    batches, groups = _visible_roots(owner_ids, channel="center", page_ids=order_ids)
    ids = list(await session.scalars(select(groups.c.root)))
    if not ids:
        return {}
    rows = await _resolve_orders(session, batches, ids, owner_ids, details=True)
    return {row["jst_order_id"]: row["payment_status"] for row in rows}


async def _plan_by_batch(session):
    # 同一连接反复传入数千个原单号后，通用计划可能按极少量 ID 估算
    # 并为每个原单扫描全部出库记录。只在本事务使用实际批量大小规划。
    if session.get_bind().dialect.name == "postgresql":
        await session.execute(text("SET LOCAL plan_cache_mode = force_custom_plan"))


async def list_order_receivables(session, user, *, order_no: str | None, page: int, page_size: int, outstanding_only: bool = False, review_offset: int | None = None, review_index: bool = False, channel=None, ledger_tab=None, group_key=None) -> dict:
    owner_ids = await scoped_owner_ids(session, user)
    if order_no and (not order_no.isascii() or not order_no.isdecimal() or len(order_no) > 19 or int(order_no) >= 2**63):
        return {"items": [], "total": 0, "page": page, "page_size": page_size}
    if channel == "center" and session.get_bind().dialect.name == "postgresql":
        await session.execute(text("SET LOCAL jit = off"))
    if ledger_tab or review_index or review_offset is not None or outstanding_only:
        await _plan_by_batch(session)
    batch_rows, groups = _visible_roots(owner_ids, order_no, channel)
    ordered = select(groups.c.root).order_by(groups.c.last_shipment.desc(), groups.c.root.desc())
    start = (page - 1) * page_size

    async def page_details(ids):
        if not ids:
            return []
        # 分页之后只定位本页原单和拆单。仍按原单键、渠道及有效出库条件核对。
        batches, _ = _visible_roots(owner_ids, order_no, channel, page_ids=ids)
        can_view_order = "admin" in getattr(user, "roles", ()) or (hasattr(user, "has") and user.has("order:view"))
        return await _resolve_orders(session, batches, ids, owner_ids, details=True, channel=channel,
                                     can_view_order=can_view_order)

    if ledger_tab:
        candidates = (await session.scalars(ordered)).all()
        buckets, selected = {}, []
        for pos in range(0, len(candidates), 4000):
            matches = await _resolve_orders(session, batch_rows, candidates[pos:pos+4000], owner_ids,
                                            details=False, ledger=ledger_tab, channel=channel)
            for root, key, name, amount in matches:
                if ledger_tab == "review" or group_key == key:
                    selected.append(root)
                elif not group_key:
                    group = buckets.setdefault(key, dict(key=key, name=name, count=0, amount=ZERO))
                    group["count"] += 1
                    group["amount"] += Decimal(display(amount))
        if ledger_tab == "monthly" and not group_key:
            page_groups = list(buckets.values())[start:start+page_size]
            return dict(items=[], groups=[dict(g, amount=display(g["amount"])) for g in page_groups],
                        total=len(buckets), page=page, page_size=page_size)
        ids = selected[start:start+page_size]
        rows = await page_details(ids)
        return dict(items=rows, total=len(selected), page=page, page_size=page_size)
    if review_index:
        # Return page boundaries only. Detail requests recheck scope and balances.
        candidates = (await session.scalars(ordered)).all()
        offsets = [0]
        count = 0
        for start_at in range(0, len(candidates), 1000):
            chunk = candidates[start_at:start_at + 1000]
            matches = set(await _resolve_orders(session, batch_rows, chunk, owner_ids,
                                                 details=False, review_ids=True))
            for index, root in enumerate(chunk):
                if root in matches:
                    if count and count % page_size == 0:
                        offsets.append(start_at + index)
                    count += 1
        return {"items": [], "total": count, "offsets": offsets, "page_size": page_size}
    if review_offset is not None:
        # Review uses a continuation offset into the scoped roots. Stop after
        # finding one extra match rather than resolving the whole ledger.
        candidates = (await session.scalars(ordered.offset(review_offset))).all()
        ids = []
        next_offset = None
        for offset in range(0, len(candidates), 500):
            chunk = candidates[offset:offset + 500]
            matches = set(await _resolve_orders(session, batch_rows, chunk, owner_ids,
                                                details=False, review_ids=True))
            for index, root in enumerate(chunk):
                if root not in matches:
                    continue
                if len(ids) == page_size:
                    next_offset = review_offset + offset + index
                    break
                ids.append(root)
            if next_offset is not None:
                break
        rows = await page_details(ids)
        return {"items": rows, "next_offset": next_offset, "page": page, "page_size": page_size}
    if outstanding_only:
        candidates = (await _possible_pending(session, ordered, groups) if channel else
                      await _pending_candidates(session, ordered, groups, owner_ids, order_no))
        pending = []
        for offset in range(0, len(candidates), 1000):
            pending.extend(await _resolve_orders(session, batch_rows, candidates[offset:offset + 1000],
                                                 owner_ids, details=False, pending_ids=True))
        total = len(pending)
        ids = pending[start:start + page_size]
    else:
        # 先按完整可见原单汇总，再同时取总数和页内 ID，避免两次全量分组。
        keys = (await session.execute(
            ordered.add_columns(func.count().over()).offset(start).limit(page_size)
        )).all()
        ids = [row[0] for row in keys]
        total = keys[0][1] if keys else 0
        if not keys and start:
            total = await session.scalar(select(func.count()).select_from(groups))

    rows = await page_details(ids)
    return {"items": rows, "total": total, "page": page, "page_size": page_size}


async def _resolve_orders(session, batch_rows, ids, owner_ids, *, details, pending_ids=False, review_ids=False, ledger=None, channel=None, can_view_order=False):
    batch_map = defaultdict(list)
    customer_ids = set()
    unlinked_roots = set()
    # 工作台只取归属、供销类型和币种，不加载全量出库原文及商品。
    projection = [JstShipment] if details else [
        JstShipment.customer_id, JstShipment.order_type, JstShipment.labels, JstShipment.q_currency.label("currency"),
    ]
    if ledger == "monthly":
        projection.extend([JstShipment.drp_co_id_from, JstShipment.buyer_id, JstShipment.shop_buyer_id])
    # 报价转单也可能是供销单。任一批次属于供销时，整单隐藏下游买家。
    show_buyers = channel == "center" and (details or ledger == "monthly")
    supply_roots = set()
    if show_buyers:
        projection.append(batch_rows.c.supply)
    roots = ids
    if len(ids) > 100 and session.get_bind().dialect.name == "postgresql":
        # A semi-join avoids checking every parameter for every computed root.
        from sqlalchemy import BigInteger
        from sqlalchemy.dialects.postgresql import ARRAY
        roots = select(func.unnest(cast(ids, ARRAY(BigInteger))))
    for result in (await session.execute(
        select(batch_rows.c.root, batch_rows.c.unlinked_split, *projection)
        .join(JstShipment, JstShipment.id == batch_rows.c.batch_id)
        .where(batch_rows.c.root.in_(roots)).order_by(JstShipment.io_date, JstShipment.io_id)
    )).all():
        root, unlinked_split = result[0], result[1]
        row = result[2] if details else result
        batch_map[root].append(row)
        if show_buyers and (result.supply or "供销" in (row.order_type or "")):
            supply_roots.add(root)
        if unlinked_split:
            unlinked_roots.add(root)
        if row.customer_id is not None:
            customer_ids.add(row.customer_id)
    customers = dict((await session.execute(select(Customer.id, Customer.name)
                     .where(Customer.id.in_(customer_ids), Customer.deleted_at.is_(None)))).all())
    snapshots, ordered_dates = {}, {}
    for order_id, ordered_at, payload in (await session.execute(
            select(JstOrder.order_id, JstOrder.ordered_at, JstOrder.payload)
            .where(JstOrder.order_id.in_(ids)))).all():
        snapshots[order_id] = payload
        ordered_dates[order_id] = ordered_at

    linked_quotes = {} if not details else {root: (customer, freight) for root, customer, freight in (await session.execute(
        select(JstOrder.order_id, JstOrder.quote_customer_id, JstOrder.quote_freight)
        .where(JstOrder.order_id.in_(ids), JstOrder.quote_version_id.is_not(None))
    )).all()}

    partners = {}
    if ledger == "monthly" and channel == "distribution":
        from app.modules.shipment.model import JstDrpPartner
        codes = {b.drp_co_id_from for slips in batch_map.values() for b in slips if b.drp_co_id_from}
        if codes:
            partners = dict((await session.execute(select(JstDrpPartner.drp_co_id, JstDrpPartner.name)
                               .where(JstDrpPartner.drp_co_id.in_(codes)))).all())
    # Only accept the same independent payment and tracking proof as the sales board.
    # A real parent link always takes priority. Never add up child or shipment payments.
    if unlinked_roots:
        from app.modules.shipment.service import _verified_split_dues
        singles = {oid for oid in unlinked_roots if len(batch_map[oid]) == 1}
        slips = (await session.scalars(select(JstShipment).where(
            JstShipment.o_id.in_(singles), *confirmed_outbound_filters(),
            JstShipment.order_type.contains("供销"),
        ))).all()
        verified = await _verified_split_dues(session, slips, snapshots,
                                              {row.o_id: row.id for row in slips}, singles, receivables=True)
        unlinked_roots.difference_update(verified)

    from app.modules.payment.jst_exceptions import adjusted_monthly
    monthly_splits = await adjusted_monthly(session, unlinked_roots, snapshots)
    unlinked_roots.difference_update(monthly_splits)

    # Explicit historical links are the only basis for including CRM-confirmed receipts.
    # A child previously linked by finance resolves to the same root as its shipments.
    linked_root = func.coalesce(original_order_id(), JstOrder.order_id)
    linked_keys = {str(root): root for root in ids}
    for child, root in (await session.execute(select(JstOrder.order_id, linked_root)
                        .where(original_order_id().in_(ids)))).all():
        linked_keys[str(child)] = root
    linked = defaultdict(list)
    orders_stmt = select(SalesOrder).where(SalesOrder.jst_o_id.in_(linked_keys))
    for order in (await session.scalars(orders_stmt)).all():
        linked[linked_keys[order.jst_o_id]].append(order)
    crm_order_ids = [order.id for orders in linked.values() for order in orders]
    plans = {} if not details or not crm_order_ids else dict((await session.execute(select(ReceivablePlan.order_id, func.sum(ReceivablePlan.amount))
                 .where(ReceivablePlan.order_id.in_(crm_order_ids), ReceivablePlan.status != "cancelled",
                        ReceivablePlan.currency == "CNY").group_by(ReceivablePlan.order_id))).all())

    # Only an exact original order may use an export. Never sum payments across slips.
    export_ids = set()
    for root, slips in batch_map.items():
        data = snapshots.get(root) or {}
        if root not in unlinked_roots and needs_supply_export(data, slips):
            export_ids.add(root)
    exports = await exported_supply_totals(session, export_ids)
    from app.modules.payment.jst_exceptions import verified, REFUND
    exceptions = await verified(session, ids, snapshots, exports)
    from app.modules.payment.jst_exceptions import paid_sample_splits
    samples = await paid_sample_splits(session, [
        root for root, p in snapshots.items() if p.get("status") == "Split"
        and paid_value(p.get("amount")) == 0 and paid_value(p.get("paid_amount"))
    ]) if details else {}
    from app.modules.order.jst_paid import monthly_web_dues
    web_due = await monthly_web_dues(session, [oid for oid in ids if oid not in snapshots
                                              and len(batch_map[oid]) == 1 and monthly_order({}, batch_map[oid])])

    rows = []
    from app.modules.order.jst_after_sales import order_deductions
    refunds = await order_deductions(session, ids) if details else {}
    for root in ids:
        source = batch_map[root]
        if not source:  # A concurrent cancellation can remove this order between the reads.
            continue
        snapshot = snapshots.get(root) or {}
        can_show_buyer = show_buyers and root not in supply_roots and snapshot.get("channel") != "供销分销"
        if details:
            _, _, entries = summarize_batches(source, snapshot, include_parties=can_view_order and can_show_buyer)
        issues = []
        amount = paid_value(snapshot.get("amount"))
        invalid_currency = (snapshot.get("unsupported_currency") or snapshot.get("currency") not in (None, "CNY", "RMB")
                            or any(((batch.raw or {}).get("currency") if details else batch.currency) not in (None, "", "CNY", "RMB") for batch in source))
        if invalid_currency:
            amount = None
            issues.append("订单币种不支持，仅接受人民币")
        elif root in web_due:
            amount = web_due[root]
        elif snapshot.get("amount") is None and root in exports:
            amount = exports[root][1]
        if amount is None and not issues:
            issues.append("聚水潭整单应付待核")
        if root in unlinked_roots:
            amount = None
            due = paid_value(snapshot.get("amount"))
            paid = paid_value(snapshot.get("paid_amount"))
            if not invalid_currency and due is not None and paid is not None and paid > due:
                issues.append(f"拆单实付异常，应付 ¥{due:,.2f}，聚水潭实付 ¥{paid:,.2f}，未计入回款")
            else:
                issues.append("拆单尚未核对到聚水潭原订单")
        ids_for_customer = {batch.customer_id for batch in source}
        customer_id = next(iter(ids_for_customer)) if len(ids_for_customer) == 1 else None
        customer_name = customers.get(customer_id)
        order = linked[root][0] if len(linked[root]) == 1 else None
        may_read_payment = root not in unlinked_roots and not invalid_currency
        monthly = monthly_order(snapshot, source)
        settled = monthly and snapshot.get("finance_settled") is True
        ordered_at = ordered_dates.get(root)
        historical_monthly = (
            monthly and not settled and ordered_at is not None
            and to_business(ordered_at).date() < MONTHLY_SETTLEMENT_CUTOFF
        )
        jst_received = None
        received = None
        received_source = None
        legacy_amount = None
        legacy_order_id = None
        if linked[root]:
            if (not customer_name or order is None or order.status == "cancelled" or order.currency != "CNY"
                or customer_id != order.customer_id
                or (owner_ids is not None and order.owner_id not in owner_ids)):
                may_read_payment = False
                issues.append("历史订单关联不明确，未显示付款信息")
            else:
                legacy_order_id = order.id
                legacy_amount = plans.get(order.id)
        if may_read_payment and root not in monthly_splits and not snapshot.get("unsupported_currency"):
            jst_source = "jst_legacy_readonly"
            if jst_legacy_sandbox.is_test_order(root, snapshot):
                jst_source = "jst_legacy_sandbox"
                try:
                    jst_received = await jst_legacy_sandbox.read_test_payment(root, snapshot)
                except jst_legacy_sandbox.SandboxPaymentUnavailable:
                    pass
            else:
                jst_received = paid_value(snapshot.get("paid_amount"))
                if snapshot.get("paid_amount") is None and root in exports:
                    jst_received = exports[root][0]
                    jst_source = "jst_supply_export"

            if jst_received is not None:
                received = jst_received
                received_source = jst_source
            if jst_received is None and not monthly:
                issues.append("聚水潭沙箱实付待核" if jst_source == "jst_legacy_sandbox" else "聚水潭实付待核")
        balance = None if amount is None or received is None or issues else max(
            Decimal(display(amount)) - Decimal(display(received)), ZERO,
        )
        settlement = None
        if (may_read_payment and amount is not None and not jst_legacy_sandbox.is_test_order(root, snapshot)
                and snapshot.get("status") not in CANCELLED):
            if settled:
                settlement, balance = "已结清", ZERO
            elif historical_monthly:
                settlement, balance = "历史未打标", None
            elif monthly:
                # Partial monthly payments are not registered in JST.
                settlement, balance = "未结清", None
        if (root in samples and not issues and not monthly and not linked[root]
                and received_source == "jst_legacy_readonly" and received and amount == ZERO
                and {b.o_id for b in source} == samples[root]):
            settlement = "寄样已支付"
        proof = exceptions.get(root)
        if proof and not invalid_currency and not linked[root] and not settled and root not in unlinked_roots:
            settlement = proof["status"]
            amount = Decimal(proof.get("amount", "0"))
            balance = ZERO
            issues.clear()
            if settlement == REFUND:
                refunds[root] = amount
        if not details:
            if ledger:
                if balance is not None:
                    continue
                if ledger == "review":
                    if settlement not in ("未结清", "历史未打标") or issues:
                        rows.append((root, None, None, None))
                elif settlement == "未结清" and not issues:
                    key, name = f"order:{root}", f"未匹配 · {root}"
                    codes = {str(b.drp_co_id_from or "") for b in source}
                    buyers = {str(b.buyer_id or "") for b in source}
                    if channel == "distribution" and len(codes) == 1 and not codes.intersection({"", "0"}):
                        code = next(iter(codes))
                        key, name = "drp:" + code, partners.get(code) or f"分销商 {code}"
                    elif customer_name:
                        key, name = f"customer:{customer_id}", customer_name
                    elif len(buyers) == 1 and not buyers.intersection({"", "0"}):
                        key = "buyer:" + next(iter(buyers))
                        if channel == "center":
                            if can_show_buyer:
                                name = "、".join(_buyer_accounts(source)) or name
                        else:
                            name = source[0].shop_buyer_id or name
                    rows.append((root, key, name, amount))
            elif review_ids:
                if balance is None and not (settlement == "历史未打标" and not issues):
                    rows.append(root)
            elif not pending_ids:
                if settlement == "历史未打标" and not issues:
                    continue
                rows.append(balance)
            elif balance is not None and balance > ZERO:
                rows.append(root)
            continue
        # Both figures are already included in their respective totals.
        quoted_freight = None
        order_freight = None
        freight_note = None
        if may_read_payment and not snapshot.get("unsupported_currency"):
            order_freight = money(snapshot.get("freight"))
            quote_customer, frozen_freight = linked_quotes.get(root, (None, None))
            legacy_quote = legacy_order_id and order.quote_version_id
            if legacy_quote or (customer_name and not linked[root] and quote_customer == customer_id):
                quoted_freight = money(order.logistics_amount if legacy_quote else frozen_freight)
                if quoted_freight is None:
                    freight_note = "报价运费未留存"
                elif order_freight is None:
                    freight_note = "聚水潭原单缺运费"
                elif display(quoted_freight) != display(order_freight):
                    freight_note = "报价与原单运费不一致"
        quote_tax = snapshot.get("quote_tax") if may_read_payment else None
        rows.append({
            "quote_tax": quote_tax,
            "quoted_freight": display(quoted_freight) if quoted_freight is not None else None,
            "order_freight": display(order_freight) if order_freight is not None else None,
            "freight_note": freight_note,
            "jst_order_id": str(root), "customer_name": customer_name,
            "buyer_accounts": _buyer_accounts(source) if can_show_buyer and ids_for_customer == {None} else [],
            "confirmed_batches": len(source), "amount": display(amount) if amount is not None else None,
            "received_amount": display(received) if received is not None else None,
            "received_source": received_source,
            "payment_status": settlement or payment_status(amount, received, issues, refund=refunds.get(root, ZERO),
                                             adjusted=bool(snapshot.get("sales_review"))),
            "confirmed_refund": display(refunds[root]) if root in refunds and may_read_payment else None,
            "jst_paid_amount": display(jst_received) if jst_received is not None else None,


            "outstanding_amount": display(balance) if balance is not None else None,
            "legacy_order_id": legacy_order_id,
            "legacy_plan_amount": display(legacy_amount) if legacy_amount is not None else None,
            "issues": issues, "batches": entries,
        })
    return rows


async def outstanding_summary(session, user):
    """Resolve the same roots once, avoiding offset drift when new shipments arrive."""
    await _plan_by_batch(session)
    owner_ids = await scoped_owner_ids(session, user)
    batch_rows, groups = _visible_roots(owner_ids)
    ids = (await session.scalars(select(groups.c.root))).all()
    amount, unverified = ZERO, 0
    for offset in range(0, len(ids), 1000):
        balances = await _resolve_orders(session, batch_rows, ids[offset:offset + 1000], owner_ids, details=False)
        for balance in balances:
            if balance is None:
                unverified += 1
            else:
                amount += balance
    return {"amount": amount, "unverified": unverified}
