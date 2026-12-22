"""只读诊断漏发补寄。网页金额、公司成本、补寄账单独立核验，不修改原始金额。"""
from collections import Counter, defaultdict
import re


def _id(value):
    text = str(value or '')
    return text if re.fullmatch('[1-9][0-9]{0,18}', text) and int(text) < 2**63 else None


class UnsupportedCurrency(ValueError):
    pass


def _validate_sources(row, child, order, original, cases, live=None):
    from app.modules.shipment.outbound_cost import number
    shipments = [s.raw or {} for s in (original, child) if s]
    sources = [row, order, *shipments, *cases]
    if live is not None:
        sources.append(live)
    for data in sources:
        if isinstance(data, dict) and (data.get('unsupported_currency')
                                      or data.get('currency') not in (None, '', 'CNY', 'RMB')):
            raise UnsupportedCurrency('仅支持人民币')
    if not all(isinstance(data, dict) for data in sources):
        raise ValueError('订单或售后凭证格式异常')
    if not _id(row.get('oid')) or not _id(row.get('outbound')):
        raise ValueError('缺有效内部单号或出库单号')
    if 'order_id' in order and _id(order['order_id']) != _id(row['oid']):
        raise ValueError('补发订单快照单号与出库不符')
    if live is not None and _id(live.get('order_id')) != _id(row['oid']):
        raise ValueError('实时补发单号与出库不符')
    for ship in (original, child):
        if ship is None:
            continue
        data = ship.raw or {}
        for name in ('o_id', 'io_id', 'order_type', 'shop_id', 'drp_co_id_from', 'status'):
            if data.get(name) not in (None, '') and str(data[name]).strip() != str(getattr(ship, name)):
                raise ValueError('补发或原单的出库原文与快照不符')
        lines = data.get('items')
        if lines is not None and (not isinstance(lines, list) or not all(isinstance(i, dict) for i in lines)):
            raise ValueError('出库明细格式异常')
    if any(row.get(k) is not None and number(row[k]) is None for k in ('reportedCost', 'shippedCost')):
        raise ValueError('成本凭证金额异常')


def classify_replacement(evidence, *, child=None, order=None, original=None, cases=(),
                         siblings=(), company_cost=None):
    """siblings、company_cost 来自 shipment_costs 的同一次公司核算，包含本次补发。"""
    from app.modules.analytics.return_cost import unit_costs
    from app.modules.payment.jst_exceptions import zero_evidence
    from app.modules.shipment.outbound_cost import PART_SKU, number, zero_cost_sale

    order = order or {}
    _validate_sources(evidence, child, order, original, cases)
    parent = _id(order.get('service_parent_id'))
    case_id = _id(order.get('service_case_id'))
    missing = []
    result = dict(originalId=parent, caseId=case_id, linked=False, freightOnly=False, missing=missing)
    if (not child or child.status != 'Confirmed' or str(child.o_id) != evidence['oid']
            or str(child.io_id) != evidence['outbound']):
        missing.append('缺唯一确认补发出库或运单共用')
        return dict(result, status='需出库证据')
    raw = child.raw or {}
    tags = re.split('[,，]', str(child.labels or ''))
    if (set((child.order_type or '').split(',')) != {'补发订单', '供销Plus'}
            or not any(re.fullmatch(r'(?:[一-鿿A-Za-z0-9]+仓)?漏发', tag.strip()) for tag in tags)
            or any('质量问题' in tag or '错发' in tag for tag in tags)):
        missing.append('未核实为纯漏发补寄')
    items = raw.get('items') or []
    skus = [str(i.get('sku_id') or '').strip() for i in items]
    if not all(skus):
        missing.append('缺补发商品物料编码')
    if PART_SKU in skus:
        missing.append('BFPJ 缺实际物料编码和原单对应凭证')
    if (not parent or not original or str(original.o_id) != parent or original.status != 'Confirmed'
            or original.o_id == child.o_id or original.io_id == child.io_id
            or not child.drp_co_id_from or child.drp_co_id_from != original.drp_co_id_from
            or child.drp_co_id_from != str(order.get('distributor_id') or '')
            or not child.shop_id or child.shop_id != original.shop_id or child.shop_id != order.get('shop_id')
            or set((original.order_type or '').split(',')) != {'普通订单', '供销Plus'}):
        missing.append('缺唯一原单、店铺或分销商关联')
    elif (not case_id or len(cases) != 1 or str(cases[0].get('case_id')) != case_id
          or str(cases[0].get('order_id')) != parent or cases[0].get('status') != 'Confirmed'
          or cases[0].get('type') != '补发'):
        missing.append('需核实唯一已确认补发售后单')
    else:
        result['linked'] = True
        case = cases[0]
        if (number(case.get('refund_amount')) != 0 or case.get('return_lines') != []
                or case.get('buyer_received_refund') is not None and number(case['buyer_received_refund']) != 0):
            missing.append('未排除原单退款或退回')
    if (not zero_evidence(order) or number(order.get('paid_amount')) != 0 or order.get('split_receipt')
            or order.get('order_type') != child.order_type
            or any(v is not None and number(v) != 0 for v in (child.pay_amount, child.buyer_paid_amount))):
        missing.append('缺补发零收入凭证')
    if (len(siblings) != 1 or siblings[0].io_id != child.io_id or not raw.get('l_id')
            or not original or not (original.raw or {}).get('l_id')
            or original.raw['l_id'] == raw['l_id']):
        missing.append('未排除重复补发或共用运单')
    lines = unit_costs(child)
    if (number(evidence.get('shippedCost')) or any(number(i.get('cost_price')) for i in items)):
        return dict(result, status='补发存在正成本，需另核')
    if (not lines or any(zero_cost_sale(i) for i in items)
            or evidence.get('reportedCost') is not None and number(evidence['reportedCost']) != 0):
        missing.append('缺补发无新增成本的出库行凭证')
    if result['linked']:
        source = unit_costs(original) or []
        billed = {sku: qty for sku, qty, price in source if sku and price > 0}
        if (not source or len(billed) != len(source) or not lines
                or len({sku for sku, _, _ in lines}) != len(lines)
                or any(qty > billed.get(sku, 0) for sku, qty, _ in lines)
                or number(company_cost) != sum(qty * price for _, qty, price in source)):
            missing.append('原单同物料已计成本且未冲回的凭证不足')
    result['freightOnly'] = not missing
    if not missing:
        return dict(result, status='建议只计补寄运费，金额以实结账单为准')
    return dict(result, status='原单已关联，成本待核' if result['linked'] else '需原单或售后证据')


