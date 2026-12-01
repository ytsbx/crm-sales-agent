"""客户导入适配契约：HTTP 替身及隔离内存库，不读取真实企微客户。"""
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy.orm import Session

from app.core.config import settings
from app.modules.customer.model import Contact, Customer, CustomerFollower
from app.modules.settings.model import SystemSetting
from app.modules.user.model import User
from app.modules.wecom.client import ExternalContactBatch, WeComClient, WeComError
from app.modules.wecom import service
from app.modules.wecom.model import WeComExternalContact, WeComFollowRelationship, WeComSyncJob, WeComUser
from conftest import SyncSessionAsAsync, make_engine, make_user


@pytest.mark.anyio
async def test_customer_candidates_do_not_use_the_following_employees_mobile():
    engine = make_engine()
    for model in (WeComExternalContact, WeComFollowRelationship, WeComUser, SystemSetting):
        model.__table__.create(engine)
    mobile = "18800001111"
    with Session(engine) as raw:
        raw.add_all([
            Customer(id=1, name="甲方零件公司"),
            Contact(customer_id=1, name="甲联系人", mobile=mobile),
            User(id=7, name="员工", username="staff", password_hash="fixture", mobile=mobile),
            WeComUser(wecom_userid="STAFF", user_id=7),
            WeComExternalContact(id=8, external_userid="CONTACT", corp_name="乙方包装公司"),
            WeComFollowRelationship(external_contact_id=8, wecom_userid="STAFF", status="active"),
            SystemSetting(key="dedup_scoring", value={"threshold": 50, "weight_mobile": 60}),
        ])
        raw.flush()
        session = SyncSessionAsAsync(raw)
        viewer = make_user(7, permissions=("customer:view",))
        assert (await service.unbound_candidates(session, 8, user=viewer))["candidates"] == []
        raw.add(Customer(id=2, name="乙方包装公司"))
        raw.add(Customer(id=3, name="乙方包装公司", owner_id=99))
        raw.flush()
        from tests.conftest import follow_customer

        follow_customer(raw, 2, 7)
        matches = (await service.unbound_candidates(session, 8, user=viewer))["candidates"]
        assert [match["id"] for match in matches] == [2]
        assert all("手机号一致" not in str(reason) for reason in matches[0]["reasons"])
        viewer.data_scope = "all"
        matches = (await service.unbound_candidates(session, 8, user=viewer))["candidates"]
        assert {match["id"] for match in matches} == {2, 3}
    engine.dispose()


@pytest.mark.anyio
async def test_member_sync_only_auto_binds_an_unambiguous_unbound_account(monkeypatch):
    engine = make_engine()
    for model in (WeComUser, WeComSyncJob):
        model.__table__.create(engine)

    class API:
        async def list_departments(self):
            return [{"id": 1, "parentid": 0}]

        async def list_department_users(self, *_args, **_kwargs):
            return [
                {"userid": "ambiguous", "mobile": "18800001111"},
                {"userid": "known", "mobile": "18800001111"},
                {"userid": "new", "mobile": "18800002222"},
                {"userid": "other", "mobile": "18800003333"},
            ]

    monkeypatch.setattr(service.wecom_client, "get_client", API)
    with Session(engine) as raw:
        for uid, mobile, binding in (
            (21, "18800001111", None), (22, "18800001111", "known"),
            (23, "18800002222", None), (24, "18800003333", "other-existing"),
        ):
            raw.add(User(id=uid, username=f"staff{uid}", name=f"员工{uid}",
                         password_hash="fixture", mobile=mobile, wecom_userid=binding))
        raw.flush()
        job = await service.sync_users(SyncSessionAsAsync(raw), user=SimpleNamespace(id=1))
        rows = {row.wecom_userid: (row.user_id, row.sync_status) for row in raw.query(WeComUser)}
        assert rows == {"ambiguous": (None, "conflict"), "known": (22, "synced"),
                        "new": (23, "synced"), "other": (None, "conflict")}
        assert raw.get(User, 21).wecom_userid is None
        assert raw.get(User, 24).wecom_userid == "other-existing"
        assert len(job.detail["conflicts"]) == 2
    engine.dispose()


