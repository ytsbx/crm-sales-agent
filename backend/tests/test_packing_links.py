from decimal import Decimal as D
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select
from starlette.requests import Request

from app.core.errors import AppError
from app.modules.file.model import BusinessFile, FileRecord
from app.modules.product import jst_sync, packing_links as p
from app.modules.product.model import Product, Sku
from app.modules.product.router import edit_packaging, packing_impact
from test_packing_copy import links, confirm
from app.modules.product.schema import SkuUpdate
from test_jst_product_sync import catalog, record
from test_product_bundles import bundles, bundle

request = Request({'type':'http','headers':[]})
user = SimpleNamespace(id=1, permissions={'product:view'})


@pytest.mark.anyio
async def test_packing_preview_photos_and_file_permissions(bundles):
    db, session = bundles
    for model in (BusinessFile, FileRecord):
        model.__table__.create(db.get_bind(), checkfirst=True)
    await jst_sync.apply_records(session, [
        record(n, name='圆形浴桶', pic=f'https://example.org/{n}.jpg' if n <= 2 else '')
        for n in range(1, 7)
    ])
    source, own, display, cover, blank, real = db.scalars(select(Sku).order_by(Sku.id)).all()
    source.bulk_length, source.bulk_width, source.bulk_height = 70, 20, 65
    own.color = '蓝色'
    cover.manual_fields = {'crm_cover_key': 'private-cover.jpg'}
    product = db.get(Product, source.product_id)
    product.source_image_url = 'https://example.org/another-sku.jpg'
    photo = FileRecord(object_key='display', file_name='photo.jpg', mime_type='image/jpeg')
    snapshot = FileRecord(object_key='real', file_name='real.png', mime_type='image/png')
    db.add_all([photo, snapshot])
    db.flush()
    db.add(BusinessFile(business_type='sku', business_id=display.id, file_id=photo.id, category='sku_display'))
    for row in (display, cover, real):
        db.add(BusinessFile(business_type='sku', business_id=row.id, file_id=snapshot.id, category='real_photo'))
    db.commit()

    async def preview(viewer):
        return await links(session, source, viewer=viewer)

    restricted = await preview(user)
    assert {k: v for k, v in restricted['source'].items() if k not in ('current', 'version')} == {
        'id': source.id, 'product_id': product.id, 'code': source.sku_code,
        'name': source.name, 'color': source.color, 'source_image_url': 'https://example.org/1.jpg',
        'display_photo_id': None, 'real_photo_id': None, 'has_crm_cover': False, 'main_image_url': None,
        'main_image_code': None, 'product_image_url': None,
    }
    assert [row['id'] for row in restricted['items']] == [own.id, display.id, cover.id, blank.id, real.id]
    assert all(not row['display_photo_id'] and not row['real_photo_id'] and not row['has_crm_cover']
               for row in restricted['items'])
    assert all(row['product_image_url'] is None for row in restricted['items'])
    assert restricted['items'][0]['source_image_url'] == 'https://example.org/2.jpg'
    assert restricted['items'][0]['color'] == '蓝色'

    product.jst_style_image_url = 'https://example.org/style.jpg'
    db.commit()
    statements = []
    event.listen(db.get_bind(), 'before_cursor_execute', lambda conn, cursor, sql, *args: statements.append(sql))
    viewer = SimpleNamespace(id=1, permissions={'product:view', 'file:view'})
    visible = await preview(viewer)
    assert sum('business_files' in sql for sql in statements) == 1
    assert visible['items'][1]['display_photo_id'] == photo.id
    assert visible['items'][2]['has_crm_cover'] and 'manual_fields' not in visible['items'][2]
    assert visible['items'][2]['display_photo_id'] is None
    assert visible['items'][3]['product_image_url'] == product.jst_style_image_url
    assert visible['items'][4]['real_photo_id'] == snapshot.id
    assert visible['source']['version'] == restricted['source']['version']


