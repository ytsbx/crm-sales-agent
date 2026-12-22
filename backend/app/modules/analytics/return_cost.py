"""按原单查找售后，按实际出库批次冲回成本，不按查询窗口分摊。"""
import re
from collections import defaultdict
from decimal import Decimal

from sqlalchemy import select

from app.modules.integration.model import ExternalRecord
from app.modules.order.jst_after_sales import SYSTEM, KIND
from app.modules.order.jst_order_store import JstOrder, original_order_id, grouped_outbound
from app.modules.order.jst_order_read import service_kind
from app.modules.shipment.outbound_cost import number, actual_web_totals, closed_day, zero_cost_sale
from app.modules.shipment.model import JstShipment, JstFreightBill
from app.modules.order.jst_freight import matches


def unit_costs(ship):
    raw = ship.raw or {}
    if str(raw.get("currency") or "").upper() not in ("", "CNY", "RMB"):
        return None
    lines = raw.get("items") or []
    if not lines or ship.status != "Confirmed":
        return None
    costs = []
    for item in lines:
        qty = number(item.get("qty"))
        cost = number(item.get("cost_price"))
        if not qty or cost is None:
            return None
        costs.append((str(item.get("sku_id") or ""), qty, cost))
    return costs


def outbound_total(ship):
    lines = unit_costs(ship)
    return sum(qty * cost for _, qty, cost in lines) if lines else None


def _whole_bundle(batches, cases, costs, originals):
    """Only reverse a single complete kit against its unique confirmed shipment."""
    if len(batches) != 1 or len(cases) != 1:
        return False
    ship = batches[0]
    oid, case = cases[0]
    lines = case.get("return_lines") or []
    order = originals.get(oid) or {}
    sold = order.get("items") or []
    if (ship.o_id != oid or ship.status != "Confirmed" or costs.get(ship.id) is None
            or case.get("goods_status") != "SELLER_RECEIVED"
            or order.get("unsupported_currency") or order.get("currency") not in (None, "", "CNY", "RMB")
            or order.get("is_split") or order.get("is_merge") or order.get("original_order_id")
            or order.get("status") in ("Cancelled", "SentCancelled", "Delete", "Split", "Merged")
            or len(sold) != 1 or number(sold[0].get("quantity")) != 1):
        return False
    parent = sold[0].get("sku")
    items = (ship.raw or {}).get("items") or []
    if not parent or not items or len(items) != len(lines):
        return False
    expected = {}
    for item in items:
        sku = item.get("sku_id")
        qty = number(item.get("qty"))
        if (not sku or not qty or str(sku) in expected
                or str(item.get("combine_sku_id") or parent) != str(parent)):
            return False
        expected[str(sku)] = qty
    for line in lines:
        sku = line.get("sku")
        if (not sku or str(sku) not in expected or str(line.get("bundle") or "") != str(parent)
                or number(line.get("received")) != expected[str(sku)]
                or line.get("defective") not in (None, "") and number(line["defective"]) != 0):
            return False
        del expected[str(sku)]
    costs[ship.id] = Decimal(0)
    return True


def physical_returns(cases, batches, exchanges):
    """一笔同款换发另有整件签收单时，只冲回已实际签收的一次。"""
    if len(cases) != 2 or len(batches) != 1 or len(exchanges) != 1:
        return cases
    original = batches[0]
    replacement, linked_case = exchanges[0]
    received = [(oid, c) for oid, c in cases if c.get("type") == "普通退货"]
    swaps = [c for oid, c in cases if c.get("type") == "换货"]
    if len(received) != 1 or len(swaps) != 1:
        return cases
    receipt, swap = received[0][1], swaps[0]
    sent = (original.raw or {}).get("items") or []
    resent = (replacement.raw or {}).get("items") or []
    returned = receipt.get("return_lines") or []
    placeholders = swap.get("return_lines") or []
    if (not all(oid == original.o_id and c.get("status") == "Confirmed"
                and not c.get("unsupported_currency") and c.get("currency") in (None, "CNY", "RMB")
                for oid, c in cases)
            or not receipt.get("case_id") or receipt["case_id"] == linked_case
            or str(swap.get("case_id")) != linked_case or swap.get("goods_status")
            or receipt.get("goods_status") != "SELLER_RECEIVED"
            or number(receipt.get("refund_amount")) != 0
            or any(c.get("buyer_received_refund") is not None
                   and number(c["buyer_received_refund"]) != 0 for _, c in cases)
            or original.shop_id != replacement.shop_id or original.o_id == replacement.o_id
            or len(sent) != 1 or len(resent) != 1 or len(returned) != 1 or not placeholders):
        return cases
    sku = sent[0].get("sku_id")
    qty = number(sent[0].get("qty"))
    if (sku and qty and resent[0].get("sku_id") == sku and number(resent[0].get("qty")) == qty
            and returned[0].get("sku") == sku and number(returned[0].get("received")) == qty
            and all(line.get("sku") == sku and not line.get("bundle")
                    and number(line.get("received")) == 0
                    and (line.get("defective") in (None, "") or number(line["defective"]) == 0)
                    for line in placeholders)):
        return received
    return cases


