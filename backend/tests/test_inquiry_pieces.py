from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.modules.inquiry.schema import CustomInquiryCreate, CustomInquiryRevise, CustomInquiryUpdate
from app.modules.product_insight.schema import InsightConvert


@pytest.mark.parametrize("schema", [CustomInquiryCreate, CustomInquiryRevise, CustomInquiryUpdate, InsightConvert])
def test_piece_count(schema):
    fields = {"title": "测试"} if schema == CustomInquiryCreate else {}
    for invalid in ("0", "-1", "1.5", "0.0001", "10000000000000", True):
        with pytest.raises(ValidationError):
            schema(quantity=invalid, **fields)
    for valid in ("1.000", "9999999999999", 500):
        assert schema(quantity=valid, **fields).quantity == Decimal(valid)
    assert schema(**fields).quantity is None
