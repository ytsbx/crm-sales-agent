"""企微客户建档：身份不明不合并、原负责人唯一匹配、预览和重试。"""
from types import SimpleNamespace as Obj

import pytest
from pydantic import ValidationError
from sqlalchemy import select, func, text
from sqlalchemy.orm import Session

from app.core.audit import AuditLog
from app.core.errors import AppError
from app.modules.customer.model import Customer, Contact
from app.modules.user.model import User
from app.modules.wecom.customer_import import _plan, preview_import, execute_import
from app.modules.wecom import customer_import
from app.modules.wecom.model import WeComExternalContact as External, WeComFollowRelationship as Follow, WeComSyncJob
from app.modules.wecom.schema import CreateCustomerRequest
from app.modules.wecom.service import create_customer_from_contact, unbound_candidates
from conftest import make_engine, SyncSessionAsAsync


@pytest.mark.parametrize("field", ["name", "short_name", "region", "address", "level", "source"])
def test_manual_wecom_customer_respects_customer_column_length(field):
    limit = Customer.__table__.c[field].type.length
    data = {"name": "客户", field: "字" * limit}
    assert getattr(CreateCustomerRequest(**data), field) == "字" * limit
    data[field] += "字"
    with pytest.raises(ValidationError, match=str(limit)):
        CreateCustomerRequest(**data)


def row(i=1, *, name='客户甲', full='', short=''):
    return Obj(id=i, external_userid=f'ext-{i}', name=name, corp_name=short,
               raw_data={'corp_full_name': full}, last_sync_at=None)


def user(i=1, uid='staff-1', status='active'):
    return Obj(id=i, wecom_userid=uid, status=status)


def relation(i=1, row_id=1, uid='staff-1'):
    return Obj(id=i, external_contact_id=row_id, wecom_userid=uid, status='active')


def company(i=1, name='甲有限公司', owner=1, kind='企业', deleted=False, status='active', pool='private'):
    return Obj(id=i, name=name, customer_type=kind, owner_id=owner, deleted_at=deleted or None, status=status, pool_status=pool)


def snapshot(rows, users=None, customers=None, contacts=None, followers=None, customer_followers=None):
    return rows, users if users is not None else [user()], customers or [], contacts or [], followers if followers is not None else [relation(row_id=r.id, i=r.id) for r in rows], customer_followers or []


def test_explicit_company_groups_contacts_but_personal_names_are_not_identity():
    rows=[row(1,full='甲有限公司'),row(2,full='甲有限公司'),row(3,name='张三'),row(4,name='张三')]
    summary, groups, _held, _peers = _plan(snapshot(rows),'hold')
    assert summary['new_company_customers']==1
    assert summary['new_personal_customers']==2
    assert summary['import_contacts']==4
    assert len(groups)==3


@pytest.mark.parametrize('kwargs', [{'name':''}, {'name':'字'*65}, {'full':'字'*201}])
def test_uncertain_names_stay_pending(kwargs):
    result,_,_,_=_plan(snapshot([row(**kwargs)]),'hold')
    assert result['held_contacts']==1 and result['import_contacts']==0


def test_same_short_company_names_require_manual_review():
    from app.modules.wecom.customer_import import HOLD_SHORT_COMPANY_MATCH

    result, groups, held, peers = _plan(snapshot(
        [row(1, name='联系人甲', short='华兴'), row(2, name='联系人乙', short='华兴')],
        users=[user(), user(2, 'staff-2')],
        followers=[relation(1, 1), relation(2, 2, 'staff-2')]), 'hold')
    assert result['import_contacts'] == 0 and groups == []
    assert held == {1: HOLD_SHORT_COMPANY_MATCH, 2: HOLD_SHORT_COMPANY_MATCH}
    assert peers == {1: ['同简称联系人：联系人乙'], 2: ['同简称联系人：联系人甲']}


def test_single_short_company_creates_company_unless_existing_customer_matches():
    from app.modules.wecom.customer_import import HOLD_SHORT_COMPANY_MATCH

    pending = [row(short='华兴')]
    result, groups, held, _ = _plan(snapshot(pending), 'hold')
    assert not held and result['new_company_customers'] == 1
    assert groups[0]['name'] == '华兴'
    result, groups, held, peers = _plan(snapshot(pending, customers=[company(name='华兴')]), 'hold')
    assert result['existing_customer_contacts'] == 0 and not groups
    assert held == {1: HOLD_SHORT_COMPANY_MATCH}
    assert peers[1] == ['已有客户：华兴']