def returned_cost(batches, cases, costs, *, originals=None):
    """无法确定实际退回哪批时不按查询顺序猜测，超量或冲突不出毛利。"""
    if any(line.get("bundle") for _, case in cases for line in case.get("return_lines") or []):
        return _whole_bundle(batches, cases, costs, originals or {})
    returned = defaultdict(Decimal)
    adjustments = {}
    for oid, case in cases:
        if case.get("goods_status") != "SELLER_RECEIVED" or not case.get("return_lines"):
            return False
        for line in case["return_lines"]:
            sku = line.get("sku")
            qty = number(line.get("received"))
            if (not sku or qty is None or line.get("bundle")
                    or line.get("defective") not in (None, "", "0") and number(line["defective"]) != 0):
                return False
            if not qty:
                continue
            candidates = []
            for ship in batches:
                for item in (ship.raw or {}).get("items") or []:
                    if str(item.get("sku_id")) == sku:
                        candidates.append((ship, item))
            direct = [pair for pair in candidates if pair[0].o_id == oid]
            if len(direct or candidates) != 1:
                return False
            ship, item = (direct or candidates)[0]
            key = (ship.id, sku)
            returned[key] += qty
            if returned[key] > (number(item.get("qty")) or 0):
                return False
            if costs.get(ship.id) is not None:
                price = number(item.get("cost_price"))
                if price is None or zero_cost_sale(item):
                    # 整单成本仅支持唯一商品行整行退回，不猜部分退货分摊
                    if len(ship.raw["items"]) != 1 or qty != number(item.get("qty")):
                        return False
                    adjustments[ship.id] = Decimal(0)
                    continue
                adjustments[ship.id] = adjustments.get(ship.id, costs[ship.id]) - price * qty
    costs.update(adjustments)
    return True


def company_service(*sources):
    """只匹配当前补换货单或关联售后单的完整标签，避免误判“非质量问题”。"""
    for source in sources:
        labels = source if isinstance(source, list) else re.split(r"[,，;；、|]", str(source or ""))
        if any(str(label).strip().rstrip("!！❗️").strip() in {"质量问题", "供应商补发"}
               for label in labels):
            return True
    return False


def _free_service(payload, ship):
    return (payload.get("status") == "Sent" and not payload.get("unsupported_currency")
            and not payload.get("payment_conflict") and not payload.get("invalid_payment_fields")
            and service_kind(payload.get("order_type")) == service_kind(ship.order_type) == "补发订单"
            and number(payload.get("amount")) == number(payload.get("paid_amount")) == 0
            and re.fullmatch(r"[0-9]{1,19}", str(payload.get("service_case_id") or ""))
            and int(payload["service_case_id"]) > 0)


