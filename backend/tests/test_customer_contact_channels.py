"""客户 / 联系人“三选一”渠道校验（2026-12-08）。

口径：联系方式、微信号、阿里旺旺名称至少填一项；个人客户本人就是联系人，
企业客户可以先建公司、稍后补联系人。
"""
import pytest
from pydantic import ValidationError

from app.modules.customer.schema import ContactCreate, CustomerCreate


def test_contact_can_use_wangwang_only():
    contact = ContactCreate(name="王采购", wangwang="hy_wang")
    assert contact.wangwang == "hy_wang"


def test_contact_rejects_name_only():
    with pytest.raises(ValidationError, match="联系方式、微信号、阿里旺旺名称至少填一项"):
        ContactCreate(name="王采购")


def test_personal_customer_needs_one_channel():
    with pytest.raises(ValidationError, match="联系方式、微信号、阿里旺旺名称至少填一项"):
        CustomerCreate(name="张女士", customer_type="个人")
    customer = CustomerCreate(name="张女士", customer_type="个人", wangwang="zhang_wang")
    assert customer.wangwang == "zhang_wang"


def test_enterprise_customer_can_create_without_contact():
    customer = CustomerCreate(name="宁波宏远包装制品有限公司")
    assert customer.contact is None


def test_enterprise_nested_contact_must_have_channel():
    with pytest.raises(ValidationError, match="联系方式、微信号、阿里旺旺名称至少填一项"):
        CustomerCreate(name="宁波宏远包装制品有限公司", contact={"name": "王采购"})
    customer = CustomerCreate(
        name="宁波宏远包装制品有限公司",
        contact={"name": "王采购", "wangwang": "hy_wang"},
    )
    assert customer.contact is not None
    assert customer.contact.wangwang == "hy_wang"
