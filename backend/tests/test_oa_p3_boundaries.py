"""In-memory tests only, no live integration tokens or application startup."""
from contextlib import asynccontextmanager
from datetime import timedelta
import json

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import select

from app.modules.oa import archive_access as access
from app.modules.oa.result_archive import archive, history
from app.modules.oa.source_mapping import shipment_facts
from app.modules.order.jst_order_store import JstOrder
from app.modules.quote.model import Quote, QuoteVersion
from app.modules.shipment.model import JstShipment
from app.modules.shipment.price_change import JstShipmentPriceChange
from app.modules.user.model import User, Role, Permission, user_roles, role_permissions
from conftest import make_user
from test_oa_archive import example
from test_oa_sales_metric import sample
from test_shipment_board import board, NOW, _seed


@pytest.mark.anyio
async def test_raw_cost_not_in_order_view(board):
    from app.modules.shipment.router import get_shipment
    db, session = board
    JstShipmentPriceChange.__table__.create(db.get_bind(), checkfirst=True)
    batch = await _seed(db, session, 5, o_id=100)
    detail = dict(batch.raw['items'][0], cost_price='77.1234', inout_item_flds={'cost_price':'77.1234'})
    batch.raw = dict(batch.raw, items=[detail])
    db.commit()
    response = await get_shipment(batch.id, make_user(permissions=('order:view',)), session)
    assert '77.1234' not in json.dumps(response, default=str)
    db.expire_all()
    assert db.get(JstShipment, batch.id).raw['items'][0]['cost_price'] == '77.1234'


@pytest.mark.anyio
async def test_currency_in_old_snapshot(board):
    db, session = board
    db.add(JstOrder(order_id=100, ordered_at=NOW, synced_at=NOW,
        payload=dict(status='Sent', currency='USD', items=[{}],
            fulfillment_lines=[dict(oi_id=7, sku='S', quantity=1, unit='件')])))
    db.commit()
    with pytest.raises(ValueError, match='人民币'):
        await shipment_facts(session, user=make_user(permissions=('order:view',),data_scope='all'),order_id=100)


@pytest.mark.anyio
async def test_wrong_correction_pointer_on_retry(board):
    db, session = board
    history.create(db.get_bind())
    first = sample(value='10')
    await archive(session, 'demo', first)
    changed = sample(value='11', result_id='r2', as_of=first.as_of+timedelta(minutes=1))
    persisted = await archive(session, 'demo', changed)
    assert await archive(session, 'demo', persisted) == persisted
    with pytest.raises(ValueError):
        await archive(session, 'demo', changed.model_copy(update={'correction_of':'wrong-stream'}))
    assert len(db.execute(select(history)).all()) == 2


@pytest.mark.anyio
async def test_quote_permission_revoked_after_archive(board):
    db, session = board
    history.create(db.get_bind())
    for model in (Quote, QuoteVersion, Role, Permission):
        model.__table__.create(db.get_bind(), checkfirst=True)
    for table in (user_roles, role_permissions):
        table.create(db.get_bind(),checkfirst=True)
    actor = User(id=7, username='reader', name='模拟', password_hash='unused', status='active')
    db.add_all([actor, Role(id=7, code='reader', name='模拟', data_scope='all',status='active'),
        Permission(id=1,code='quote:view',name='查看'),Permission(id=2,code='price:manage',name='核价'),
        Quote(id=7, quote_no='Q-01', customer_id=8, owner_id=7,current_version_id=12),
        QuoteVersion(id=11,quote_id=7,version_no=1,created_at=NOW),
        QuoteVersion(id=12,quote_id=7,version_no=2,created_at=NOW)])
    db.execute(user_roles.insert().values(user_id=7,role_id=7))
    db.execute(role_permissions.insert(),[dict(role_id=7,permission_id=i) for i in (1,2)])
    await archive(session,'demo',example('F03e'))
    db.commit()

    @asynccontextmanager
    async def sessions():
        yield session

    app = FastAPI()
    app.include_router(access.router)
    grant = access.Grant(SecretStr('fixture'), 'demo', quotes=frozenset({('Q-01',1,2,'display')}),
                         quote_reader_id=7)
    access.install_archive_access(app,grant,sessions)
    path='/integration/v1/quote-comparisons/Q-01?base_version=1&current_version=2&purpose=display'
    async with AsyncClient(transport=ASGITransport(app=app),base_url='http://test',
                           headers={'Authorization':'Bearer fixture','X-Request-ID':'case'}) as client:
        allowed=await client.get(path)
        assert allowed.status_code == 200, allowed.text
        assert allowed.json()['base']['unit_cost']=='3.00'
        assert (await client.get(path+'&purpose=display')).status_code==400
        actor.status = 'disabled'
        db.commit()
        assert (await client.get(path)).status_code == 403
        actor.status = 'active'
        db.get(Quote, 7).current_version_id = 11
        db.commit()
        assert (await client.get(path)).status_code == 403
        db.get(Quote, 7).current_version_id = 12
        db.execute(role_permissions.delete().where(role_permissions.c.permission_id==2))
        db.commit()
        denied=await client.get(path)
        assert denied.status_code==403 and 'unit_cost' not in denied.text and 'E-71' not in denied.text


@pytest.mark.parametrize('code',['F01b','F03e'])
def test_timestamp_retains_microseconds_within_contract(code):
    model = example(code)
    stamp = model.as_of.replace(microsecond=123456)
    saved = model.model_copy(update={'as_of':stamp})
    body = saved.model_dump_json()
    assert len(json.loads(body)['as_of']) <= 29
    assert type(model).model_validate_json(body).as_of == stamp