async def _service_rows(session, owners):
    # 按聚水潭的直接父单逐层查找。只扩展免费补发，取消批次不进入链。
    origin = JstOrder.q_service_parent_id
    query = (select(JstOrder.payload, JstShipment, JstFreightBill, JstOrder.ordered_at)
             .join_from(JstOrder, JstShipment, JstShipment.o_id == JstOrder.order_id)
             .outerjoin(JstFreightBill, JstFreightBill.io_id == JstShipment.io_id)
             .where(JstShipment.status == "Confirmed"))
    frontier = {key: (root, frozenset()) for key, root in owners.items()}
    seen = set(frontier)
    while frontier:
        children = {}
        exempt = set()
        if seen != set(owners):
            for key, case in await session.execute(select(ExternalRecord.order_key, ExternalRecord.payload)
                    .where(ExternalRecord.system_type == SYSTEM, ExternalRecord.object_type == KIND,
                           ExternalRecord.shop_id == "*", ExternalRecord.order_key.in_(list(frontier)))):
                if case and case.get("status") == "Confirmed" and company_service(case.get("labels")):
                    exempt.add((key, str(case.get("case_id"))))
        for row in await session.execute(query.where(origin.in_(list(frontier)))):
            payload, ship, _, _ = row
            root, cases = frontier[str(payload["service_parent_id"])]
            oid = str(ship.o_id)
            case = str(payload.get("service_case_id"))
            if oid in seen or case in cases:
                continue
            free = _free_service(payload, ship)
            if cases and not free:
                continue
            yield root, bool(cases), (str(payload["service_parent_id"]), case) in exempt, row
            if free:
                children[oid] = (root, cases | {case})
        seen.update(children)
        frontier = children


