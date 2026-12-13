import pytest
from pydantic import ValidationError
from app.modules.product.schema import SkuUpdate


def test_material_attributes_allow_selected_values_and_clear():
    data = SkuUpdate(material_attributes={'pvc_thickness': 0.3, 'fabric_gsm': 200}, unit_gross_weight='1.250', unit_net_weight='1.100')
    assert data.material_attributes == {'pvc_thickness': 0.3, 'fabric_gsm': 200}
    assert SkuUpdate(material_attributes=None).material_attributes is None


@pytest.mark.parametrize('attributes', [{'unknown': 1}, {'pvc_thickness': -1}, {'fabric_gsm': float('inf')}, {'fabric_gsm': 0}])
def test_invalid_material_attributes_rejected(attributes):
    with pytest.raises(ValidationError):
        SkuUpdate(material_attributes=attributes)


@pytest.mark.parametrize('value', ['-1', '0', '0.0001'])
def test_unit_weights_require_positive_grams(value):
    with pytest.raises(ValidationError):
        SkuUpdate(unit_net_weight=value)
