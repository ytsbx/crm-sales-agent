"""客户 / 联系人可联系渠道校验（2026-12-08）。

口径：手机号、微信号、阿里巴巴、旺旺名称至少填一项；邮箱可填，
但不参与这个口径。座机字段已于 2026-12-08 整体移除，不再算渠道。
企业客户可以先建公司、稍后再补联系人。
"""
import pytest
from pydantic import ValidationError

from app.modules.customer.schema import ContactCreate, CustomerCreate

CHANNEL_ERROR = "手机号、微信号、阿里巴巴、旺旺名称至少填一项"


def test_contact_name_only_is_allowed():
    # 联系人的“阿里巴巴”在客户档案上，单独一条联系人不再强制渠道；
    # 真正建联系人时由接口把客户档案上的阿里巴巴店铺一起算进来。
    contact = ContactCreate(name="王采购")
    assert contact.name == "王采购"


def test_contact_can_use_wangwang_only():
    contact = ContactCreate(name="王采购", wangwang="hy_wang")
    assert contact.wangwang == "hy_wang"


def test_contact_can_use_alibaba_only():
    # 2026-12-08：阿里店铺客户很多只留旺旺/阿里账号，连手机和微信都没有。
    contact = ContactCreate(name="王采购", alibaba="宏远旗舰店:采购01")
    assert contact.alibaba == "宏远旗舰店:采购01"


def test_personal_customer_needs_one_channel():
    with pytest.raises(ValidationError, match=CHANNEL_ERROR):
        CustomerCreate(name="张女士", customer_type="个人")
    for payload in (
        {"phone": "13800000000"},
        {"wechat": "zhang_wechat"},
        {"alibaba_shop": "张女士的店"},
        {"wangwang": "zhang_wang"},
    ):
        customer = CustomerCreate(name="张女士", customer_type="个人", **payload)
        assert customer.name == "张女士"


def test_personal_customer_email_does_not_count():
    with pytest.raises(ValidationError, match=CHANNEL_ERROR):
        CustomerCreate(name="张女士", customer_type="个人", email="zhang@example.com")


def test_enterprise_customer_can_create_without_contact():
    customer = CustomerCreate(name="宁波宏远包装制品有限公司")
    assert customer.contact is None


def test_enterprise_nested_contact_must_have_reachable_channel():
    with pytest.raises(ValidationError, match=CHANNEL_ERROR):
        CustomerCreate(
            name="宁波宏远包装制品有限公司",
            contact={"name": "王采购", "email": "wang@example.com"},
        )
    for payload in (
        {"contact": {"name": "王采购", "wechat": "wang_wechat"}},
        {"contact": {"name": "王采购", "wangwang": "hy_wang"}},
        {"contact": {"name": "王采购", "alibaba": "hongyuan:01"}},
        {"alibaba_shop": "宏远包装旗舰店", "contact": {"name": "王采购"}},
    ):
        customer = CustomerCreate(name="宁波宏远包装制品有限公司", **payload)
        assert customer.contact is not None