@pytest.mark.anyio
async def test_member_sync_marks_absence_only_after_success_and_keeps_binding(monkeypatch):
    engine = make_engine()
    for model in (WeComUser, WeComSyncJob):
        model.__table__.create(engine)
    members = []
    departments = [{"id": 2, "parentid": 1}, {"id": 1, "parentid": 0}]

    class API:
        async def list_departments(self):
            return departments

        async def list_department_users(self, department_id, **_kwargs):
            assert department_id == (1 if len(departments) == 2 else 2)
            if members is None:
                raise WeComError(-1, "timeout", "user/list")
            return members

    monkeypatch.setattr(service.wecom_client, "get_client", API)
    with Session(engine) as raw:
        user = User(id=21, username="staff", name="员工", password_hash="fixture", wecom_userid="staff")
        mapping = WeComUser(wecom_userid="staff", user_id=21, name="员工", sync_status="synced")
        raw.add_all([user, mapping])
        raw.flush()
        session = SyncSessionAsAsync(raw)
        members = None
        with pytest.raises(WeComError):
            await service.sync_users(session, user=SimpleNamespace(id=1))
        assert mapping.sync_status == "synced"
        members = []
        root = departments.pop()
        await service.sync_users(session, user=SimpleNamespace(id=1))
        assert mapping.sync_status == "synced"
        departments.append(root)
        job = await service.sync_users(session, user=SimpleNamespace(id=1))
        assert mapping.sync_status == "not_returned"
        assert job.detail["not_returned"] == ["员工"]
        assert mapping.user_id == 21 and user.wecom_userid == "staff"
        members = [{"userid": "staff", "name": "员工"}]
        await service.sync_users(session, user=SimpleNamespace(id=1))
        assert mapping.sync_status == "synced"
    engine.dispose()


@pytest.mark.anyio
async def test_successful_empty_followers_expire_only_that_contacts_old_relationships(monkeypatch):
    engine = make_engine()
    for model in (WeComSyncJob, WeComExternalContact, WeComFollowRelationship):
        model.__table__.create(engine)

    class API:
        async def get_follow_users(self, external_userid):
            if external_userid == "empty":
                return []
            raise WeComError(-1, "timeout", "externalcontact/get")

    monkeypatch.setattr(service.wecom_client, "get_client", API)
    with Session(engine) as raw:
        raw.add_all([
            WeComExternalContact(id=1, external_userid="empty"),
            WeComExternalContact(id=2, external_userid="failure"),
            WeComFollowRelationship(external_contact_id=1, wecom_userid="staff", status="active"),
            WeComFollowRelationship(external_contact_id=2, wecom_userid="staff", status="active"),
        ])
        raw.flush()
        job = await service.sync_follow_relations(SyncSessionAsAsync(raw), user=SimpleNamespace(id=1))
        assert {row.external_contact_id: row.status for row in raw.query(WeComFollowRelationship)} == {
            1: "deleted", 2: "active",
        }
        assert (job.status, job.success_count, job.fail_count) == ("partial", 0, 1)
        assert job.detail["marked_deleted"] == 1
    engine.dispose()


