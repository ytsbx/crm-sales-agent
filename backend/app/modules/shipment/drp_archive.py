"""按聚水潭分销商编号归档，调用方控制归属范围和事务。"""
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.customer.company_identity import company_key, lock_company_keys
from app.modules.customer.model import Customer
from .model import ATTR_AUTO, ATTR_UNATTRIBUTED, JstDrpLink, JstDrpPartner, JstShipment


async def archive_partners(session: AsyncSession, *, partner_ids: set[str],
                           include_history: bool) -> dict:
    """仅处理显式选中的编号。新客户进公海，不按姓名推断归属。"""
    from .service import _distributor_key_present

    result = dict(created=0, linked=0, skipped=0, archived=0)
    if not partner_ids:
        return result
    await session.flush()
    partners = (await session.execute(
        select(JstDrpPartner).where(JstDrpPartner.drp_co_id.in_(partner_ids))
        .order_by(JstDrpPartner.drp_co_id).with_for_update()
    )).scalars().all()
    links = dict((await session.execute(
        select(JstDrpLink.drp_co_id, JstDrpLink.customer_id)
        .where(JstDrpLink.drp_co_id.in_(partner_ids)).with_for_update()
    )).all())
    active = set((await session.execute(select(Customer.id).where(
        Customer.id.in_(set(links.values())), Customer.deleted_at.is_(None),
        Customer.status == "active",
    ))).scalars())
    result["skipped"] = len(partner_ids) - len(partners)
    # 只在出现新编号时查重。名称相同不表示同一家，保留待认领订单供人工核对。
    known = set()
    new_names = [p.name for p in partners if p.drp_co_id not in links]
    if new_names:
        await lock_company_keys(session, new_names)
        for full, short in await session.execute(select(Customer.name, Customer.short_name)
                                                 .where(Customer.deleted_at.is_(None))):
            known.update(company_key(v) for v in (full, short) if v)
    keys = []
    for partner in partners:
        key = partner.drp_co_id
        name = (partner.name or "").strip()
        cid = links.get(key)
        if not key.strip() or key == "0" or (cid is not None and cid not in active):
            result["skipped"] += 1
            continue
        if cid is None:
            if not name or len(name) > 200 or company_key(name) in known:
                result["skipped"] += 1
                continue
            known.add(company_key(name))
            note = f"聚水潭分销商编号 {key}"
            if partner.salesman:
                note += f"\n建档时聚水潭业务员 {partner.salesman}"
            customer = Customer(name=name, customer_type="企业", source="聚水潭分销商", owner_id=None,
                                pool_status="public",
                                remark=note)
            session.add(customer)
            await session.flush()
            cid = customer.id
            session.add(JstDrpLink(drp_co_id=key, drp_name=name[:128], customer_id=cid))
            result["created"] += 1
        else:
            result["linked"] += 1
        keys.append(key)
    await session.flush()
    if include_history and keys:
        # 利用编号唯一索引一次更新，避免为每个分销商扫描全部出库单。
        customer_id = select(JstDrpLink.customer_id).where(
            JstDrpLink.drp_co_id == JstShipment.drp_co_id_from
        ).correlate(JstShipment).scalar_subquery()
        changed = await session.execute(update(JstShipment).where(
            JstShipment.drp_co_id_from.in_(keys), _distributor_key_present(),
            JstShipment.customer_id.is_(None),
            JstShipment.attribution_status == ATTR_UNATTRIBUTED,
        ).values(customer_id=customer_id, attribution_basis="drp_link", attribution_status=ATTR_AUTO)
        .execution_options(synchronize_session=False))
        result["archived"] = changed.rowcount
    return result


def _enterprise_candidates():
    return select(Customer).where(
        Customer.deleted_at.is_(None), Customer.status == "active",
        Customer.customer_type == "企业",
    )


def _matches(customer: Customer, key: str) -> bool:
    return bool(key) and key in (company_key(customer.name), company_key(customer.short_name))


