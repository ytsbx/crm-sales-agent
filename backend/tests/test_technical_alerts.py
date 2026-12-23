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