def test_short_only_contact_does_not_join_full_company_group():
    from app.modules.wecom.customer_import import HOLD_SHORT_COMPANY_MATCH

    pending = [row(1, full='华兴有限公司', short='华兴'),
               row(2, full='华兴有限公司', short='华兴'),
               row(3, short='华兴')]
    result, groups, held, _ = _plan(snapshot(pending), 'hold')
    assert result['import_contacts'] == 2
    assert len(groups) == 1 and groups[0]['name'] == '华兴有限公司'
    assert held == {3: HOLD_SHORT_COMPANY_MATCH}


def test_placeholder_company_name_stays_pending():
    result,_,held,_=_plan(snapshot([row(name='徐蓉菲',short='未命名企业')]),'hold')
    assert result['held_contacts']==1 and result['import_contacts']==0
    assert held=={1: '只有公司简称，需确认公司全称'}


@pytest.mark.parametrize('users,followers,reason', [
    ([],[relation()], '有跟进员工没有对应的 CRM 账号'),
    ([user(status='disabled')],[relation()], '有跟进员工没有对应的 CRM 账号'),
    ([user(),user(2)],[relation()], '有跟进员工没有对应的 CRM 账号'),
    ([user()],[], '没有跟进员工，无法确定归属'),
])
def test_no_bound_follower_still_holds(users,followers,reason):
    result,_,held,_=_plan(snapshot([row()],users=users,followers=followers),'hold')
    assert result['held_contacts']==1
    assert result['import_contacts']==0
    assert held=={1: reason}


def test_personal_same_name_existing_customer_gets_specific_reason():
    from app.modules.wecom.customer_import import HOLD_SAME_NAME_PERSONAL

    result, groups, held, _ = _plan(
        snapshot([row(1, name='飞')], customers=[company(1, name='飞', kind='个人')]),
        'hold',
    )
    assert result['held_contacts'] == 1 and result['import_contacts'] == 0
    assert groups == []
    assert held == {1: HOLD_SAME_NAME_PERSONAL}


def test_multiple_personal_same_name_customers_are_not_called_duplicate():
    from app.modules.wecom.customer_import import HOLD_SAME_NAME_MULTIPLE

    result, groups, held, _ = _plan(
        snapshot(
            [row(1, name='飞')],
            customers=[company(1, name='飞', kind='个人'), company(2, name='飞', kind='个人')],
        ),
        'hold',
    )
    assert result['held_contacts'] == 1 and result['import_contacts'] == 0
    assert groups == []
    assert held == {1: HOLD_SAME_NAME_MULTIPLE}


def test_multiple_bound_followers_import_as_followers_not_held():
    result,groups,held,_=_plan(
        snapshot([row()], users=[user(),user(2,'staff-2')],
                 followers=[relation(),relation(2,1,'staff-2')]), 'hold')
    assert result['held_contacts']==0 and result['import_contacts']==1
    assert result['import_followers']==2
    assert held=={}
    group=groups[0]
    assert group['follower_ids']=={1,2}
    # 客户没有默认负责人：所有绑定员工都是跟进人，联系人不再挂 owner
    assert group['owner_id'] is None
    assert all(owner is None for _,owner in group['rows'])


def test_company_with_different_followers_imports_one_customer():
    result,groups,held,_=_plan(snapshot(
        [row(1,full='甲有限公司'),row(2,name='客户乙',full='甲有限公司')],
        users=[user(),user(2,'staff-2')], followers=[relation(),relation(2,2,'staff-2')]),'hold')
    assert result['held_contacts']==0
    assert result['import_contacts']==2
    assert len(groups)==1
    assert groups[0]['follower_ids']=={1,2}
    assert held=={}


@pytest.mark.parametrize('customers', [
    [company(),company(2)], [company(deleted=True)], [company(status='disabled')],
    [company(kind='个人')],
])
def test_existing_customer_conflicts_are_not_merged(customers):
    result,_,_,_=_plan(snapshot([row(full='甲有限公司')],customers=customers),'hold')
    assert result['import_contacts']==0 and result['held_contacts']==1


