"""Shipment-bound website evidence for sales only. Never a payment or customer link."""
from datetime import UTC, datetime
from sqlalchemy import select

from app.modules.erp.collection import record_digest
from app.modules.integration.model import ExternalRecord as E
from app.modules.order.jst_paid import paid_value
from app.modules.shipment.model import JstDrpPartner

KIND = 'supply_split_review'


def replacement(cases):
    if not isinstance(cases, list) or len(cases) != 1 or not isinstance(cases[0], dict):
        return False
    case = cases[0]
    return (isinstance(case.get('case'), str) and case['case'].isdecimal()
            and not case['case'].startswith('0') and case.get('kind') == '补发'
            and case.get('status') == '已确认'
            and paid_value(case.get('amount')) == paid_value(case.get('qty')) == 0)


async def save_reviews(session, observations):
    """One current observation per order. Changed or ambiguous cases revoke eligibility."""
    if not observations:
        return
    existing = {r.external_id: r for r in await session.scalars(select(E).where(
        E.system_type == 'jushuitan', E.object_type == KIND, E.shop_id == '*',
        E.external_id.in_(list(observations))))}
    now = datetime.now(UTC)
    for key, payload in observations.items():
        if not key.isdecimal() or not payload.get('digest'):
            raise ValueError('缺少出库凭证')
        row = existing.get(key)
        if row is None:
            if not replacement(payload.get('cases')) and not payload.get('partner'):
                continue
            row = E(system_type='jushuitan', shop_id='*', object_type=KIND, external_id=key,
                    dedupe_key=key, currency='CNY', first_seen_at=now)
            session.add(row)
        if row.payload != payload:
            row.payload = payload
            row.raw_digest = record_digest(dict(external_id=key, payload=payload))
            row.last_seen_at = now


async def reviews(session, keys):
    evidence = {}
    for row in await session.scalars(select(E).where(
            E.system_type == 'jushuitan', E.object_type == KIND, E.shop_id == '*',
            E.external_id.in_(keys), E.external_id == E.dedupe_key, E.currency == 'CNY')):
        if isinstance(row.payload, dict):
            evidence[int(row.external_id)] = row.payload
    ids = {p['partner'] for p in evidence.values() if isinstance(p.get('partner'), str)}
    names = dict((await session.execute(select(JstDrpPartner.drp_co_id, JstDrpPartner.name).where(
        JstDrpPartner.drp_co_id.in_(ids), JstDrpPartner.status == '生效'))).all()) if ids else {}
    return evidence, names


def verified_partner(ship, order, proof, names):
    partner = ship.drp_co_id_from
    d = order.payload
    return bool(partner and names.get(partner) and ship.raw_digest and d.get('distributor_id')
                and proof.get('source') == '供销已发货'
                and proof.get('digest') == ship.raw_digest
                and proof.get('partner') == partner and proof.get('name') == names[partner] == d.get('distributor_name')
                and proof.get('shop') == ship.shop_id == str(d.get('shop_id'))
                and proof.get('online') and proof['online'] == order.online_order_no
                and proof.get('previous') == str(d['distributor_id'])
                and paid_value(proof.get('due')) == paid_value(d.get('amount')))


def free_reship(order, ship, original, exports, reports):
    d = order.payload
    def lines(s):
        return [(i.get('sku_id'), i.get('qty')) for i in (s.raw or {}).get('items', []) if isinstance(i, dict)]
    items = lines(original)
    return (ship.order_type == d.get('order_type') == '补发订单,供销Plus'
            and '供应商补发' in (ship.labels or '') and '特殊单' not in ship.labels
            and ship.status == 'Confirmed' and d.get('status') == 'Sent'
            and ship.shop_id == original.shop_id == str(d.get('shop_id'))
            and ship.drp_co_id_from == original.drp_co_id_from == str(d.get('distributor_id'))
            and len(items) == 1 and items[0][0] and paid_value(items[0][1]) and items == lines(ship)
            and d.get('channel') == '供销分销' and not reports and exports == (0, 0)
            and not any(d.get(k) for k in ('is_merge','merged_split','payment_conflict',
                                           'invalid_payment_fields','unsupported_currency','sales_review'))
            and ship.pay_amount in (None, 0)
            and paid_value(d.get('amount')) == paid_value(d.get('paid_amount')) == 0)
