"""客户分组和回收关闭，独立内存库。"""
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.modules.customer import service
from app.modules.customer.model import Customer
from app.modules.shipment.drp_archive import archive_partners


@pytest.mark.anyio
async def test_shared_profile_and_no_duplicates():
    with Session(create_engine('sqlite://')) as db:
        db.connection().connection.driver_connection.executescript("""
        create table customers(id integer primary key);
        insert into customers values (1),(2),(3),(4),(5),(6);
        create table jst_drp_links(id integer, customer_id integer);
        insert into jst_drp_links values (1,2),(2,2),(3,3),(4,4),(5,5),(6,6);
        create table jst_buyer_links(id integer, customer_id integer);
        insert into jst_buyer_links values (1,3);
        create table jst_shipments(id integer,customer_id integer,status text,order_type text,drp_co_id_from text);
        insert into jst_shipments values (1,4,'Confirmed','普通',null),(2,2,'Cancelled','普通',null);
        create table quotes(id integer,customer_id integer,current_version_id integer,deleted_at text);
        insert into quotes values (1,5,1,null),(2,2,2,null);
        create table quote_versions(id integer,distribution_pricing boolean);
        insert into quote_versions values (1,0),(2,1);
        """)
        session = SimpleNamespace(execute=AsyncMock(side_effect=db.execute))
        with patch.object(service, 'apply_data_scope', AsyncMock(return_value=select(Customer.id).where(Customer.id < 6))):
            for mode, expected in [(None,[1,2,3,4,5]), (False,[1,3,4,5]), (True,[2,3,4,5])]:
                stmt = await service.filtered_customers(session, SimpleNamespace(id=1), is_distributor=mode)
                assert list(db.scalars(stmt.order_by(Customer.id))) == expected
        assert await service.channel_flags(session, 3) == dict(ordinary=True, distribution=True)
        assert await service.channel_flags(session, 2) == dict(ordinary=False, distribution=True)


@pytest.fixture
def channel_session():
    from datetime import UTC, datetime
    from conftest import SyncSessionAsAsync, make_engine
    from app.core.base import Base
    from app.modules.customer.model import CustomerFollower, Tag, customer_tags
    from app.modules.order.jst_order_store import JstOrder
    from app.modules.quote.model import Quote, QuoteVersion
    from app.modules.settings.model import SystemSetting
    from app.modules.shipment.model import JstBuyerLink, JstDrpLink, JstShipment
    from app.modules.user.model import User

    engine = make_engine()
    Base.metadata.create_all(engine, tables=[
        JstBuyerLink.__table__, JstDrpLink.__table__, JstShipment.__table__, JstOrder.__table__,
        SystemSetting.__table__, Tag.__table__, customer_tags,
    ])
    now = datetime.now(UTC)
    try:
        with Session(engine) as db:
            for uid, dept in [(1, 10), (2, 10), (3, 20)]:
                db.add(User(id=uid, department_id=dept, name=str(uid), username=str(uid), password_hash="x"))
            for cid, uid in enumerate([1, 1, 2, None, 3, 1, 1, 1], 1):
                db.add(Customer(id=cid, name=f"客户{cid}", pool_status="public" if uid is None else "private",
                                deleted_at=now if cid == 7 else None, last_contact_unknown=cid != 2))
                if uid:
                    db.add(CustomerFollower(customer_id=cid, user_id=uid, source="manual",
                                            deleted_at=now if cid == 8 else None))
                if cid != 1:
                    db.add(JstDrpLink(customer_id=cid, drp_co_id=str(cid)))
            # 客户 2 只有分销业务，3、4、5、7、8 同时有线下出库，6 只有普通报价草稿。
            for io_id, (cid, status, kind, drp) in enumerate([
                (None, "Confirmed", None, None),
                (2, "Cancelled", None, None), (2, "Delete", None, None),
                (2, "Confirmed", "普通订单,供销Plus", None), (2, "Confirmed", None, " 91 "),
                (3, "Confirmed", None, None), (3, "Confirmed", "普通", " 0 "),
                (4, "WaitConfirm", None, " 0 "), (5, "Confirmed", "普通", ""),
                (7, "Confirmed", None, None), (8, "Confirmed", None, None),
            ], 1):
                db.add(JstShipment(io_id=io_id, customer_id=cid, status=status, shop_id="1",
                                   order_type=kind, drp_co_id_from=drp))
            for cid in (2, 6):
                db.add(Quote(id=cid, quote_no=f"Q{cid}", customer_id=cid, owner_id=1,
                             current_version_id=cid, status="draft"))
                db.add(QuoteVersion(id=cid, quote_id=cid, created_at=now, distribution_pricing=cid == 2))
            db.flush()
            yield SyncSessionAsAsync(db)
    finally:
        engine.dispose()