@pytest.mark.anyio
async def test_impact_includes_bundle_photos_and_save_stays_lightweight(bundles):
    db, session = bundles
    await jst_sync.apply_records(session, [
        record(name='蓝鲸浴桶'), record(2, name='普通浴袋'),
        record(3, name='蓝鲸浴桶', pic='https://example.org/other.jpg'),
    ])
    components = [{'src_sku_id': 'SKU-1', 'qty': 1}, {'src_sku_id': 'SKU-2', 'qty': 1}]
    await jst_sync.apply_records(session, [
        bundle(items=components, pic=''), bundle('PACK-2', items=components),
    ], kind='bundle')
    source, _, linked, inherited, own = db.scalars(select(Sku).order_by(Sku.id)).all()
    source.bulk_length, source.bulk_width, source.bulk_height = 70, 20, 65
    linked.manual_fields = {'packing_parent': source.id}
    db.commit()

    impact = (await packing_impact(source.id, user, session))['data']
    by_id = {row['id']: row for row in impact}
    assert set(by_id) == {inherited.id, own.id}
    assert by_id[inherited.id]['bundle'] and by_id[inherited.id]['main_image_url'] == source.source_image_url
    assert by_id[inherited.id]['main_image_code'] == source.sku_code
    assert by_id[own.id]['source_image_url'] == own.source_image_url and not by_id[own.id]['main_image_url']
    with pytest.raises(AppError):
        await links(session, inherited)
    payload = SkuUpdate(bulk_length=71, expected_fields={'bulk_length': '70'})
    saved = await edit_packaging(source.id, payload, request, user, session)
    assert saved['data']['packing_impact'] == [
        {key: row[key] for key in ('code', 'name', 'bundle')} for row in impact
    ]


@pytest.mark.anyio
async def test_live_links(bundles):
    db, session = bundles
    await jst_sync.apply_records(session, [record(name='蓝鲸浴桶',weight='2.300'),
        record(2,name='普通浴袋',weight='0.055'),record(3,name='蓝鲸浴桶'),record(4,name='另一款')])
    await jst_sync.apply_records(session,[bundle(items=[{'src_sku_id':'SKU-1','qty':1},
        {'src_sku_id':'SKU-2','qty':2}])],kind='bundle')
    a,b,c,d,kit=db.scalars(select(Sku).order_by(Sku.id)).all()
    a.bulk_length,a.bulk_width,a.bulk_height=680,260,100
    a.carton_length,a.carton_width,a.carton_height,a.carton_qty=700,550,560,10
    await session.commit()
    async def get(sku):
        return (await p.overlays(session,[sku]))[sku.id]
    data=await get(kit)
    assert data['unit_net_weight']==D('2.410') and data['bulk_length']==680 and data['carton_qty']==10
    preview=await links(session,a)
    assert [t['id'] for t in preview['items']]==[c.id]
    with pytest.raises(AppError):
        await confirm(session,a,preview,{'id':d.id, 'version':preview['items'][0]['version']})
    await confirm(session,a,preview,c)
    assert c.bulk_length==680 and not c.manual_fields.get('packing_parent')
    from app.modules.product.router import packing_mode
    assert len(await p.dependents(session,a))==1
    dims=[D(680),D(260),D(100)]
    await packing_mode(kit.id,'bulk',False,dims,request,user,session)
    assert not await p.dependents(session,a)
    assert kit.bulk_length==680 and 'bulk' in (await get(kit))['packing_held']
    a.bulk_length=690
    b.unit_net_weight=D('.1')
    await session.commit()
    assert c.bulk_length==680 and (await get(kit))['unit_net_weight']==D('2.500')
    with pytest.raises(AppError):
        await edit_packaging(c.id,SkuUpdate(bulk_length=660,expected_fields={'bulk_length':'690'}),request,user,session)
    await edit_packaging(c.id,SkuUpdate(bulk_length=660,expected_fields={'bulk_length':'680'}),request,user,session)
    assert c.bulk_length==660 and c.bulk_width==260 and c.bulk_height==100
    assert kit.bulk_length==680
    await packing_mode(kit.id,'bulk',True,dims,request,user,session)
    assert (await get(kit))['bulk_length']==690
    assert len(await p.dependents(session,a))==1
    b.unit_net_weight=None
    kit.bulk_length=555
    await session.commit()
    data=await get(kit)
    assert 'unit_net_weight' not in data and 'bulk_width' not in data
    kit.bulk_length=None
    kit.manual_fields={'fields':{'bulk_length':{}}}
    await session.commit()
    # 旧版清空标记不能阻断整组空白的内箱，读取不改原始数据。
    assert (await get(kit))['bulk_length'] == 690
    assert kit.bulk_length is None and 'bulk_length' in kit.manual_fields['fields']


