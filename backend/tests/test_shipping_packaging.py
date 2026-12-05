from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from app.core.errors import AppError
from app.modules.pricing.packaging import package_measures,channel_measures
from app.modules.pricing import logistics
from app.modules.pricing.model import LogisticsRate
from app.modules.product.model import Sku
from app.modules.product.schema import SkuUpdate
from app.modules.product.io import sku_fields_from_row,sku_export_row,SKU_EXPORT_HEADERS
from app.modules.product import jst_sync
from test_jst_product_sync import catalog,record


def sku():return Sku(id=1,sku_code='PACK',unit='件',weight=D('0.01'),length=D(999),width=D(999),height=D(999),
 bulk_length=D(500),bulk_width=D(400),bulk_height=D(300),bulk_gross_weight=D('2.5'),
 express_length=D(600),express_width=D(500),express_height=D(400),express_gross_weight=D('3.0'))


def test_different_packaging_has_independent_dimensions_and_gross_weight():
 a=package_measures(sku(),D(10),'bulk');b=package_measures(sku(),D(10),'express')
 assert a['actual_weight']==D(25) and a['volume']==D('0.6')
 assert b['actual_weight']==D(30) and b['volume']==D('1.2')
 assert channel_measures(a,LogisticsRate(weight_rule='actual'))['chargeable_weight']==D(25)
 assert channel_measures(a,LogisticsRate(weight_rule='max_actual_volume',volumetric_divisor=D(8000)))['chargeable_weight']==D(75)
 assert channel_measures(b,LogisticsRate(weight_rule='max_actual_volume',volumetric_divisor=D(6000)))['chargeable_weight']==D(200)


@pytest.mark.parametrize('field',['express_length','express_width','express_height','express_gross_weight'])
def test_missing_packaging_never_uses_net_weight_or_other_package(field):
 s=sku();setattr(s,field,None)
 with pytest.raises(AppError):package_measures(s,D(1),'express')


@pytest.mark.parametrize('rule,divisor',[(None,None),('max_actual_volume',None),('max_actual_volume',D(0))])
def test_channel_configuration_must_be_confirmed(rule,divisor):
 with pytest.raises(ValueError):channel_measures(package_measures(sku(),D(1),'bulk'),LogisticsRate(weight_rule=rule,volumetric_divisor=divisor))


@pytest.mark.anyio
async def test_full_prepare_quotes_per_channel_without_global_ratio(monkeypatch):
 s=sku();session=SimpleNamespace(get=AsyncMock(return_value=s))
 rates=[LogisticsRate(id=1,provider='实重',shipping_method='快递',weight_rule='actual',unit_price_per_kg=D(2),min_charge=D(0)),
        LogisticsRate(id=2,provider='计泡',shipping_method='快递',weight_rule='max_actual_volume',volumetric_divisor=D(8000),unit_price_per_kg=D(2),min_charge=D(0))]
 monkeypatch.setattr(logistics,'match_rates',AsyncMock(return_value=(rates,[],1)))
 monkeypatch.setattr(logistics,'volumetric_ratio',AsyncMock(side_effect=AssertionError('must not use global setting')))
 result=await logistics.prepare(session,sku_id=1,quantity=D(1),packaging_mode='express')
 assert [D(x['amount_exact']) for x in result['options']]==[D('6.00'),D('30.00')]
 assert result['options'][0]['measures']['chargeable_weight']==D(3)
 assert result['options'][1]['measures']['chargeable_weight']==D(15)


def test_csv_units_and_packaging_validation():
 values=sku_fields_from_row({'大货包装长(mm)':'500','大货包装宽(mm)':'400','大货包装高(mm)':'300','大货包装含包装重量(kg)':'2.5','外箱长(mm)':'1000'})
 assert values['bulk_length']==D(500) and values['bulk_gross_weight']==D('2.5')
 assert SkuUpdate.model_validate({'bulk_length':'0.001'}).bulk_length==D('0.001')
 with pytest.raises(ValueError):SkuUpdate.model_validate({'bulk_length':0})
 with pytest.raises(ValueError):sku_fields_from_row({'大货包装长(mm)':'1cm'})
 row=sku_export_row(sku(),'商品');assert len(row)==len(SKU_EXPORT_HEADERS)
 assert row[SKU_EXPORT_HEADERS.index('大货包装含包装重量(kg)')]==D('2.5')


@pytest.mark.anyio
async def test_invalid_image_keeps_old_photo_and_does_not_block_catalog(catalog):
 db,s=catalog
 await jst_sync.apply_records(s,[record()]);await s.commit()
 old=db.query(Sku).one().source_image_url
 result=await jst_sync.apply_records(s,[record(name='更新',pic='http://example.org/photo'),record(2,pic='javascript:bad')]);await s.commit()
 assert result['created']==1
 assert db.query(Sku).filter(Sku.jst_id=='1').one().source_image_url==old
 assert db.query(Sku).filter(Sku.jst_id=='2').one().source_image_url is None


def test_carton_uses_whole_package_weight_and_rejects_partial_box():
 s=sku();s.carton_qty=10;s.carton_weight=D(28);s.carton_length=D(1000);s.carton_width=D(600);s.carton_height=D(500)
 m=package_measures(s,D(20),'carton')
 assert m['actual_weight']==D(56) and m['volume']==D('0.6') and m['package_count']==2
 with pytest.raises(AppError):package_measures(s,D(21),'carton')