async def pending_partner_links(session: AsyncSession, user, *, page: int, page_size: int) -> dict:
    """The queue is derived from unbound partners, so syncing again cannot duplicate a task."""
    from collections import defaultdict
    from sqlalchemy import func
    from app.modules.customer.service import apply_data_scope
    from .service import BOARD_VOID_STATUSES

    partners = (await session.scalars(select(JstDrpPartner).where(
        JstDrpPartner.name.is_not(None), JstDrpPartner.drp_co_id.not_in(["", "0"]),
        ~select(JstDrpLink.id).where(JstDrpLink.drp_co_id == JstDrpPartner.drp_co_id).exists(),
    ).order_by(JstDrpPartner.name, JstDrpPartner.id))).all()
    if not partners:
        return {"items": [], "total": 0}

    keys = {company_key(partner.name) for partner in partners}
    candidates = defaultdict(list)
    visible = await apply_data_scope(_enterprise_candidates(), user, session)
    for customer in await session.scalars(visible.order_by(Customer.id)):
        for key in keys & ({company_key(customer.name), company_key(customer.short_name)} - {""}):
            candidates[key].append({"id": customer.id, "name": customer.name,
                                    "short_name": customer.short_name, "region": customer.region})
    matches = [partner for partner in partners if candidates.get(company_key(partner.name))]
    visible_page = matches[(page - 1) * page_size:page * page_size]
    counts = defaultdict(dict)
    if visible_page:
        stmt = (select(JstShipment.drp_co_id_from, JstShipment.customer_id, func.count())
                .where(JstShipment.drp_co_id_from.in_([p.drp_co_id for p in visible_page]),
                       JstShipment.status.notin_(BOARD_VOID_STATUSES))
                .group_by(JstShipment.drp_co_id_from, JstShipment.customer_id))
        for key, customer_id, count in (await session.execute(stmt)).all():
            counts[key][customer_id] = count
    return {"items": [
        {"drp_co_id": partner.drp_co_id, "name": partner.name,
         "pending_shipments": counts[partner.drp_co_id].get(None, 0),
         "candidates": [dict(candidate, conflicting_shipments=sum(
             count for cid, count in counts[partner.drp_co_id].items()
             if cid is not None and cid != candidate["id"]
         )) for candidate in candidates[company_key(partner.name)]]}
        for partner in visible_page
    ], "total": len(matches)}


async def confirm_partner_link(session: AsyncSession, *, drp_co_id: str, customer_id: int, user) -> dict:
    """Confirm a pending binding without moving shipments already attributed elsewhere."""
    from app.core.audit import write_audit
    from app.core.errors import AppError, ErrorCode
    from app.modules.customer.visibility import assert_customer_in_scope
    from .service import BOARD_VOID_STATUSES, _backfill_link, _now

    partner = await session.scalar(select(JstDrpPartner).where(
        JstDrpPartner.drp_co_id == drp_co_id,
    ).with_for_update())
    customer = await session.scalar(_enterprise_candidates().where(Customer.id == customer_id).with_for_update())
    if (partner is None or drp_co_id in ("", "0") or customer is None
            or not _matches(customer, company_key(partner.name))):
        raise AppError(ErrorCode.PARAM_ERROR, "该分销商或候选档案已变化，请刷新后再核对", 422)
    await assert_customer_in_scope(session, user, customer)
    link = await session.scalar(select(JstDrpLink).where(
        JstDrpLink.drp_co_id == drp_co_id,
    ).with_for_update())
    if link:
        if link.customer_id == customer_id:
            return {"customer_id": customer_id, "linked_shipments": 0}
        raise AppError(ErrorCode.VERSION_CONFLICT, "该分销商已关联其他档案，请先核对现有关联", 409)

    inconsistent = await session.scalar(select(JstShipment.id).where(
        JstShipment.drp_co_id_from == drp_co_id,
        JstShipment.status.notin_(BOARD_VOID_STATUSES),
        JstShipment.customer_id.is_not(None),
        JstShipment.customer_id != customer_id,
    ).limit(1))
    if inconsistent is not None:
        raise AppError(ErrorCode.VERSION_CONFLICT, "已有出库记录挂在其他客户档案，请先核对归属", 409)

    session.add(JstDrpLink(drp_co_id=drp_co_id, drp_name=partner.name, customer_id=customer_id,
                           confirmed_by=user.id, confirmed_at=_now()))
    await session.flush()
    moved = await _backfill_link(session, kind="drp", key=drp_co_id, shop_id=None, customer_id=customer_id)
    await write_audit(session, operator_id=user.id, action="confirm_distributor_customer",
                      business_type="customer", business_id=customer_id,
                      after={"drp_co_id": drp_co_id, "linked_shipments": moved})
    return {"customer_id": customer_id, "linked_shipments": moved}