@pytest.mark.anyio
async def test_follow_sync_adds_new_colleague_to_linked_customer(monkeypatch):
    """已归一客户后来有同事加了同一个企微联系人 → 自动补成跟进人，只补一次。"""
    engine = make_engine()
    for model in (WeComSyncJob, WeComExternalContact, WeComFollowRelationship):
        model.__table__.create(engine)

    class API:
        async def get_follow_users(self, external_userid):
            return [
                {"userid": "first"}, {"userid": "second"}, {"userid": "removed"},
                {"userid": "disabled"}, {"userid": "ghost"},
            ]

    monkeypatch.setattr(service.wecom_client, "get_client", API)
    with Session(engine) as raw:
        raw.add_all([
            User(id=1, username="first", name="首位", password_hash="!", wecom_userid="first"),
            User(id=2, username="second", name="同事", password_hash="!", wecom_userid="second"),
            User(id=3, username="removed", name="已移除", password_hash="!", wecom_userid="removed"),
            User(id=4, username="disabled", name="停用", password_hash="!",
                 status="disabled", wecom_userid="disabled"),
            Customer(id=1, name="客户A"),
            Customer(id=2, name="公海客户", pool_status="public"),
            WeComExternalContact(id=1, external_userid="ext", crm_customer_id=1,
                                 normalize_status="bound"),
            WeComExternalContact(id=2, external_userid="pool", crm_customer_id=2,
                                 normalize_status="bound"),
            CustomerFollower(customer_id=1, user_id=1, source="wecom_import"),
            CustomerFollower(customer_id=1, user_id=3, source="manual",
                             deleted_at=datetime.now(UTC)),
        ])
        raw.flush()
        session = SyncSessionAsAsync(raw)
        job = await service.sync_follow_relations(session, user=SimpleNamespace(id=1))
        active = {(row.customer_id, row.user_id) for row in raw.query(CustomerFollower)
                  if row.deleted_at is None}
        assert active == {(1, 1), (1, 2)}
        assert job.detail["auto_followers"] == 1
        # 被主管手工移除过的人、停用账号、没有 CRM 账号的成员都不补
        assert (1, 3) not in active and (1, 4) not in active
        # 公海客户按定义没有跟进人，不补
        assert raw.query(CustomerFollower).filter_by(customer_id=2).count() == 0
        assert raw.query(CustomerFollower).filter_by(source="wecom_follow").count() == 1

        # 再同步一次：不重复补，也不会把软删过的人加回来
        second = await service.sync_follow_relations(session, user=SimpleNamespace(id=1))
        assert second.detail["auto_followers"] == 0
        assert raw.query(CustomerFollower).filter_by(customer_id=1).count() == 3
    engine.dispose()


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(settings, 'wecom_corp_id', 'test-corp')
    monkeypatch.setattr(settings, 'wecom_external_contact_secret', 'test-secret')
    monkeypatch.setattr(settings, 'wecom_sync_max_pages', 3)


@pytest.mark.anyio
async def test_customer_followers_use_detail_and_collect_pages(configured):
    requests = []

    def handle(request):
        requests.append(request)
        if request.url.path.endswith('/gettoken'):
            return httpx.Response(200, json={'access_token': 'test-token', 'expires_in': 7200})
        assert request.url.path == '/cgi-bin/externalcontact/get'
        assert request.url.params['external_userid'] == 'customer-1'
        if request.url.params.get('cursor'):
            assert request.url.params['cursor'] == 'second'
            return httpx.Response(200, json={'follow_user': [{'userid': 'b'}, {'userid': 'a'}]})
        return httpx.Response(200, json={'follow_user': [{'userid': 'a'}], 'next_cursor': 'second'})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url='https://mock.invalid') as http:
        rows = await WeComClient(http=http).get_follow_users('customer-1')
    assert {row['userid'] for row in rows} == {'a', 'b'}
    assert len(rows) == 2
    assert all('get_follow_user_list' not in str(r.url) for r in requests)


@pytest.mark.anyio
@pytest.mark.parametrize('payload', [
    {}, {'follow_user': ['employee-id']}, {'follow_user': [{}]},
    {'follow_user': [], 'next_cursor': 'repeat'},
    {'errcode': 60020, 'errmsg': 'blocked'},
])
async def test_invalid_or_incomplete_followers_never_return_empty_success(configured, payload):
    def handle(request):
        if request.url.path.endswith('/gettoken'):
            return httpx.Response(200, json={'access_token': 'test-token', 'expires_in': 7200})
        return httpx.Response(200, json=payload)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url='https://mock.invalid') as http:
        with pytest.raises(WeComError):
            await WeComClient(http=http).get_follow_users('customer-1')