def test_ambiguous_outer_and_protected_qty():
    sku=Sku(sku_code='a',bulk_length=680,bulk_width=260,bulk_height=100)
    inner=p.values(sku,p.INNER)
    plans={inner:{(700,550,560,10),(710,610,700,12)}}
    result={}
    p.resolve(sku,None,inner,plans,result)
    assert len(result['packing_choices'])==2 and 'carton_qty' not in result
    sku.carton_qty=10
    result={}
    p.resolve(sku,None,inner,plans,result)
    assert result == {'packing_choices': [(700,550,560,10)]}
    sku.carton_qty=11
    result={}
    p.resolve(sku,None,inner,plans,result)
    assert not result


def test_only_tub_and_small_accessories():
    tub=Sku(name='七巧浴桶')
    for name in ('浴袋','浴桶收纳袋','保温盖（浴桶用）'):
        assert p.main_tub([(tub,1),(Sku(name=name),1)]) is tub
    for name in ('浴桶','座椅','羽绒服收纳袋','浴桶【收纳袋】'):
        assert not p.main_tub([(tub,1),(Sku(name=name),1)])
    assert not p.main_tub([(tub,2),(Sku(name='浴袋'),1)])


def test_named_colors_with_no_color_field_keep_frame_and_size():
    a=Sku(name='圆形布艺浴桶塑料支架牛津布蓝鲸鱼;70*65')
    assert p.family(a)==p.family(Sku(name='圆形布艺浴桶塑料支架牛津布暗夜绿  70*65'))
    assert p.family(a)!=p.family(Sku(name='圆形布艺浴桶不锈钢支架牛津布星空蓝;70*65'))
    assert p.family(a)!=p.family(Sku(name='圆形布艺浴桶塑料支架牛津布星空蓝;80*65'))


def test_lid_is_accessory_and_air_tub_includes_packaging():
    tub=Sku(name='空气浴桶渐变绿 90*70（含收纳袋+常规包装）')
    lid=Sku(name='70#浴桶【立体保温盖】紫星空72CM')
    assert p.main_tub([(tub,1),(lid,1)]) is tub
    assert p.main_tub([(lid,1),(Sku(name='浴袋'),1)]) is None
    assert p.main_tub([(tub,1),(Sku(name='折叠浴桶'),1)]) is None


@pytest.mark.parametrize('name', ['泡澡桶','充气浴缸草莓红','木板泡脚桶【方扣带盖款】','洗澡桶','泡浴桶'])
def test_tub_family_with_accessories(name):
    tub=Sku(name=name)
    bag=Sku(name='泡脚桶无纺布收纳袋')
    assert p.main_tub([(tub,1),(bag,2)]) is tub
    assert p.main_tub([(tub,1),(Sku(name='电泵'),1)]) is None
    assert p.main_tub([(tub,2),(bag,1)]) is None


def test_confirmed_frame_code_only():
    tub=Sku(name='【三角支架】方形高低-常规款100#植愈时光1',sku_code='3203FZYSG')
    parts=[(tub,1),(Sku(name='普通浴袋'),2)]
    assert p.main_tub(parts) is tub
    tub.sku_code='OTHER'
    assert p.main_tub(parts) is None


def test_detailed_filters_and_rotated_box():
    from app.modules.product.sku_sheet import issues
    data=dict(zip(p.FIELDS,[30,20,10,10,30,20,1]),warehouses={})
    assert not p.warnings(data)
    assert {'gross','net'} <= set(issues(data))
    data.update(carton_qty=2,unit_net_weight='2',unit_gross_weight='1.9')
    data['packing_warnings']=p.warnings(data)
    assert len(data['packing_warnings'])==2 and 'abnormal' in issues(data)
    data.update(carton_width=29)
    assert '内箱尺寸超过外箱' in p.warnings(data)
    data.update(carton_width=None,bulk_length=None,carton_qty=None)
    assert {'inner','outer','qty'} <= set(issues(data))
