import pytest
from sqlalchemy import select

from app.core.errors import AppError
from app.modules.product import jst_sync, packing_links as packing
from app.modules.product.field_overrides import has_manual_override, mark_manual_override
from app.modules.product.model import Sku
from app.modules.product.router import edit_packaging
from app.modules.product.schema import SkuUpdate
from test_jst_product_sync import catalog, record
from test_packing_copy import DIMENSIONS, links, confirm, request, styles, user
from test_product_bundles import bundle, bundles

pytestmark = pytest.mark.anyio


async def edit(session, sku, **changes):
    current = await packing.view(session, sku)
    expected = {k: None if v is None else str(v) for k, v in zip(changes, packing.values(current, changes))}
    payload = SkuUpdate(**changes, expected_fields=expected)
    return (await edit_packaging(sku.id, payload, request, user, session))['data']


async def test_clear_bundle_resumes_main_without_releasing_manual_net_weight(styles):
    db, session, source, *_ = styles
    await jst_sync.apply_records(session, [record(5, name='普通浴袋', weight='0.100')])
    await jst_sync.apply_records(session, [bundle(items=[
        {'src_sku_id': 'SKU-1', 'qty': 1}, {'src_sku_id': 'SKU-5', 'qty': 1},
    ])], kind='bundle')
    kit = db.scalars(select(Sku).where(Sku.jst_bundle_code.is_not(None))).one()
    source.unit_net_weight = 2
    mark_manual_override(kit, 'unit_net_weight', user_id=2)
    db.commit()
    assert (await packing.view(session, kit)).bulk_length == 710
    await edit(session, kit, bulk_length=690)
    await edit(session, source, bulk_length=720)
    assert (await packing.view(session, kit)).bulk_length == 690
    await edit(session, kit, **dict.fromkeys(packing.INNER))
    db.expire_all()
    current = await packing.view(session, kit)
    assert current.unit_net_weight is None and has_manual_override(kit, 'unit_net_weight')
    assert current.bulk_length == 720 and current.packing_sources['bulk'] == source.sku_code


async def test_same_style_name_only_colors_can_copy_but_custom_and_frame_cannot(bundles):
    db, session = bundles
    await jst_sync.apply_records(session, [
        record(1, i_id='TEST-OVAL', sku_id='TEST-OVAL-01', name='模拟浴桶【椭圆】黄色巴鲁狮93*54*54'),
        record(2, i_id='TEST-OVAL', sku_id='TEST-OVAL-02', name='模拟浴桶【椭圆】摩羯绿;93*54*54'),
        record(3, i_id='TEST-OVAL', name='【定制】模拟浴桶【椭圆】摩羯绿;93*54*54'),
        record(4, i_id='TEST-OVAL', name='模拟浴桶【圆管T版椭圆】摩羯绿;93*54*54'),
    ])
    source, peer, custom, frame = db.scalars(select(Sku).order_by(Sku.id)).all()
    source.bulk_length, source.bulk_width, source.bulk_height = DIMENSIONS
    db.commit()
    preview = await links(session, source)
    assert [item['id'] for item in preview['items']] == [peer.id]
    await confirm(session, source, preview, peer)
    await edit(session, source, bulk_length=725)
    assert not await packing.dependents(session, source)
    assert (await packing.view(session, peer)).bulk_length == 710
    for item in (custom, frame):
        with pytest.raises(AppError) as error:
            await confirm(session, source, await links(session, source), {'id': item.id, 'version':'0'*64})
        assert error.value.http_status == 409


@pytest.fixture
async def colors(bundles):
    db, session = bundles
    names = ['黑色星空', '嫩嫩粉', '紫星空', '蓝粉渐变']
    await jst_sync.apply_records(session, [
        record(i+1, name='模拟浴桶【圆形方管支架一体T版】73号桶身'+color, sku_id=code)
        for i, (color, code) in enumerate(zip(names,['TEST-BODY-01','TEST-BODY-02','TEST-BODY-03','TEST-BODY-04']))
    ])
    rows = db.scalars(select(Sku).order_by(Sku.id)).all()
    for row, color in zip(rows, names):
        row.color = color
        row.bulk_length, row.bulk_width, row.bulk_height = DIMENSIONS
        row.carton_length, row.carton_width, row.carton_height, row.carton_qty = 800, 500, 810, 4
    for field in packing.FIELDS:
        mark_manual_override(rows[0], field, user_id=2)
    db.commit()
    return db, session, rows


