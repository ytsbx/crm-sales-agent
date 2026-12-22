"""按聚水潭分销商编号归档，调用方控制归属范围和事务。"""
import unicodedata

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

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
    def normalized(value):
        return "".join(unicodedata.normalize("NFKC", value or "").casefold().split())

    # 只在出现新编号时查重。名称相同不表示同一家，保留待认领订单供人工核对。
    known = set()
    if any(p.drp_co_id not in links for p in partners):
        for full, short in await session.execute(select(Customer.name, Customer.short_name)
                                                 .where(Customer.deleted_at.is_(None))):
            known.update(normalized(v) for v in (full, short) if v)
    keys = []
    for partner in partners:
        key = partner.drp_co_id
        name = (partner.name or "").strip()
        cid = links.get(key)
        if not key.strip() or key == "0" or (cid is not None and cid not in active):
            result["skipped"] += 1
            continue
        if cid is None:
            if not name or len(name) > 200 or normalized(name) in known:
                result["skipped"] += 1
                continue
            known.add(normalized(name))
            note = f"聚水潭分销商编号 {key}"
            if partner.salesman:
                note += f"\n建档时聚水潭业务员 {partner.salesman}"
            customer = Customer(name=name, source="聚水潭分销商", owner_id=None,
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
