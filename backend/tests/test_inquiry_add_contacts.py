from unittest.mock import AsyncMock
import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session
from app.core.errors import AppError
from app.modules.inquiry import contacts as router
from types import SimpleNamespace
from app.modules.customer.model import Contact, Customer
from app.modules.dingtalk.router import StartApproval
from conftest import make_engine, SyncSessionAsAsync, make_user


@pytest.mark.anyio
async def test_inquiry_contact_add_only(monkeypatch):
    engine = make_engine()
    audit = AsyncMock()
    monkeypatch.setattr(router, 'write_audit', audit)
    monkeypatch.setattr(router, 'client_ip', lambda _: None)
    try:
        with engine.begin() as conn:
            conn.execute(text('DROP INDEX uq_contacts_primary_per_customer'))
            conn.execute(text('CREATE UNIQUE INDEX uq_contacts_primary_per_customer ON contacts(customer_id) WHERE is_primary=1 AND deleted_at IS NULL'))
        with Session(engine) as raw:
            raw.add(Customer(id=1, name='模拟客户', pool_status='public'))
            raw.add(Contact(customer_id=1, name='原联系人', mobile='13800000000', is_primary=True))
            raw.commit()
            user = make_user(101, roles=('admin',), data_scope='all')
            async def add(*numbers, customer_id=1):
                data = StartApproval(add_contacts=[dict(name='测试', mobile=n) for n in numbers])
                session = SyncSessionAsAsync(raw)
                chosen = await router.prepare_contacts(session, user, SimpleNamespace(customer_id=customer_id), data.add_contacts)
                added = await router.save_contacts(session, user, customer_id, chosen, None)
                await session.commit()
                return added
            with pytest.raises(AppError):
                await router.prepare_contacts(SyncSessionAsAsync(raw), make_user(102, roles=(), permissions=()),
                                              SimpleNamespace(customer_id=1), [])
            with pytest.raises(AppError):
                await add('13700000000', '138****0000')
            with pytest.raises(AppError):
                await add('13800000000', customer_id=999)
            assert await add('+86 13800000000','13700000000','137-0000-0000') == 1
            assert await add('13700000000') == 0
            assert await add('0571-12345678') == 1
            assert audit.await_count == 2
            items = raw.scalars(select(Contact).order_by(Contact.id)).all()
            assert len(items) == 3 and items[0].name == '原联系人' and items[0].is_primary
            assert all(not row.is_primary and row.source == '定制询价' for row in items[1:])
    finally:
        engine.dispose()