@pytest.mark.anyio
async def test_partial_customer_list_reports_failures_and_retries_failed_detail(configured):
    attempts = 0
    def handle(request):
        nonlocal attempts
        path = request.url.path
        if path.endswith('/gettoken'):
            data = {'access_token': 'test-token', 'expires_in': 7200}
        elif path.endswith('/get_follow_user_list'):
            data = {'follow_user': ['a', 'b']}
        elif path.endswith('/list'):
            data = {'external_userid': ['customer-1']}
        else:
            attempts += 1
            data = ({'errcode': 84061, 'errmsg': 'no permission'} if attempts == 1 else
                    {'external_contact': {'external_userid': 'customer-1', 'name': 'test'}})
        return httpx.Response(200, json=data)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url='https://mock.invalid') as http:
        rows = await WeComClient(http=http).list_all_external_contacts()
    assert attempts == 2
    assert len(rows) == 1
    assert len(rows.errors) == 1


@pytest.mark.anyio
async def test_partial_results_recorded_and_failed_followers_preserved(monkeypatch):
    engine = make_engine()
    for model in (WeComSyncJob, WeComExternalContact, WeComFollowRelationship):
        model.__table__.create(engine)
    class API:
        async def list_all_external_contacts(self):
            return ExternalContactBatch([{'external_userid': 'customer-1', 'name': 'test'}], ['b: 84061'])
        async def get_follow_users(self, external_userid):
            raise WeComError(-1, 'second page failed', 'externalcontact/get')
    monkeypatch.setattr(service.wecom_client, 'get_client', lambda: API())
    with Session(engine) as raw:
        session = SyncSessionAsAsync(raw)
        job = await service.sync_external_contacts(session, user=SimpleNamespace(id=1))
        assert (job.status, job.success_count, job.fail_count) == ('partial', 1, 1)
        assert job.detail['failed_members'] == 1
        raw.flush()
        contact = raw.query(WeComExternalContact).one()
        relation = WeComFollowRelationship(external_contact_id=contact.id, wecom_userid='a', status='active')
        raw.add(relation)
        raw.flush()
        second = await service.sync_follow_relations(session, user=SimpleNamespace(id=1))
        assert second.fail_count == 1
        assert relation.status == 'active'
    engine.dispose()


@pytest.mark.anyio
async def test_unbound_search_includes_full_company_name():
    from app.modules.wecom.model import WeComUser

    engine = make_engine()
    for model in (WeComExternalContact, WeComFollowRelationship, WeComUser):
        model.__table__.create(engine)
    with Session(engine) as raw:
        raw.add(WeComExternalContact(
            external_userid='external-full-name-search', name='联系人',
            corp_name='华兴', raw_data={'corp_full_name': '杭州华兴包装有限公司'},
            normalize_status='pending',
        ))
        raw.flush()
        rows, total = await service.unbound_contacts(
            SyncSessionAsAsync(raw), keyword='杭州华兴包装', page=1, page_size=20,
        )
        assert total == 1 and rows[0]['corp_name'] == '华兴'
        assert rows[0]['corp_full_name'] == '杭州华兴包装有限公司'
    engine.dispose()


