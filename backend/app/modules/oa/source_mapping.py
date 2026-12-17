"""只读读取 CRM 快照。原订单行、履约凭证、客户报价分别校验。"""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from pydantic import ValidationError
from sqlalchemy import select

from app.core.draft_visibility import draft_scope
from app.core.data_scope import scoped_owner_ids
from app.modules.order.jst_order_read import assigned_orders_stmt, service_kind
from app.modules.order.jst_order_store import JstOrder
from app.modules.quote.model import QuoteItem, QuoteVersion
from app.modules.quote.service import get_visible_quote
from app.modules.quote.version_lines import sku_groups, unmatched_reason
from app.modules.shipment.model import JstShipment

from .handoff_models import CommercialLine, Comparison, Cost, Fulfillment, Portion


class MissingEvidence(ValueError):
    pass


async def quote_comparison(session, *, user, quote_id, base_version, current_version, revision, as_of,
                           process_refs=None):
    quote, rows = await _quote_rows(session, user, quote_id, base_version, current_version)
    if (len(rows) != 2 or [v.version_no for v, _ in rows] != [base_version, current_version]
            or rows[1][0].id != quote.current_version_id or base_version >= current_version):
        raise MissingEvidence("需要历史版本与当前版本各一条可定位的报价明细")
    return _compare_pair(quote.quote_no, rows, base_version, current_version, revision, as_of, process_refs)


async def _quote_rows(session, user, quote_id, base_version, current_version):
    if not user.has("quote:view") or not user.has("price:manage"):
        raise PermissionError("缺少报价或成本权限")
    quote = await get_visible_quote(session, user, quote_id)
    rows = (await session.execute(
        select(QuoteVersion, QuoteItem).join(QuoteItem, QuoteItem.quote_version_id == QuoteVersion.id)
        .where(QuoteVersion.quote_id == quote.id, draft_scope(QuoteVersion, user.id),
               QuoteVersion.version_no.in_([base_version, current_version]))
        .order_by(QuoteVersion.version_no, QuoteItem.id))).all()
    if any(v.currency != "CNY" for v, _ in rows):
        raise ValueError("仅支持人民币")
    return quote, rows


@dataclass(frozen=True)
class LineReview:
    base_ids: tuple[int, ...]
    current_ids: tuple[int, ...]
    comparison: Comparison | None
    reason: str | None


async def quote_line_reviews(session, *, user, quote_id, base_version, current_version,
                             revision, as_of, process_refs=None):
    """内部逐项核对。多行不写入按报价版本唯一的单商品归档。"""
    quote, rows = await _quote_rows(session, user, quote_id, base_version, current_version)
    versions = {v.version_no: v for v, _ in rows}
    if (base_version >= current_version or base_version not in versions
            or current_version not in versions or versions[current_version].id != quote.current_version_id):
        raise MissingEvidence("需要历史版本和当前版本的报价明细")
    before = [i for v, i in rows if v.version_no == base_version]
    after = [i for v, i in rows if v.version_no == current_version]
    reviews = []
    for left, right in sku_groups(before, after).values():
        reason = unmatched_reason(left, right)
        comparison = None
        if not reason:
            try:
                comparison = _compare_pair(quote.quote_no,
                    [(versions[base_version], left[0]), (versions[current_version], right[0])],
                    base_version, current_version, revision, as_of, process_refs)
                reason = comparison.reason
            except MissingEvidence as exc:
                reason = str(exc)
            except ValidationError as exc:
                if exc.title != Cost.__name__:
                    raise
                reason = "商品或成本凭证格式无效"
        reviews.append(LineReview(tuple(i.id for i in left), tuple(i.id for i in right),
                                  comparison, reason))
    for v, item in rows:
        if not item.sku_id or item.inquiry_id:
            old = v.version_no == base_version
            reviews.append(LineReview((item.id,) if old else (), () if old else (item.id,),
                                      None, "缺少可核对的标准商品"))
    return reviews


