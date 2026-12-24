from decimal import Decimal as D
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from starlette.requests import Request

from app.core.errors import AppError
from app.modules.product import jst_sync, packing_links as p
from app.modules.product.router import packing_links, edit_packaging
from app.modules.product.schema import SkuUpdate
from app.modules.product.model import Sku
from test_jst_product_sync import catalog, record
from test_product_bundles import bundles, bundle

request = Request({'type':'http','headers':[]})
user = SimpleNamespace(id=1, permissions={'product:view'})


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
    preview=await packing_links(a.id,request,None,None,user,session)
    assert [t['id'] for t in preview['data']['items']]==[c.id]
    with pytest.raises(AppError):
        await packing_links(a.id,request,[d.id],preview['data']['baseline'],user,session)
    await packing_links(a.id,request,[c.id],preview['data']['baseline'],user,session)
    assert (await get(c))['bulk_length']==680
    from app.modules.product.router import packing_mode
    assert len(await p.dependents(session,a))==2
    dims=[D(680),D(260),D(100)]
    await packing_mode(kit.id,'bulk',False,dims,request,user,session)
    assert len(await p.dependents(session,a))==1
    assert kit.bulk_length==680 and 'bulk' in (await get(kit))['packing_held']
    a.bulk_length=690
    b.unit_net_weight=D('.1')
    await session.commit()
    assert (await get(c))['bulk_length']==690 and (await get(kit))['unit_net_weight']==D('2.500')
    with pytest.raises(AppError):
        await edit_packaging(c.id,SkuUpdate(bulk_length=660,expected_fields={'bulk_length':'680'}),request,user,session)
    await edit_packaging(c.id,SkuUpdate(bulk_length=660,expected_fields={'bulk_length':'690'}),request,user,session)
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
    assert 'bulk_length' not in await get(kit)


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
    assert result['carton_length']==700 and 'carton_qty' not in result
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
