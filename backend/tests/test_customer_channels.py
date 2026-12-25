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