def _compare_pair(quote_no, rows, base_version, current_version, revision, as_of, process_refs):
    costs = []
    for version, item in rows:
        if version.currency != "CNY":
            raise ValueError("仅支持人民币")
        if (version.pricing_basis != "actual_pass_through" or not item.sku_id
                or item.inquiry_id or not item.unit_snapshot or not item.sku_code_snapshot
                or not item.cost_complete_snapshot or not item.cost_present_snapshot
                or item.cost_snapshot is None or item.cost_snapshot < 0):
            raise MissingEvidence("缺少完整的商品、单位或不含税成本快照")
        costs.append(Cost(item_ref=item.sku_code_snapshot, version=version.version_no,
            lot_ref=None, basis="reference", unit=item.unit_snapshot, material_per_unit=None,
            unit_cost=format(item.cost_snapshot, "f"), currency="CNY", tax_mode="TAX_EXCLUSIVE",
            evidence_refs=[f"quote-item-{item.id}"]))
    left, right = (item for _, item in rows)
    reason = None
    if left.sku_id != right.sku_id or costs[0].item_ref != costs[1].item_ref:
        reason = "商品不同"
    elif costs[0].unit != costs[1].unit:
        reason = "计量单位不同"
    elif not (left.spec_snapshot or "").strip() or left.spec_snapshot != right.spec_snapshot:
        reason = "规格缺失或不同"
    elif left.quantity <= 0 or left.quantity != right.quantity:
        reason = "报价批量不同或无效"
    elif not process_refs or not all(process_refs.get(item.id) for item in (left, right)):
        reason = "缺少工艺版本凭证"
    elif process_refs[left.id] != process_refs[right.id]:
        reason = "工艺版本不同"
    else:
        for cost, item in zip(costs, (left, right)):
            cost.evidence_refs.append(process_refs[item.id])
    return Comparison(quote_ref=quote_no, base_version=base_version,
        current_version=current_version, revision=revision, as_of=as_of, base=costs[0],
        current=costs[1], comparable=reason is None, reason=reason)


def positive_id(value):
    text = str(value)
    if not text.isascii() or not text.isdecimal() or int(text) <= 0:
        raise MissingEvidence("缺少有效的原行或出库明细编号")
    return int(text)


def quantity(value):
    try:
        qty = Decimal(str(value))
    except InvalidOperation as exc:
        raise MissingEvidence("缺少有效数量") from exc
    if not qty.is_finite() or qty <= 0 or qty >= 10**16 or qty.as_tuple().exponent < -4:
        raise MissingEvidence("数量超出可核对范围")
    return qty


async def shipment_facts(session, *, user, order_id):
    if not user.has("order:view"):
        raise PermissionError("缺少订单权限")
    owners = await scoped_owner_ids(session, user)
    stmt = select(JstOrder).where(JstOrder.order_id == order_id)
    if owners is not None:
        stmt = stmt.where(JstOrder.order_id.in_(assigned_orders_stmt(owners)))
    order = await session.scalar(stmt)
    if not order:
        raise MissingEvidence("没有可见订单")
    data = order.payload
    if data.get("unsupported_currency") or str(data.get("currency") or "CNY").strip().upper() not in ("RMB", "CNY"):
        raise ValueError("仅支持人民币")
    if (data.get("status") != "Sent" or data.get("is_merge") or data.get("is_split") or data.get("original_order_id")
            or service_kind(data.get("order_type")) or data.get("replacement_only")):
        raise MissingEvidence("需核对原单、拆单或售后关系")
    lines = data.get("fulfillment_lines") or []
    if not lines or len(lines) != len(data.get("items") or []):
        raise MissingEvidence("缺少原订单行号")
    result = {}
    for line in lines:
        oid = positive_id(line.get("oi_id"))
        if oid in result or not line.get("sku") or line.get("type") == "no_deliver":
            raise MissingEvidence("原订单行不唯一或不属于实物")
        result[oid] = dict(sku=line["sku"], unit=line.get("unit"),
                           qty=quantity(line.get("quantity")), batches={},
                           bundle=line.get("type") == "combine", components={})
    shipments = (await session.scalars(select(JstShipment).where(
        JstShipment.o_id == order_id, JstShipment.status == "Confirmed"))).all()
    seen = set()
    for shipment in shipments:
        if owners is not None and shipment.sales_owner_id not in owners:
            raise PermissionError("出库明细超出授权范围")
        raw = shipment.raw or {}
        if str(raw.get("currency") or "CNY").upper() not in ("RMB", "CNY"):
            raise ValueError("仅支持人民币")
        if not raw.get("items") or service_kind(shipment.order_type):
            raise MissingEvidence("缺少有效的原单出库明细")
        for item in raw["items"]:
            line = result.get(positive_id(item.get("oi_id")))
            detail = positive_id(item.get("ioi_id"))
            if not line or detail in seen:
                raise MissingEvidence("出库明细重复或无法匹配订单行")
            seen.add(detail)
            if line["bundle"]:
                if line["sku"] != item.get("combine_sku_id") or not item.get("sku_id"):
                    raise MissingEvidence("套装与原订单不一致")
                line["components"][detail] = (item["sku_id"], quantity(item.get("qty")))
                line["batches"][detail] = (shipment.io_id, quantity(item.get("combine_sku_qty")))
                continue
            if line["sku"] != item.get("sku_id") or item.get("combine_sku_id"):
                raise MissingEvidence("商品与原订单不一致")
            if item.get("unit") and line["unit"] and item["unit"] != line["unit"]:
                raise MissingEvidence("出库与订单计量单位不同")
            line["unit"] = line["unit"] or item.get("unit")
            line["batches"][detail] = (shipment.io_id, quantity(item.get("qty")))
    for line in result.values():
        line["shipped"] = batch_quantity(line, line["batches"])
        if line["shipped"] > line["qty"]:
            raise MissingEvidence("出库量超过订单行数量")
    return result