@pytest.mark.anyio
async def test_unbound_reason_filter_applies_before_pagination_and_combines_with_keyword():
    from app.modules.wecom.customer_import import HOLD_NO_FOLLOWER, HOLD_SHORT_COMPANY_MATCH
    from app.modules.wecom.model import WeComUser

    engine = make_engine()
    for model in (WeComExternalContact, WeComFollowRelationship, WeComUser):
        model.__table__.create(engine)
    with Session(engine) as raw:
        for identifier, name, short in [(1, '甲', '华兴'), (2, '乙', '华兴'), (3, '丙', None)]:
            raw.add(WeComExternalContact(
                id=identifier, external_userid=f'reason-{identifier}', name=name,
                corp_name=short, normalize_status='pending',
            ))
        raw.flush()
        session = SyncSessionAsAsync(raw)
        rows, total = await service.unbound_contacts(
            session, keyword=None, hold_reason=HOLD_SHORT_COMPANY_MATCH, page=2, page_size=1,
        )
        assert total == 2
        assert [row['id'] for row in rows] == [1]
        rows, total = await service.unbound_contacts(
            session, keyword='华兴', hold_reason=HOLD_NO_FOLLOWER, page=1, page_size=20,
        )
        assert total == 0 and rows == []
    engine.dispose()


@pytest.mark.anyio
async def test_follower_names_resolve_without_creating_or_binding_accounts():
    from app.modules.wecom.model import WeComUser
    from app.modules.user.model import User
    engine=make_engine()
    # 待确认列表会顺带算出「能否自动导入」；customers/contacts/users 已由
    # make_engine 建好，这里只补企微镜像相关的表。
    for model in (WeComExternalContact,WeComFollowRelationship,WeComUser):
        model.__table__.create(engine)
    with Session(engine) as raw:
        raw.add(WeComExternalContact(id=1,external_userid='external-internal-id',name='客户',normalize_status='pending'))
        raw.add(User(id=1,name='CRM姓名',username='existing-name',password_hash='!',wecom_userid='bound'))
        raw.add(WeComUser(wecom_userid='unbound',name='李浩轩'))
        raw.add(WeComUser(wecom_userid='bound',name='企微原姓名'))
        for i,uid in enumerate(('unbound','bound','unknown'),1):
            raw.add(WeComFollowRelationship(external_contact_id=1,wecom_userid=uid,status='active'))
        raw.flush()
        rows,total=await service.unbound_contacts(SyncSessionAsAsync(raw),keyword=None,page=1,page_size=20)
        assert total==1
        followers={item['wecom_userid']:item for item in rows[0]['followers']}
        assert {uid:item['name'] for uid,item in followers.items()}=={'unbound':'李浩轩','bound':'企微原姓名','unknown':None}
        # 谁没有 CRM 账号，名单上要能直接看出来
        assert followers['bound']['crm_user_id']==1 and followers['bound']['crm_user_name']=='CRM姓名'
        assert followers['unbound']['crm_user_id'] is None
        # 有已绑定账号的跟进人 → 可导入；未绑定账号的同事只留在企微侧
        assert rows[0]['import_hold_reason'] is None
        assert raw.query(User).count()==1
        assert raw.query(WeComUser).filter_by(wecom_userid='unbound').one().user_id is None
    engine.dispose()


@pytest.mark.anyio
async def test_unbound_list_leaves_importable_contacts_without_hold_reason():
    from app.modules.wecom.model import WeComUser
    from app.modules.user.model import User
    engine=make_engine()
    for model in (WeComExternalContact,WeComFollowRelationship,WeComUser):
        model.__table__.create(engine)
    with Session(engine) as raw:
        raw.add(WeComExternalContact(id=1,external_userid='ext-ok',name='张三',normalize_status='pending'))
        raw.add(User(id=1,name='王松',username='wangsong',password_hash='!',wecom_userid='WangSong',status='active'))
        raw.add(WeComFollowRelationship(external_contact_id=1,wecom_userid='WangSong',status='active'))
        raw.flush()
        rows,total=await service.unbound_contacts(SyncSessionAsAsync(raw),keyword=None,page=1,page_size=20)
        assert total==1
        assert rows[0]['import_hold_reason'] is None
        assert rows[0]['followers'][0]['crm_user_id']==1
    engine.dispose()


