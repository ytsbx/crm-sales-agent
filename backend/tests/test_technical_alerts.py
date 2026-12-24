from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.core.base import Base
from app.modules.analytics.model import SalesPerformanceSnapshot
from app.modules.analytics.performance_snapshot import report_refresh
from app.modules.notification.model import Notification
from app.modules.notification.service import notify_roles
from app.modules.settings.model import SystemSetting
from app.modules.user.model import Role, User, user_roles
from conftest import SyncSessionAsAsync, _register_sqlite_bigint_as_integer

NOW = datetime(2026, 12, 23, 10, tzinfo=ZoneInfo("Asia/Shanghai"))


@pytest.fixture
def admins():
    _register_sqlite_bigint_as_integer()
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine, tables=[User.__table__, Role.__table__, user_roles,
        SystemSetting.__table__, Notification.__table__, SalesPerformanceSnapshot.__table__])
    with Session(engine) as db:
        db.add(Role(id=1, code="admin", name="管理员", status="active"))
        for uid, login in [(5, "liutao"), (6, "other")]:
            db.add(User(id=uid, username=login, name="刘涛", password_hash="x", status="active"))
            db.execute(user_roles.insert().values(user_id=uid, role_id=1))
        db.commit()
        yield db, SyncSessionAsAsync(db)
    engine.dispose()


@pytest.mark.anyio
async def test_technical_recipient_without_business_changes(admins):
    db, session = admins
    async def send(kind):
        return await notify_roles(session, role_codes=["admin"], type_=kind, title="测试")
    assert await send("system_alert") == 1
    assert db.scalar(select(Notification.user_id)) == 5
    assert await send("followup") == 2
    assert await send("system") == 2
    db.get(User, 5).status = "inactive"
    assert await send("system_alert") == 0
    db.get(User, 5).status = "active"
    db.get(User, 5).username = "renamed"
    assert await send("system_alert") == 0
    db.get(User, 5).username = "liutao"
    db.execute(user_roles.delete().where(user_roles.c.user_id == 5))
    assert await send("system_alert") == 0


@pytest.mark.anyio
async def test_failure_dedupe_and_recovery(admins):
    db, session = admins
    stored = SalesPerformanceSnapshot(id=1, verified_at=NOW, updated_at=NOW, payload=b"x")
    db.add(stored)
    for failures in (0, 1, 2, 0):
        await report_refresh(session, NOW, failures)
    assert db.query(Notification).count() == 0
    for failures in (1, 2, 3, 4, 0, 0):
        await report_refresh(session, NOW, failures)
    assert db.query(Notification).count() == 2
    for failures in (1, 2, 0):
        await report_refresh(session, NOW + timedelta(days=4), failures)
    assert db.execute(select(Notification.user_id, Notification.title).order_by(Notification.id)).all() == [
        (5, "业绩增量更新连续失败"), (5, "业绩统计已恢复"),
        (5, "业绩全量核对失败"), (5, "业绩统计已恢复")]


@pytest.mark.anyio
async def test_sync_failure_windows_by_cursor(admins):
    from app.modules.integration.model import ExternalSyncWatermark
    from app.modules.product.sync_alerts import report_sync
    db, session = admins
    ExternalSyncWatermark.__table__.create(db.get_bind(), checkfirst=True)
    for i in (1, 2):
        db.add(ExternalSyncWatermark(id=i, system_type="JST", shop_id=str(i), object_type="product_stock"))
    db.commit()

    async def finish(i, failed=True):
        cursor = db.get(ExternalSyncWatermark, i)
        cursor.status = "failed" if failed else "idle"
        await report_sync(session, cursor, f"仓库{i}")
        db.commit()
        db.expire_all()

    for i in (1, 2, 1, 2):
        await finish(i)
    await finish(2, False)
    assert not db.scalars(select(Notification)).all()
    await finish(1)
    await finish(1)
    await finish(2)
    await finish(1, False)
    await finish(1, False)
    for _ in range(3):
        await finish(1)
    assert [(n.user_id, n.business_id, n.title) for n in db.scalars(select(Notification).order_by(Notification.id))] == [
        (5, 1, "仓库1同步连续失败"), (5, 1, "仓库1同步已恢复"), (5, 1, "仓库1同步连续失败")]


@pytest.mark.anyio
async def test_catalog_pages_do_not_reset_outage(admins, monkeypatch):
    from contextlib import asynccontextmanager
    from app.modules.integration.model import ExternalSyncWatermark
    from app.modules.product import jst_sync

    db, session = admins
    ExternalSyncWatermark.__table__.create(db.get_bind(), checkfirst=True)
    monkeypatch.setattr(jst_sync.settings, "jst_product_initial_since", "2026-12-22 00:00:00")

    @asynccontextmanager
    async def sessions():
        yield session

    async def empty(*args, **kw):
        return {"created": 0, "updated": 0, "skipped": 0}

    monkeypatch.setattr(jst_sync, "apply_records", empty)
    for attempt in range(5):
        async def read(start, end, page):
            if page == attempt + 1 and attempt < 4:
                return {"records": [], "has_next": True}
            if attempt < 4:
                raise ValueError("模拟下一页失败")
            return {"records": [], "has_next": False}

        async def run():
            await jst_sync.run_sync(kind="bundle", sessions=sessions, reader=read, now=NOW)

        if attempt < 4:
            with pytest.raises(ValueError, match="模拟下一页失败"):
                await run()
        else:
            await run()
        assert len(db.scalars(select(Notification)).all()) == [0, 0, 1, 1, 2][attempt]
    assert db.scalar(select(ExternalSyncWatermark.retry_count)) == 0
