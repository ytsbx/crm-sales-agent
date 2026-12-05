"""客户中心展示名：企微客户优先「我自己的备注名」，没有才用昵称（2026-12-04）。

口径来自主人口述，这里钉死三条：

1. 我在企微填了备注名 → 列表/标题显示备注名，`name` 仍是昵称（编辑、查重用它）；
2. **同事填的备注名一律不采用**，哪怕他勾了「共享」——共享的口径是
   "备注内容可以看"，不是"名字可以替换"；我没有备注就显示昵称；
3. 已经转走/删除的跟进关系（status != active）不算，避免拿到上一任的称呼。
"""

import pytest
from sqlalchemy.orm import Session

from app.modules.customer import service as svc
from app.modules.customer.model import Contact, Customer
from app.modules.user.model import User
from app.modules.wecom.model import WeComExternalContact, WeComFollowRelationship
from conftest import SyncSessionAsAsync, make_engine, make_user

ME = "ME"
OTHER = "OTHER"


@pytest.mark.anyio
async def test_only_my_own_wecom_remark_becomes_display_name():
    engine = make_engine()
    # make_engine 已建好 users/customers/contacts，这里只补企微两张表
    for model in (WeComExternalContact, WeComFollowRelationship):
        model.__table__.create(engine)
    try:
        with Session(engine) as raw:
            raw.add_all([
                Customer(id=1, name="千漪", status="active", pool_status="private"),
                Customer(id=2, name="张三丰", status="active", pool_status="private"),
                Customer(id=3, name="转走的客户", status="active", pool_status="private"),
                User(id=7, name="刘涛", username="liutao", password_hash="fixture", wecom_userid=ME),
                User(id=8, name="同事", username="peer", password_hash="fixture", wecom_userid=OTHER),
                Contact(id=101, customer_id=1, name="千漪"),
                Contact(id=102, customer_id=2, name="张三丰"),
                Contact(id=103, customer_id=3, name="转走的客户"),
                WeComExternalContact(id=201, external_userid="EXT-1", crm_contact_id=101),
                WeComExternalContact(id=202, external_userid="EXT-2", crm_contact_id=102),
                WeComExternalContact(id=203, external_userid="EXT-3", crm_contact_id=103),
                # 1：我自己填的备注名
                WeComFollowRelationship(
                    external_contact_id=201, wecom_userid=ME, remark="王总-宁波麦隆", status="active",
                ),
                # 2：只有同事填的，而且他勾了「共享」——依然不能当我的标题
                WeComFollowRelationship(
                    external_contact_id=202, wecom_userid=OTHER, remark="同事起的名字",
                    remark_shared=True, status="active",
                ),
                # 3：曾经是我的备注，但关系已转交，不该再沿用
                WeComFollowRelationship(
                    external_contact_id=203, wecom_userid=ME, remark="上一任的称呼", status="transferred",
                ),
            ])
            raw.flush()
            session = SyncSessionAsAsync(raw)
            me = make_user(7)
            names = await svc.my_wecom_remark_names(session, me, [1, 2, 3])

            assert names == {1: "王总-宁波麦隆"}

            first = svc.serialize_customer(
                raw.get(Customer, 1), display_name=names.get(1),
            )
            # 展示名换掉，真名不动：编辑框和查重必须还是企微昵称
            assert first["display_name"] == "王总-宁波麦隆"
            assert first["name"] == "千漪"

            second = svc.serialize_customer(
                raw.get(Customer, 2), display_name=names.get(2),
            )
            assert second["display_name"] == "张三丰"

            third = svc.serialize_customer(
                raw.get(Customer, 3), display_name=names.get(3),
            )
            assert third["display_name"] == "转走的客户"
    finally:
        engine.dispose()


@pytest.mark.anyio
async def test_blank_remark_falls_back_to_nickname():
    """备注名只有空格也算没填，不能显示成一片空白。"""
    engine = make_engine()
    # make_engine 已建好 users/customers/contacts，这里只补企微两张表
    for model in (WeComExternalContact, WeComFollowRelationship):
        model.__table__.create(engine)
    try:
        with Session(engine) as raw:
            raw.add_all([
                Customer(id=1, name="飞哥", status="active", pool_status="private"),
                User(id=7, name="刘涛", username="liutao", password_hash="fixture", wecom_userid=ME),
                Contact(id=101, customer_id=1, name="飞哥"),
                WeComExternalContact(id=201, external_userid="EXT-1", crm_contact_id=101),
                WeComFollowRelationship(
                    external_contact_id=201, wecom_userid=ME, remark="   ", status="active",
                ),
            ])
            raw.flush()
            session = SyncSessionAsAsync(raw)
            names = await svc.my_wecom_remark_names(session, make_user(7), [1])
            assert names == {}
            assert svc.serialize_customer(raw.get(Customer, 1))["display_name"] == "飞哥"
    finally:
        engine.dispose()