def test_existing_customer_with_other_owner_gets_followers_not_held():
    result,groups,held,_=_plan(
        snapshot([row(full='甲有限公司')], users=[user(),user(2,'staff-2')],
                 customers=[company(owner=2)],
                 followers=[relation(), relation(2,1,'staff-2')]), 'hold')
    assert result['held_contacts']==0 and result['import_contacts']==1
    assert held=={}
    # 既有客户不写负责人；组内的绑定员工都补成跟进人
    assert groups[0]['owner_id'] is None
    assert groups[0]['follower_ids']=={1,2}


def test_existing_personal_name_and_source_link_need_review():
    result,_,_,_=_plan(snapshot([row(name='张三')],customers=[company(name='张三',kind='个人')]),'hold')
    assert result['held_contacts']==1
    result,_,held,_=_plan(snapshot([row()],contacts=[Obj(id=1,external_userid='ext-1',customer_id=9,deleted_at=None)]),'hold')
    assert held=={1:'已有同来源联系人，请核对关联'}
    assert result['held_contacts']==1


@pytest.fixture
def db():
    engine=make_engine()
    # SQLite测试库明确使用与PG相同的部分唯一索引，而非把它退化成整列唯一。
    with engine.begin() as conn:
        conn.execute(text('DROP INDEX uq_contacts_primary_per_customer'))
        conn.execute(text('CREATE UNIQUE INDEX uq_contacts_primary_per_customer ON contacts(customer_id) WHERE is_primary AND deleted_at IS NULL'))
    for model in (External,Follow,WeComSyncJob,AuditLog):model.__table__.create(engine)
    with Session(engine) as raw:
        raw.add(User(id=1,name='员工甲',username='test-owner',password_hash='not-a-real-hash',status='active',wecom_userid='staff-1'))
        raw.add(User(id=2,name='员工乙',username='test-owner-2',password_hash='not-a-real-hash',status='active',wecom_userid='staff-2'))
        for i in (1,2):
            raw.add(External(id=i,external_userid=f'ext-{i}',name=f'联系人{i}',raw_data={'corp_full_name':'甲有限公司'},normalize_status='pending'))
            raw.add(Follow(id=i,external_contact_id=i,wecom_userid='staff-1',status='active'))
        # 联系人 1 同时被员工乙跟进：导入后应落成两个跟进人
        raw.add(Follow(id=3,external_contact_id=1,wecom_userid='staff-2',status='active'))
        raw.commit()
        yield raw, SyncSessionAsAsync(raw)
    engine.dispose()


@pytest.mark.anyio
async def test_company_import_real_persistence_idempotent_and_audited(db):
    raw,session=db
    preview=await preview_import(session)
    assert preview['new_company_customers']==1 and preview['import_contacts']==2
    result=await execute_import(session,digest=preview['digest'],source='SYSTEM')
    raw.commit()
    c=raw.scalars(select(Customer)).one()
    assert c.owner_id is None and c.pool_status=='private' and c.level is None
    assert c.last_contact_unknown and c.last_followup_at is None
    contacts=raw.scalars(select(Contact)).all()
    assert len(contacts)==2 and {x.external_userid for x in contacts}=={'ext-1','ext-2'}
    assert all(x.customer_id==c.id and x.owner_id is None for x in contacts)
    from app.modules.customer.model import CustomerFollower
    followers=raw.scalars(select(CustomerFollower).where(CustomerFollower.deleted_at.is_(None))).all()
    assert {f.user_id for f in followers}=={1,2}
    assert preview['import_followers']==2
    assert sum(x.is_primary for x in contacts)==1
    assert raw.scalar(select(func.count()).select_from(AuditLog))==1
    for ext in raw.scalars(select(External)):
        assert ext.crm_customer_id==c.id and ext.crm_contact_id
    with pytest.raises(AppError) as exc:
        await execute_import(session,digest=preview['digest'])
    assert exc.value.http_status==409
    again=await preview_import(session)
    repeat=await execute_import(session,digest=again['digest'])
    raw.commit()
    assert repeat['import_contacts']==0
    assert raw.scalar(select(func.count()).select_from(Customer))==1
    assert raw.scalar(select(func.count()).select_from(Contact))==2
    assert result['job_id']


@pytest.mark.anyio
@pytest.mark.parametrize("fields,expected_source", [({}, "企业微信"), ({"source": "老客户介绍"}, "老客户介绍")])
async def test_manual_create_preserves_customer_source(db, fields, expected_source):
    raw, session = db
    payload = CreateCustomerRequest(name="逐条核对客户", **fields)
    result = await create_customer_from_contact(session, user=Obj(id=1), contact_id=1, payload=payload.model_dump())

    assert raw.get(Customer, result["customer_id"]).source == expected_source
    assert raw.get(Contact, result["contact_id"]).source == "企业微信"