@pytest.mark.parametrize('group,change', [
    ('bulk', {'bulk_length':730}), ('carton', {'carton_width':520}), ('carton_qty', {'carton_qty':3}),
])
async def test_edit_from_any_color_then_clear_only_selected(colors, group, change):
    db, session, rows = colors
    black, pink, purple, blue = rows
    before = packing.values(purple, packing.FIELDS)
    preview = await links(session, pink, change)
    assert {r['id'] for r in preview['items']} == {black.id, purple.id, blue.id}
    assert all(packing.values(r, packing.FIELDS) == before for r in rows)
    assert set(preview['changes']) == set(packing.GROUPS[group])
    assert await confirm(session, pink, preview, black) == 2
    db.expire_all()
    for r in (black, pink):
        assert all(getattr(r,k)==v for k,v in change.items())
        assert not r.manual_fields.get('packing_parent')
    assert all(packing.values(r, packing.FIELDS) == before for r in (purple,blue))

    # 已手工填过的也可逐项选择，未选同款不会因全库匹配而自动变化。
    clear = dict.fromkeys(packing.GROUPS[group])
    previous = packing.values(black, packing.FIELDS)
    preview = await links(session, pink, clear)
    assert not preview['copy_items']
    await confirm(session, pink, preview, purple)
    db.expire_all()
    assert packing.values(await packing.view(session, black), packing.FIELDS) == previous
    assert packing.values(await packing.view(session, blue), packing.FIELDS) == before
    for r in (pink,purple):
        result = await packing.view(session, r)
        assert all(getattr(result,k) == (None if k in clear else v) for k,v in zip(packing.FIELDS,before))
    await edit(session, black, carton_length=830)
    result = await packing.view(session, pink)
    assert all(getattr(result,k) is None for k in clear)


@pytest.mark.parametrize('changes', [
    {'bulk_length': None}, {'carton_length': 0}, {'carton_qty': 0},
])
async def test_partial_clear_or_zero_does_not_write_anything(colors, changes):
    db, session, (black, pink, purple, blue) = colors
    with pytest.raises(AppError) as error:
        await links(session, pink, changes)
    assert error.value.http_status == 422
    assert not db.new and not db.dirty
    assert all(pk == DIMENSIONS + (800, 500, 810, 4) for pk in (
        packing.values(row, packing.FIELDS) for row in (black, pink, purple, blue)))


@pytest.mark.parametrize("field,value", [("status", "disabled"), ("jst_enabled", 0), ("jst_bundle_code", "KIT")])
async def test_peer_leaves_eligible_set_during_review(colors, field, value):
    db, session, (black, pink, purple, blue) = colors
    preview = await links(session, pink, {"carton_qty": 6})
    setattr(black, field, value)
    db.commit()
    with pytest.raises(AppError) as error:
        await confirm(session, pink, preview, purple, black)
    assert error.value.http_status == 409
    assert not db.new and not db.dirty
    assert all(row.carton_qty == 4 for row in (black, pink, purple, blue))


async def test_only_current_and_no_reverse_matching(colors):
    db, session, (black, pink, purple, blue) = colors
    preview = await links(session, pink, dict.fromkeys(packing.INNER))
    assert await confirm(session, pink, preview) == 1
    db.expire_all()
    assert packing.values(await packing.view(session,pink),packing.INNER)==(None,)*3
    assert all(packing.values(r,packing.INNER)==DIMENSIONS for r in [black,purple,blue])
    assert pink.carton_qty == 4 and pink.carton_width == 500
    assert pink.id in [r['id'] for r in (await links(session,black))['items']]


async def test_reject_stale_sibling_or_changed_operation_without_partial_save(colors):
    db, session, (black, pink, purple, blue) = colors
    preview = await links(session, pink, {'carton_qty':2})
    await edit(session, purple, carton_qty=7)
    for targets in [(black, purple), ({"id":pink.id,"version":"0"*64},), (black, black)]:
        with pytest.raises(AppError):
            await confirm(session, pink, preview, *targets)
        db.rollback()
        assert [x.carton_qty for x in (black,pink,purple,blue)] == [4,4,7,4]
    preview['changes']['carton_qty'] = None
    with pytest.raises(AppError) as error:
        await confirm(session, pink, preview, black)
    assert error.value.http_status == 409 and black.carton_qty == 4 and pink.carton_qty == 4


async def test_simultaneous_fill_and_clear_applies_only_declared_groups(colors):
    db,session,(black, pink, purple, blue) = colors
    changes = {'bulk_height':705, **dict.fromkeys(packing.OUTER), 'carton_qty':6}
    preview=await links(session,pink,changes)
    await confirm(session,pink,preview,black)
    db.expire_all()
    for r in (pink, black):
        result=await packing.view(session,r)
        assert packing.values(result,packing.FIELDS)==(710,105,705,None,None,None,6)
    assert purple.bulk_height == 720 and blue.carton_length == 800


async def test_clearing_only_selected_fields_keeps_other_overrides(styles):
    db, session, source, peer, *_ = styles
    mark_manual_override(peer, 'unit_net_weight', user_id=2)
    peer.carton_qty = 2
    db.commit()
    await confirm(session,source,await links(session,source),peer)
    await edit(session, peer, **dict.fromkeys(packing.INNER))
    db.expire_all()
    assert packing.values(await packing.view(session,peer),packing.INNER)==(None,)*3
    assert has_manual_override(peer,'unit_net_weight') and peer.carton_qty==2
