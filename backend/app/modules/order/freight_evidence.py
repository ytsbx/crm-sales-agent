"""JST freight report values per outbound. Never write payments or adopted bills."""
from collections import Counter
from datetime import date

from sqlalchemy import select, func

from app.core.timebase import to_business
from app.modules.erp.collection import record_digest
from app.modules.integration.model import ExternalRecord as Fact
from app.modules.shipment.model import JstShipment as Ship
from .jst_paid import paid_value, SYSTEM

KIND = "shipment_freight_report"


def identity(ship):
    raw = ship.raw or {}
    if str(raw.get("currency") or "").strip().upper() not in ("", "CNY", "RMB", "人民币"):
        raise ValueError("出库单仅支持人民币")
    return dict(order=str(ship.o_id), shop=str(ship.shop_id),
                tracking=str(raw.get("l_id") or "").strip())


def facts(ids):
    return select(Fact).where(Fact.system_type == SYSTEM, Fact.object_type == KIND,
                              Fact.shop_id == "*", Fact.currency == "CNY",
                              Fact.external_id == Fact.dedupe_key,
                              Fact.dedupe_key.in_([str(i) for i in ids]))


async def lookup(session, ships):
    by_io = {s.io_id:s for s in ships if s.status == "Confirmed"}
    result = {}
    ids = list(by_io)
    for pos in range(0, len(ids), 1000):
        for record in await session.scalars(facts(ids[pos:pos+1000])):
            ship = by_io[int(record.external_id)]
            data = record.payload or {}
            if all(data.get(k) == v for k,v in identity(ship).items()):
                result[ship.io_id] = data
    # A late second parcel can invalidate a previously unique tracking number.
    tracks = list({data["tracking"] for data in result.values()})
    shared = set()
    for pos in range(0, len(tracks), 500):
        shared.update(await session.scalars(select(Ship.q_l_id).where(
            Ship.status == "Confirmed", Ship.q_l_id.in_(tracks[pos:pos+500])
        ).group_by(Ship.q_l_id).having(func.count() > 1)))
    return {io: data for io, data in result.items() if data["tracking"] not in shared}


async def verified_splits(session, groups, payloads):
    """Reuse the sales checks, including receipt uniqueness outside the current period."""
    from app.modules.shipment.service import _verified_split_dues
    candidates = [group[0] for root, group in groups.items()
                  if len(group) == 1 and group[0].o_id == root
                  and "供销Plus" in (group[0].order_type or "")
                  and (payloads.get(root) or {}).get("is_split")]
    first = {ship.o_id: ship.id for ship in candidates}
    return await _verified_split_dues(session, candidates, payloads, first, set(first))


def privacy_zero_candidate(ship, payload, report, proof):
    """A temporary estimate only. Never persist it as an ERP amount."""
    return (
        ship.status == "Confirmed" and ship.order_type == "普通订单,供销Plus"
        and (ship.raw or {}).get("logistics_company") == "中通-天猫-隐私面单"
        and payload.get("status") == "Sent" and not payload.get("original_order_id")
        and not payload.get("service_parent_id") and not payload.get("unsupported_currency")
        and payload.get("currency") in (None, "RMB", "CNY")
        and str(payload.get("shop_id")) == str(ship.shop_id)
        and paid_value(payload.get("freight")) == paid_value(ship.freight) == paid_value(report.get("income")) == 0
        and report.get("estimated") is None
        and (proof.get("freight") is None or paid_value(proof["freight"]) == 0)
        and (proof.get("estimated_freight") is None or paid_value(proof["estimated_freight"]) == 0)
    )


def amounts(payload, proof, reports):
    """Use report expenses per parcel, never allocate order-level amounts to a split."""
    if proof and (paid_value(payload.get("amount")) != paid_value(proof.get("amount"))
                  or str(payload.get("shop_id")) != proof.get("shop_id")):
        proof = {}
    fee = paid_value(payload.get("freight"))
    if fee is None:
        fee = paid_value(proof.get("freight"))
    if fee is None and len(reports) == 1:
        fee = paid_value(reports[0].get("income"))
    costs = [paid_value(r.get("estimated")) for r in reports]
    if costs and all(c is not None for c in costs):
        return fee, sum(costs), "运费报表"
    fallback = paid_value(proof.get("estimated_freight"))
    if len(reports) == 1 and fallback:
        return fee, fallback, "订单利润公式"
    return fee, None, None


def field(value):
    value = str(value if value is not None else "").strip()
    if value in ("", "-", "—"):
        return None
    amount = paid_value(value)
    if amount is None:
        raise ValueError("运费字段格式异常")
    return str(amount)


async def store(session, rows, expected, start, end, captured):
    seen = set()
    valid = {}
    for r in rows:
        if any(str(r[k]).strip().upper() not in ("人民币","RMB","CNY")
               for k in ("账单币种","币种","货币") if k in r):
            raise ValueError("运费报表仅支持人民币")
        io = int(r["出库单号"])
        key = r["物流单号"].strip()
        if (io in seen or key not in expected or key in ("","-","0")
                or not start <= date.fromisoformat(r["发货时间"][:10]) <= end):
            raise ValueError("运费查询范围不符")
        seen.add(io)
        valid[io] = dict(order=r["内部订单号"].strip(), shop=r["店铺ID"].strip(),
                         tracking=key, estimated=field(r["系统运费支出"]), income=field(r["运费收入"]))
    if not valid:
        return 0
    counts = Counter(d["tracking"] for d in valid.values())
    ships = await session.scalars(select(Ship).where(Ship.io_id.in_(valid),
        Ship.status=="Confirmed").order_by(Ship.io_id).with_for_update())
    previous = {int(f.external_id):f for f in await session.scalars(facts(valid).with_for_update())}
    saved = 0
    for ship in ships:
        io = ship.io_id
        data = valid[io]
        if (expected[data["tracking"]] != io or counts[data["tracking"]] != 1
                or any(data[k] != v for k,v in identity(ship).items())):
            continue
        old = previous.get(io)
        if old and to_business(old.last_seen_at) >= to_business(captured):
            continue
        if old and all(old.payload.get(k)==v for k,v in identity(ship).items()):
            for k in ("income","estimated"):
                if data[k] is None:
                    data[k] = old.payload.get(k)
        record = dict(system_type=SYSTEM, object_type=KIND, shop_id="*", currency="CNY",
                      external_id=str(io), dedupe_key=str(io), payload=data)
        digest = record_digest(record)
        if old:
            old.payload, old.raw_digest, old.last_seen_at = data, digest, captured
            old.collected_count += 1
        else:
            session.add(Fact(**record, raw_digest=digest, first_seen_at=captured,last_seen_at=captured))
        saved += 1
    await session.flush()
    return saved