@pytest.mark.anyio
async def test_changed_owner_binding_invalidates_preview(db):
    raw,session=db
    preview=await preview_import(session)
    raw.get(User,1).wecom_userid='other'
    raw.flush()
    with pytest.raises(AppError) as exc:
        await execute_import(session,digest=preview['digest'])
    assert exc.value.http_status==409
    assert raw.scalar(select(func.count()).select_from(Customer))==0


@pytest.mark.anyio
async def test_existing_company_preserves_customer_details(db):
    raw,session=db
    raw.add(Customer(id=10,name='甲有限公司',customer_type='企业',owner_id=1,level='A',source='老客户介绍',remark='不可改'))
    raw.commit()
    preview=await preview_import(session)
    assert preview['existing_customer_contacts']==2
    await execute_import(session,digest=preview['digest']);raw.commit()
    existing=raw.get(Customer,10)
    assert (existing.owner_id,existing.level,existing.source,existing.remark)==(1,'A','老客户介绍','不可改')
    assert raw.scalar(select(func.count()).select_from(Customer))==1


@pytest.mark.anyio
async def test_failed_second_contact_rolls_back_entire_batch(db,monkeypatch):
    raw,session=db
    preview=await preview_import(session)
    original=customer_import.create_contact_for_customer
    calls=0
    async def fail_second(*args,**kwargs):
        nonlocal calls
        calls+=1
        if calls==2:raise RuntimeError('simulated write failure')
        return await original(*args,**kwargs)
    monkeypatch.setattr(customer_import,'create_contact_for_customer',fail_second)
    with pytest.raises(RuntimeError):await execute_import(session,digest=preview['digest'])
    raw.rollback()
    assert raw.scalar(select(func.count()).select_from(Customer))==0
    assert raw.scalar(select(func.count()).select_from(Contact))==0
    assert all(x.crm_contact_id is None for x in raw.scalars(select(External)))


@pytest.mark.anyio
@pytest.mark.parametrize('permissions', [
    {'wecom:manage'}, {'wecom:manage','customer:create'},
    {'customer:create','customer:assign'},
])
async def test_http_requires_all_three_permissions(db,permissions):
    import httpx
    from fastapi import FastAPI
    from app.core.jsonio import DecimalJSONResponse
    from app.core.database import get_db
    from app.core.deps import get_current_user
    from app.core.errors import register_exception_handlers
    from app.modules.wecom.router import router
    raw,session=db
    app=FastAPI(default_response_class=DecimalJSONResponse);register_exception_handlers(app);app.include_router(router)
    async def viewer():return Obj(id=1,roles=[],has=lambda code:code in permissions)
    async def database():yield session
    app.dependency_overrides[get_current_user]=viewer
    app.dependency_overrides[get_db]=database
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
        assert (await client.get('/integrations/wecom/customer-import/preview')).status_code==403
        assert (await client.post('/integrations/wecom/customer-import',json={'digest':'a'*64})).status_code==403
    assert raw.scalar(select(func.count()).select_from(Customer))==0


@pytest.mark.anyio
async def test_http_preview_confirm_and_payload_rejection(db):
    import httpx
    from fastapi import FastAPI
    from app.core.jsonio import DecimalJSONResponse
    from app.core.database import get_db
    from app.core.deps import get_current_user
    from app.core.errors import register_exception_handlers
    from app.modules.wecom.router import router
    raw,session=db
    app=FastAPI(default_response_class=DecimalJSONResponse);register_exception_handlers(app);app.include_router(router)
    permissions = {'wecom:view', 'wecom:import_preview', 'customer:create', 'customer:assign'}
    async def viewer():return Obj(id=1,roles=[],has=permissions.__contains__)
    async def database():yield session
    app.dependency_overrides[get_current_user]=viewer
    app.dependency_overrides[get_db]=database
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
        preview=await client.get('/integrations/wecom/customer-import/preview')
        assert preview.status_code==200
        digest=preview.json()['data']['digest']
        assert (await client.post('/integrations/wecom/customer-import',json={'digest':digest})).status_code==403
        permissions.add('wecom:import')
        assert (await client.post('/integrations/wecom/customer-import',json={'digest':digest,'owner_id':999})).status_code==400
        result=await client.post('/integrations/wecom/customer-import',json={'digest':digest})
        assert result.status_code==200 and result.json()['data']['import_contacts']==2
    assert raw.scalar(select(func.count()).select_from(Customer))==1