async def apply_after_sales(session, ships, costs, freight, *, service_estimates=None, fee_skus=(), differences=None, service_links=None, external_receipts=None):
    ids = list({ship.o_id for ship in ships if ship.o_id})
    personal = {}
    if not ids:
        return personal
    parent = original_order_id()
    roots = dict((await session.execute(select(JstOrder.order_id, parent)
        .where(JstOrder.order_id.in_(ids)))).all())
    keys = list({roots.get(i) or i for i in ids})
    for start in range(0, len(keys), 2000):
        chunk = keys[start:start+2000]
        owners = {str(k): k for k in chunk}
        owners.update({str(k): v for k, v in await session.execute(
            select(JstOrder.order_id, parent).where(parent.in_(chunk)))})
        returns = defaultdict(list)
        exempt_cases = set()
        for key, case in await session.execute(select(ExternalRecord.order_key, ExternalRecord.payload)
                .where(ExternalRecord.system_type == SYSTEM, ExternalRecord.object_type == KIND,
                       ExternalRecord.shop_id == "*", ExternalRecord.order_key.in_(list(owners)))):
            if (case and case.get("case_id") and case.get("status") == "Confirmed"
                    and company_service(case.get("labels"))):
                exempt_cases.add((owners[key], str(case["case_id"])))
            if (case and case.get("status") == "Confirmed"
                    and case.get("type") in ("普通退货", "退货退款", "拒收退货", "换货")):
                returns[owners[key]].append((int(key), case))
        # 关联只用聚水潭明确给出的原单号及售后单号，不按买家、金额或日期猜测
        services = defaultdict(list)
        linked = {}
        exchanges = defaultdict(list)
        chained = set()
        free_ids = set()
        async for root, nested, case_exempt, row in _service_rows(session, owners):
            payload, ship, bill, ordered_at = row
            if (_free_service(payload, ship) and ship.drp_co_id_from
                    and ship.shop_id == payload.get("shop_id")
                    and ship.drp_co_id_from == str(payload.get("distributor_id"))
                    and ship.pay_amount in (None, 0) and ship.buyer_paid_amount in (None, 0)):
                free_ids.add(ship.id)
            if nested:
                chained.add(root)
            if (payload.get("service_case_id") and service_kind(payload.get("order_type"))
                    and payload.get("status") not in ("Cancelled", "Merged", "Delete", "SentCancelled")):
                exempt = case_exempt or (not nested and (root, str(payload["service_case_id"])) in exempt_cases) or company_service(
                    payload.get("labels"), ship.labels)
                services[root].append((ship, bill, exempt))
                if service_links is not None:
                    from app.core.timebase import to_business
                    # 建单时间独立存列，未实付的补发通常没有支付日期。
                    day = to_business(ordered_at).date().isoformat() if ordered_at else None
                    linked[ship.id] = dict(payload, ordered_at=day)
                if (service_kind(payload.get("order_type")) == service_kind(ship.order_type) == "换货订单"
                        and payload.get("status") == "Sent" and not payload.get("unsupported_currency")):
                    exchanges[root].append((ship, str(payload["service_case_id"])))
        affected = set(returns) | set(services)
        if not affected:
            continue
        batches = defaultdict(list)
        for key, ship in await session.execute(grouped_outbound(list(affected), include_cancelled=False)):
            if not service_kind(ship.order_type):
                batches[key].append(ship)
        kits = {oid for cases in returns.values() for oid, case in cases
                if any(line.get("bundle") for line in case.get("return_lines") or [])}
        originals = dict((await session.execute(select(JstOrder.order_id, JstOrder.payload)
                          .where(JstOrder.order_id.in_(kits)))).all()) if kits else {}
        for key, cases in returns.items():
            if len(services.get(key, ())) == 1:
                cases = physical_returns(cases, batches[key], exchanges[key])
            if external_receipts is not None and any(
                    case.get("goods_status") == "SELLER_RECEIVED" and
                    any(number(line.get("received")) for line in case.get("return_lines") or [])
                    for _, case in cases):
                external_receipts[key] = {b.id for b in batches[key]}
            if not returned_cost(batches[key], cases, costs, originals=originals):
                if differences is not None and len(batches[key]) == 1:
                    from .return_difference import difference
                    batch = batches[key][0]
                    if batch.id in costs and batch.status == "Confirmed":
                        row = difference(batch, cases, costs[batch.id], company=not services.get(key))
                        if row:
                            row["eligible"] &= not services.get(key)
                            differences[batch.id] = row
                for ship in batches[key]:
                    if ship.id in costs:  # 不向查询范围引入其他月份或其他业务员的批次
                        costs[ship.id] = None

        extra_ships = [s for group in services.values() for s, _, _ in group]
        service_costs = await actual_web_totals(session, extra_ships)
        if chained:
            from .replacement_cost import resolve_conflicts
            raw_costs = {s.id: outbound_total(s) for s in extra_ships}
            conflicts = []
            for root in chained:
                group = [s for s, _, _ in services[root]]
                if (all(s.id in free_ids for s in group)
                        and len({(s.shop_id, s.drp_co_id_from) for s in group}) == 1
                        and len({s.o_id for s in group}) == len(group)
                        and any(s.id in service_costs and service_costs[s.id] != raw_costs[s.id] for s in group)):
                    conflicts.append(group)
            await resolve_conflicts(session, conflicts, raw_costs, service_costs)
        if service_estimates is not None:
            from app.modules.order.freight_evidence import lookup
            estimates = await lookup(session, extra_ships)
        for key, extras in services.items():
            dated = [s for s in batches[key] if (s.raw or {}).get("created")]
            if not dated:
                continue
            # 在全单范围确定归属，按月份或业务员筛选时不重新分配
            anchor = min(dated, key=lambda s: (s.raw["created"], s.id))
            if anchor.id not in costs:
                continue
            # 先保留退货冲回后的原单成本，避免公司承担的缺失账单阻塞个人核算
            if service_estimates is not None:
                values = [number(estimates.get(b.io_id, {}).get("estimated")) for b, _, _ in extras]
                service_estimates[anchor.id] = sum(values) if None not in values else None
            owner_cost, owner_fee = costs[anchor.id], freight[anchor.id]
            # 只读比对沿用实际计入公司成本的出库批次，避免另猜关联。
            if service_links is not None:
                service_links[anchor.id] = [(ship, linked[ship.id]) for ship, _, _ in extras]
            for ship, bill, exempt in extras:
                extra_cost = service_costs.get(ship.id, outbound_total(ship))
                # 连续补发中，网页成本与实发成本冲突时不能叠加两笔。
                raw_total = outbound_total(ship)
                if key in chained and raw_total is not None and raw_total != extra_cost:
                    extra_cost = None
                if (not closed_day(ship) or (ship.id not in service_costs
                        and any(zero_cost_sale(i, fee_skus) for i in (ship.raw or {}).get("items") or []))):
                    extra_cost = None
                fee = bill.amount if bill and matches(ship, bill) else None
                if not exempt:
                    owner_cost = owner_cost + extra_cost if None not in (owner_cost, extra_cost) else None
                    owner_fee = owner_fee + fee if None not in (owner_fee, fee) else None
                for amounts, extra in ((costs, extra_cost), (freight, fee)):
                    previous = amounts.get(anchor.id)
                    amounts[anchor.id] = previous + extra if None not in (previous, extra) else None
            personal[anchor.id] = owner_cost, owner_fee
    return personal