def batch_quantity(line, details):
    """同一原订单行、同一出库单的各组件共用套数，必须整组核对。"""
    if not line["bundle"]:
        return sum((line["batches"][d][1] for d in details), Decimal(0))
    counts = {}
    for detail in details:
        batch, qty = line["batches"][detail]
        if counts.setdefault(batch, qty) != qty:
            raise MissingEvidence("同一出库单的套装数量不一致")
    if any(batch in counts and detail not in details
           for detail, (batch, _) in line["batches"].items()):
        raise MissingEvidence("同批套装组件不能分配至不同份额")
    return sum(counts.values(), Decimal(0))


@dataclass(frozen=True)
class VerifiedAllocation:
    """来自已核实的原行分配，明确标记每笔聚水潭出库明细对应的份额。"""
    order_id: int
    oi_id: int
    crm_line_id: int
    portion: Portion
    detail_ids: tuple[int, ...]


async def order_fulfillment(session, *, user, order_id, allocations, finance_cleared,
                            commercial_status, revision, as_of):
    """不从支付金额推断签收或结清，不将工厂出库镜像另计一次。"""
    facts = await shipment_facts(session, user=user, order_id=order_id)
    if type(finance_cleared) is not bool or not commercial_status:
        raise MissingEvidence("缺少结清或商业状态凭证")
    groups = {}
    for allocation in allocations:
        if allocation.order_id != order_id or allocation.oi_id not in facts:
            raise MissingEvidence("履约凭证未关联本单原行")
        groups.setdefault(allocation.oi_id, []).append(allocation)
    lines = []
    for oid, line in facts.items():
        parts = groups.get(oid, [])
        if not line["unit"] or len({p.crm_line_id for p in parts}) != 1:
            raise MissingEvidence("原行映射或计量单位不完整")
        batches = line["batches"]
        seen = set()
        portions = []
        for part in parts:
            proof = part.portion
            refs = list(proof.evidence_refs)
            for detail in part.detail_ids:
                if detail in seen or detail not in batches:
                    raise MissingEvidence("履约份额引用重复或未知出库明细")
                seen.add(detail)
                io_id, _ = batches[detail]
                refs.append(f"jst-{io_id}-{detail}")
            if not proof.confirmed or batch_quantity(line, part.detail_ids) != Decimal(proof.shipped):
                raise MissingEvidence("履约凭证与已确认出库量不一致")
            portions.append(Portion.model_validate({**proof.model_dump(),
                "evidence_refs": list(dict.fromkeys(refs))}))
        if set(batches) != seen:
            raise MissingEvidence("仍有出库明细未定位到履约份额")
        allocated = sum(Decimal(p.allocated) for p in portions)
        shipped = sum(Decimal(p.shipped) for p in portions)
        signed = sum(Decimal(p.signed) for p in portions)
        lines.append(CommercialLine(crm_line_id=parts[0].crm_line_id, unit=line["unit"],
            effective_qty=format(line["qty"], "f"), unassigned=format(line["qty"] - allocated, "f"),
            portions=portions, shipped=format(shipped, "f"), signed=format(signed, "f"),
            outstanding=format(line["qty"] - shipped, "f")))
    return Fulfillment(order_no=str(order_id), revision=revision, as_of=as_of, complete=True,
        lines=lines, finance_cleared=finance_cleared, commercial_status=commercial_status)