def test_similar_company_names_are_held_for_manual_confirmation():
    from app.modules.wecom.customer_import import HOLD_SHORT_COMPANY_MATCH

    rows = [row(1, name='张三', short='臣烨泰'), row(2, name='李四', short='臣烨泰科技')]
    result, groups, held, peers = _plan(
        snapshot(rows, followers=[relation(1, 1), relation(2, 2)]), 'hold')
    assert result['import_contacts'] == 0 and result['held_contacts'] == 2
    assert groups == []
    assert held == {1: HOLD_SHORT_COMPANY_MATCH, 2: HOLD_SHORT_COMPANY_MATCH}
    assert '相似简称联系人：李四（臣烨泰科技）' in peers[1]
    assert '相似简称联系人：张三（臣烨泰）' in peers[2]


def test_similar_name_to_existing_customer_is_held():
    from app.modules.wecom.customer_import import HOLD_SIMILAR_COMPANY

    result, _, held, peers = _plan(
        snapshot([row(name='张三', short='臣烨泰科技')],
                 customers=[company(name='臣烨泰有限公司')],
                 followers=[relation()]), 'hold')
    assert result['import_contacts'] == 0
    assert held == {1: HOLD_SIMILAR_COMPANY}
    assert peers[1] == ['已有客户：臣烨泰有限公司']


def test_city_and_industry_overlap_alone_is_not_duplicate():
    """只有"深圳市…网络科技"这一层骨架相同，不算重复。

    2026-12-03 服务器实测：「深圳市佰森乐网络科技有限公司」被判成疑似
    「深圳市易佰网络科技有限公司」（整串像 84%），而右侧候选一个都没有，
    同一屏自相矛盾。现在两边共用"粗筛 + 打分"，这类骨架重合不再触发。
    """
    result, _, held, peers = _plan(
        snapshot([row(name='邓秀', short='深圳市佰森乐网络科技有限公司')],
                 customers=[company(name='深圳市易佰网络科技有限公司')],
                 followers=[relation()]), 'hold')
    assert result['import_contacts'] == 1
    assert held == {}
    assert peers == {}


def test_similar_short_names_show_each_other_as_related():
    from app.modules.wecom.customer_import import HOLD_SHORT_COMPANY_MATCH

    rows = [row(1, name='甲', short='臣烨泰'), row(2, name='乙', short='臣烨泰科技')]
    result, groups, held, peers = _plan(
        snapshot(rows, followers=[relation(1, 1), relation(2, 2)]), 'hold')
    assert result['import_contacts'] == 0 and groups == []
    assert held == {1: HOLD_SHORT_COMPANY_MATCH, 2: HOLD_SHORT_COMPANY_MATCH}
    assert peers[1] == ['相似简称联系人：乙（臣烨泰科技）']
    assert peers[2] == ['相似简称联系人：甲（臣烨泰）']


@pytest.mark.parametrize("second_kind", ["short", "full"])
def test_distinct_company_names_in_same_batch_are_importable(second_kind):
    rows = [
        row(1, short="深圳市佰森乐网络科技"),
        row(2, **{second_kind: "深圳市易佰网络科技有限公司"}),
    ]
    result, _, held, peers = _plan(snapshot(rows), "hold")
    assert result["new_company_customers"] == 2
    assert held == peers == {}


@pytest.mark.anyio
async def test_wecom_candidates_prefer_full_name_even_without_short_name(db_session, monkeypatch):
    from unittest.mock import AsyncMock
    from tests.conftest import make_user

    External.__table__.create(db_session.get_bind(), checkfirst=True)
    db_session.add(External(id=1, external_userid="corp-full-only", name="联系人",
                            raw_data={"corp_full_name": "  宏远包装有限公司  "}))
    db_session.flush()
    lookup = AsyncMock(return_value=[])
    monkeypatch.setattr("app.modules.wecom.service.find_duplicate_customers", lookup)
    session = SyncSessionAsAsync(db_session)
    await unbound_candidates(session, 1, user=make_user(data_scope="all"))
    lookup.assert_awaited_once_with(
        session, company_name="宏远包装有限公司", customer_type="企业", mobile=None, owner_ids=None,
    )