@pytest.mark.anyio
async def test_unbound_list_keeps_id_order_and_no_multi_owner_reason():
    from app.modules.wecom.model import WeComUser
    from app.modules.user.model import User
    engine=make_engine()
    for model in (WeComExternalContact,WeComFollowRelationship,WeComUser):
        model.__table__.create(engine)
    with Session(engine) as raw:
        raw.add_all([
            User(id=1,name='甲',username='u1',password_hash='!',wecom_userid='A',status='active'),
            User(id=2,name='乙',username='u2',password_hash='!',wecom_userid='B',status='active'),
            WeComExternalContact(id=1,external_userid='ext-unmapped',name='只有一个没账号的跟进人',normalize_status='pending'),
            WeComExternalContact(id=2,external_userid='ext-multi',name='多人跟进',normalize_status='pending'),
            WeComExternalContact(id=3,external_userid='ext-ok',name='可导入',normalize_status='pending'),
            WeComFollowRelationship(external_contact_id=1,wecom_userid='C',status='active'),
            WeComFollowRelationship(external_contact_id=2,wecom_userid='A',status='active'),
            WeComFollowRelationship(external_contact_id=2,wecom_userid='B',status='active'),
            WeComFollowRelationship(external_contact_id=3,wecom_userid='A',status='active'),
        ])
        raw.flush()
        rows,total=await service.unbound_contacts(SyncSessionAsAsync(raw),keyword=None,page=1,page_size=10)
        assert total==3
        # 多人跟进不再扣住；列表保持 id 倒序
        assert [row['id'] for row in rows]==[3,2,1]
        assert rows[0]['import_hold_reason'] is None
        assert rows[1]['import_hold_reason'] is None
        assert rows[2]['import_hold_reason']=='有跟进员工没有对应的 CRM 账号'
        first,_=await service.unbound_contacts(SyncSessionAsAsync(raw),keyword=None,page=1,page_size=1)
        assert [row['id'] for row in first]==[3]
    engine.dispose()


@pytest.mark.anyio
async def test_company_contacts_lists_same_short_name_within_data_scope():
    from conftest import follow_customer, make_user

    engine = make_engine()
    WeComExternalContact.__table__.create(engine)
    with Session(engine) as raw:
        raw.add_all([
            User(id=1, username="viewer", name="查看人", password_hash="!"),
            Customer(id=1, name="何海堂"),
            Customer(id=2, name="刁军"),
            Customer(id=3, name="范围外客户"),
            Contact(id=1, customer_id=1, name="何海堂"),
            Contact(id=2, customer_id=2, name="刁军"),
            Contact(id=3, customer_id=3, name="范围外联系人"),
            WeComExternalContact(id=1, external_userid="e1", name="何海堂", corp_name="臣烨泰",
                                 crm_customer_id=1, crm_contact_id=1, raw_data={}),
            WeComExternalContact(id=2, external_userid="e2", name="刁军", corp_name="臣烨泰",
                                 crm_customer_id=2, crm_contact_id=2, raw_data={}),
            WeComExternalContact(id=3, external_userid="e3", name="范围外", corp_name="臣烨泰",
                                 crm_customer_id=3, crm_contact_id=3, raw_data={}),
        ])
        raw.flush()
        follow_customer(raw, 1, 1)
        follow_customer(raw, 2, 1)
        viewer = make_user(1, permissions=("customer:view",))
        rows = await service.company_contacts(SyncSessionAsAsync(raw), viewer, 1)
        assert [(row["id"], row["customer_id"]) for row in rows] == [(2, 2)]
        assert rows[0]["company"] == "臣烨泰"

        # 有企业全称的客户导入时已按公司归到一个客户，不再跨档案列
        raw.get(WeComExternalContact, 1).raw_data = {"corp_full_name": "臣烨泰有限公司"}
        raw.flush()
        assert await service.company_contacts(SyncSessionAsAsync(raw), viewer, 1) == []
    engine.dispose()
