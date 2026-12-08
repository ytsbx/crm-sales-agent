"""客户模糊搜索接入阿里店铺、旺旺与联系人渠道（2026-12-08）。"""
from datetime import UTC, datetime

from sqlalchemy import select

from app.modules.customer.model import Contact, Customer
from app.modules.customer.service import build_list_stmt


def _names(db_session, keyword: str) -> list[str]:
    rows = db_session.execute(build_list_stmt(keyword=keyword)).scalars().all()
    return [row.name for row in rows]


def test_search_by_alibaba_shop_and_contact_wangwang(db_session):
    db_session.add_all([
        Customer(id=1, name="宁波宏远包装制品有限公司", alibaba_shop="宏远包装旗舰店"),
        Customer(id=2, name="苏州恒达精密机械有限公司", alibaba_shop="恒达精工"),
    ])
    db_session.flush()
    db_session.add(
        Contact(customer_id=1, name="王采购", wangwang="hy_wang", is_primary=True)
    )
    db_session.commit()

    assert _names(db_session, "宏远包装") == ["宁波宏远包装制品有限公司"]
    assert _names(db_session, "hy_wang") == ["宁波宏远包装制品有限公司"]

    # 删除的联系人不参与搜索，避免搜到已经删掉的旧号码。
    contact = db_session.execute(select(Contact).where(Contact.id == 1)).scalar_one()
    contact.deleted_at = datetime.now(UTC)
    db_session.commit()
    assert _names(db_session, "hy_wang") == []