@pytest.mark.anyio
async def test_search_matches_my_remark_name():
    """标题换成备注名后，搜索框也要能按备注名找到客户（2026-12-04）。"""
    engine = make_engine()
    for model in (WeComExternalContact, WeComFollowRelationship):
        model.__table__.create(engine)
    try:
        with Session(engine) as raw:
            raw.add_all([
                Customer(id=1, name="千漪", status="active", pool_status="private"),
                Customer(id=2, name="张三丰", status="active", pool_status="private"),
                User(id=7, name="刘涛", username="liutao", password_hash="fixture", wecom_userid=ME),
                User(id=8, name="同事", username="peer", password_hash="fixture", wecom_userid=OTHER),
                Contact(id=101, customer_id=1, name="千漪"),
                Contact(id=102, customer_id=2, name="张三丰"),
                WeComExternalContact(id=201, external_userid="EXT-1", crm_contact_id=101),
                WeComExternalContact(id=202, external_userid="EXT-2", crm_contact_id=102),
                WeComFollowRelationship(
                    external_contact_id=201, wecom_userid=ME, remark="王总-宁波麦隆", status="active",
                ),
                WeComFollowRelationship(
                    external_contact_id=202, wecom_userid=OTHER, remark="张总-义乌", status="active",
                ),
            ])
            raw.flush()
            session = SyncSessionAsAsync(raw)

            def ids(keyword, owner):
                stmt = svc.build_list_stmt(keyword=keyword, remark_owner_userid=owner)
                return sorted(row.id for row in raw.execute(stmt).scalars())

            # 备注名命中
            assert ids("王总", ME) == [1]
            # 同事的备注名：我搜不到（口径同展示）
            assert ids("张总", ME) == []
            assert ids("张总", OTHER) == [2]
            # 没有企微绑定就只按原字段搜
            assert ids("王总", None) == []
            # 昵称照常能搜
            assert ids("千漪", ME) == [1]
    finally:
        engine.dispose()


@pytest.mark.anyio
async def test_duplicate_remark_names_tell_the_owner_to_fix_it():
    """我名下两个客户都叫「张总」→ 两边都带同名个数 2；同事的同名不算。

    口径（2026-12-04 主人）：区分不了不用软件猜，把「重名」摆给加人的业务员，
    让他自己回企微改备注。
    """
    engine = make_engine()
    for model in (WeComExternalContact, WeComFollowRelationship):
        model.__table__.create(engine)
    try:
        with Session(engine) as raw:
            raw.add_all([
                Customer(id=1, name="久而久之", status="active", pool_status="private"),
                Customer(id=2, name="圆啊圆", status="active", pool_status="private"),
                Customer(id=3, name="腮蛋儿日记", status="active", pool_status="private"),
                Customer(id=4, name="雪舞玲动", status="active", pool_status="private"),
                User(id=7, name="刘涛", username="liutao", password_hash="fixture", wecom_userid=ME),
                User(id=8, name="同事", username="peer", password_hash="fixture", wecom_userid=OTHER),
                Contact(id=101, customer_id=1, name="久之"),
                Contact(id=102, customer_id=2, name="圆"),
                Contact(id=103, customer_id=3, name="腮"),
                Contact(id=104, customer_id=4, name="雪"),
                WeComExternalContact(id=201, external_userid="EXT-1", crm_contact_id=101),
                WeComExternalContact(id=202, external_userid="EXT-2", crm_contact_id=102),
                WeComExternalContact(id=203, external_userid="EXT-3", crm_contact_id=103),
                WeComExternalContact(id=204, external_userid="EXT-4", crm_contact_id=104),
                WeComFollowRelationship(external_contact_id=201, wecom_userid=ME, remark="张总", status="active"),
                WeComFollowRelationship(external_contact_id=202, wecom_userid=ME, remark="张总", status="active"),
                WeComFollowRelationship(external_contact_id=203, wecom_userid=ME, remark="李工", status="active"),
                # 同事也有一个「张总」，不能算进我的重名
                WeComFollowRelationship(external_contact_id=204, wecom_userid=OTHER, remark="张总", status="active"),
            ])
            raw.flush()
            session = SyncSessionAsAsync(raw)
            counts = await svc.my_duplicate_remark_names(session, make_user(7))
            assert counts == {1: 2, 2: 2}
            # 接口序列化把个数带出去，前端 >1 才显示「重名」
            assert svc.serialize_customer(
                raw.get(Customer, 1), display_name="张总", display_name_duplicate_count=2,
            )["display_name_duplicate_count"] == 2
            assert svc.serialize_customer(
                raw.get(Customer, 3), display_name="李工",
            )["display_name_duplicate_count"] == 0
    finally:
        engine.dispose()