@pytest.mark.anyio
@pytest.mark.parametrize("scope,ordinary,distribution", [
    ("self", [6, 4, 1], [6, 4, 2]),
    ("department", [6, 4, 3, 1], [6, 4, 3, 2]),
    ("all", [8, 6, 5, 4, 3, 1], [8, 6, 5, 4, 3, 2]),
])
async def test_channel_scope_pages_and_counts(channel_session, scope, ordinary, distribution):
    from conftest import make_user
    from app.modules.customer import router

    user = make_user(1, permissions=("customer:view", "quote:view"), data_scope=scope)
    user.department_id = 10
    for mode, ids in [(False, ordinary), (True, distribution)]:
        args = dict(session=channel_session, user=user, is_distributor=mode)
        stages = (await router.customers_stage_distribution(**args))["data"]
        assert {stage["total"] for stage in stages} == {len(ids)}
        assert next(stage["count"] for stage in stages if stage["stage"] == "quote") == len({2, 6} & set(ids))
        count = await router.list_customers(**args, activity="unknown_contact", count_only=True, page=1, page_size=2)
        assert count["data"]["total"] == len(set(ids) - {2})
        for start in range(0, len(ids), 2):
            data = (await router.list_customers(**args, page=start // 2 + 1, page_size=2))["data"]
            assert data["total"] == len(ids)
            assert [row["id"] for row in data["items"]] == ids[start:start + 2]
        own = (await router.list_customers(**args, mine=True, page=1, page_size=20))["data"]
        assert [row["id"] for row in own["items"]] == [cid for cid in ids if cid in (1, 2, 6)]


@pytest.mark.anyio
async def test_only_ordinary_list_uses_shipment_set(channel_session):
    from conftest import make_user

    regular = await service.filtered_customers(channel_session, make_user(1), is_distributor=False)
    assert "customers.id IN (SELECT jst_shipments.customer_id" in str(regular)
    distributor = await service.filtered_customers(channel_session, make_user(1), is_distributor=True)
    assert "jst_shipments" not in str(distributor)
    with patch.object(channel_session, "execute", wraps=channel_session.execute) as execute:
        assert await service.channel_flags(channel_session, 4) == {"ordinary": True, "distribution": True}
        assert "jst_shipments.customer_id = customers.id" in str(execute.call_args.args[0])


@pytest.mark.anyio
async def test_similar_existing_customer_needs_claim():
    from unittest.mock import MagicMock
    def rows(items):
        result = MagicMock()
        result.scalars.return_value = result
        result.all.return_value = items
        return result
    partner = SimpleNamespace(name='ＡＢ 公司', drp_co_id='23')
    session = AsyncMock()
    session.get_bind = MagicMock(return_value=create_engine("sqlite://"))
    session.execute.side_effect = [rows([partner]), rows([]), rows([]), [('ab公司',None)]]
    result = await archive_partners(session, partner_ids={'23'}, include_history=True)
    assert result == dict(created=0,linked=0,skipped=1,archived=0)
    session.add.assert_not_called()


def test_no_recycle_writes():
    from fastapi import HTTPException
    from app.modules.settings import router
    routes = [r for r in router.router.routes if '/public-pool/' in r.path and r.methods & {'PATCH','POST'}]
    assert len(routes) == 6
    for r in routes:
        assert any(i.call == router.reject_retired_recycle for i in r.dependant.dependencies)
    with pytest.raises(HTTPException) as error:
        router.reject_retired_recycle()
    assert error.value.status_code == 410