def _compare_live(result, snapshot, live):
    """实时单据只提供查找线索，不能替换快照或单独证明公司已计成本。"""
    from app.modules.payment.jst_exceptions import zero_evidence
    from app.modules.shipment.outbound_cost import number
    issues = []
    if live is None:
        issues.append('实时原单接口缺少补发记录')
    elif snapshot is None:
        issues.append('缺补发订单快照，实时关联仅供核查')
    else:
        for key, label in [('service_parent_id', '原单号'), ('service_case_id', '售后单号'),
                           ('shop_id', '店铺'), ('distributor_id', '分销商'), ('order_type', '订单类型')]:
            if str(snapshot.get(key) or '') != str(live.get(key) or ''):
                issues.append('实时' + label + '与快照不一致')
        if (not zero_evidence(live) or number(live.get('paid_amount')) != 0 or live.get('split_receipt')):
            issues.append('实时补发未证实零收入')
    if issues:
        result['missing'].extend(issues)
        if result['freightOnly']:
            result.update(freightOnly=False, status='补寄凭证不完整或冲突，需核实')


async def diagnose_replacements(session, evidence, *, originals=None):
    """给 cost_gaps 的 pendingEvidence 添加 replacement 诊断。仅修改传入列表，不写库。"""
    from sqlalchemy import select
    from app.modules.analytics.customer_margin import shipment_costs
    from app.modules.integration.model import ExternalRecord as E
    from app.modules.order.jst_after_sales import SYSTEM, KIND
    from app.modules.order.jst_order_store import JstOrder as O
    from app.modules.shipment.model import JstShipment as S
    from profit_compare import shared_parcel

    if not evidence:
        return evidence
    counts = Counter(_id(row.get('oid')) for row in evidence)
    ids = [int(key) for key in counts if key]
    snapshots = {str(k): v or {} for k, v in await session.execute(
        select(O.order_id, O.payload).where(O.order_id.in_(ids)))}
    orders = snapshots.copy()
    for key, live in (originals or {}).items():
        if (key in counts and key not in snapshots and isinstance(live, dict)
                and _id(live.get('order_id')) == key and live.get('status') == 'Sent'
                and _id(live.get('service_parent_id')) and _id(live.get('service_case_id'))
                and set(str(live.get('order_type') or '').split(',')) == {'补发订单', '供销Plus'}):
            orders[key] = live
    parents = {p for v in orders.values() if isinstance(v, dict) and (p := _id(v.get('service_parent_id')))}
    ships = {str(ship.o_id): ship for ship in await session.scalars(select(S).where(
        S.status == 'Confirmed', S.o_id.in_(ids + list(map(int, parents))), ~shared_parcel(S)))}
    cases = defaultdict(list)
    links, costs = {}, {}
    if parents:
        for key, payload in await session.execute(select(E.order_key, E.payload).where(
                E.system_type == SYSTEM, E.object_type == KIND, E.shop_id == '*', E.order_key.in_(parents))):
            cases[key].append(payload or {})
    pending, parent_ships = [], {}
    for row in evidence:
        key = _id(row.get('oid'))
        order = orders.get(key, {})
        parent = _id(order.get('service_parent_id')) if isinstance(order, dict) else None
        original = ships.get(parent)
        child = ships.get(key)
        try:
            _validate_sources(row, child, order, original, cases[parent], (originals or {}).get(key))
        except ValueError as exc:
            row['replacement'] = dict(originalId=parent, caseId=None, linked=False, freightOnly=False,
                                      rejected=isinstance(exc, UnsupportedCurrency), invalid=True, status=str(exc), missing=[str(exc)])
            continue
        if original:
            parent_ships[parent] = original
        pending.append((row, key, child, order, parent, original))
    if parent_ships:
        costs, _, _ = await shipment_costs(session, list(parent_ships.values()), service_links=links)
    for row, key, child, order, parent, original in pending:
        anchor = original.id if original else None
        row['replacement'] = classify_replacement(
            row, child=child if counts[key] == 1 else None, order=order,
            original=original, cases=cases[parent], company_cost=costs.get(anchor),
            siblings=[ship for ship, _ in links.get(anchor, [])])
        if originals is not None:
            _compare_live(row['replacement'], snapshots.get(key), originals.get(key))
    return evidence
