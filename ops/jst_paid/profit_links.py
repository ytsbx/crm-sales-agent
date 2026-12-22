"""Only restore missing service references, never import payment or cost fields."""
from sqlalchemy import select, text
from resource_guard import check_capacity


def link(row, snapshot, ref, shop, distributor):
    from app.modules.shipment.outbound_cost import number
    if not ref or not shop or not distributor or row.get('online_order_no') != ref:
        return
    for p in (row, snapshot):
        if (p.get('status') != 'Sent' or p.get('unsupported_currency')
                or p.get('currency') not in (None, '', 'CNY', 'RMB')
                or p.get('shop_id') != shop or str(p.get('distributor_id')) != distributor
                or set(str(p.get('order_type')).split(',')) != {'补发订单','供销Plus'}
                or number(p.get('amount')) != 0 or number(p.get('paid_amount')) != 0
                or any(p.get(k) for k in ('payment_conflict','is_split','is_merge','merged_split','split_receipt'))):
            return
    parent, case = (str(row.get(k) or '') for k in ('service_parent_id','service_case_id'))
    if (all(x.isascii() and x.isdecimal() and 0 < int(x) < 2**63 for x in (parent,case))
            and parent != str(row.get('order_id')) and (not snapshot.get('service_parent_id') and not snapshot.get('service_case_id')
                or (snapshot.get('service_parent_id'),snapshot.get('service_case_id'))==(parent,case))):
        return parent,case


def eligible_cost(ship, ref):
    from app.modules.shipment.outbound_cost import fill_missing, number
    raw = ship.raw or {}
    if raw.get('_web_cost') or not raw.get('items') or len(raw['items']) != len(ref.get('items') or []):
        return False
    preview = fill_missing(raw, ref)
    return (preview != raw and all(i.get('cost_price') is None for i in raw['items'])
            and all(number(i.get('cost_price')) for i in preview['items']))


async def recover(factory, *, selected=None):
    from app.modules.order.jst_order_store import JstOrder as O, read_page
    from app.modules.shipment.model import JstShipment as S
    from app.modules.integration.model import ExternalRecord as E
    async with factory() as session:
        ids = list(await session.scalars(text("""
          SELECT order_id FROM jst_orders WHERE q_service_parent_id IS NULL
          AND q_order_type LIKE '%补发订单%' AND q_order_type LIKE '%供销Plus%'
          AND payload->>'status'='Sent' AND payload->>'amount' ~ '^0([.]0+)?$'
          AND payload->>'paid_amount' ~ '^0([.]0+)?$' AND online_order_no IS NOT NULL
          ORDER BY synced_at LIMIT 20""")))
    if selected:
        if len(selected)>20 or any(type(k) is not int or k<=0 for k in selected):
            raise ValueError("invalid recovery scope")
        ids=list(selected)
    saved = 0
    for oid in ids:
        check_capacity()
        page = await read_page({'verify_o_ids':[oid]})
        if page.get('has_next') is not False or page.get('checked_ids') != [oid] or len(page['items']) != 1:
            continue
        row = page['items'][0]
        if str(row.get('order_id')) != str(oid):
            continue
        async with factory.begin() as session:
            order = await session.get(O, oid)
            if not order or not order.online_order_no:
                continue
            ref = order.online_order_no
        check_capacity()
        group = await read_page(dict(so_ids=[ref], page_index=1, page_size=100))
        if group.get('has_next') is not False:
            continue
        matches = [r for r in group['items'] if str(r.get('order_id')) == str(oid)]
        if len(matches) != 1:
            continue
        async with factory.begin() as session:
            order = await session.get(O, oid, with_for_update=True)
            if not order or order.online_order_no != ref:
                continue
            ships = list(await session.scalars(select(S).where(S.o_id==oid,S.status=='Confirmed').with_for_update(read=True)))
            if len(ships)!=1 or ships[0].so_id != ref:
                continue
            ship = ships[0]
            args = order.payload,ref,ship.shop_id,ship.drp_co_id_from
            pair = link(row,*args)
            if not pair or link(matches[0],*args)!=pair:
                continue
            parent,case = pair
            source = await session.get(O,int(parent))
            if (not source or source.online_order_no!=ref or source.payload.get('shop_id')!=ship.shop_id
                    or str(source.payload.get('distributor_id'))!=ship.drp_co_id_from
                    or source.payload.get('status')!='Sent' or source.payload.get('service_parent_id') or source.payload.get('unsupported_currency')):
                continue
            cases = list(await session.scalars(select(E.payload).where(E.system_type=='jushuitan',
                E.object_type=='order_after_sale',E.order_key==parent,E.shop_id=='*')))
            if not any(str(p.get('case_id'))==case and p.get('status')=='Confirmed' and p.get('type')=='补发' for p in cases):
                continue
            if not order.payload.get('service_parent_id'):
                order.payload = dict(order.payload,service_parent_id=parent,service_case_id=case)
                saved += 1
            if not selected or selected.get(oid)!=int(parent):
                continue
            parents=list(await session.scalars(select(S).where(S.o_id==int(parent),S.status=='Confirmed')))
            if len(parents)!=1 or parents[0].shop_id!=ship.shop_id or parents[0].drp_co_id_from!=ship.drp_co_id_from:
                continue
            io=parents[0].io_id
        from app.modules.shipment.service import _read_page_default
        from app.modules.shipment.outbound_cost import reconcile_costs
        check_capacity()
        resp=await _read_page_default(dict(io_ids=[io],page_index=1))
        if resp.get('page')!=1 or resp.get('has_next') is not False or len(resp['records'])!=1:
            continue
        live=resp['records'][0]
        async with factory.begin() as session:
            current=await session.get(O,oid,with_for_update=True)
            original=await session.get(O,int(parent),with_for_update=True)
            if (not current or not original or original.payload.get('status')!='Sent'
                    or current.payload.get('service_parent_id')!=parent
                    or current.payload.get('service_case_id')!=case
                    or link(row,current.payload,ref,ship.shop_id,ship.drp_co_id_from)!=pair):
                continue
            records=list(await session.scalars(select(S).where(S.o_id==int(parent),S.status=='Confirmed').with_for_update()))
            if len(records)!=1 or records[0].io_id!=io or not eligible_cost(records[0],live):
                continue
            await reconcile_costs(session,[live])
            print("原单实发成本已核验",parent,flush=True)
    print('免费补发候选',len(ids),'核实关联',saved,flush=True)
    return saved
