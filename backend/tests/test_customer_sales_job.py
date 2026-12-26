"""客户销售汇总调度和技术提醒。只用内存数据库，不读取实际出库。"""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, UTC
from unittest.mock import AsyncMock, Mock

import pytest
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import select

from app.core import scheduler
from app.modules.integration.model import ExternalSyncWatermark
from app.modules.notification.model import Notification
from app.modules.user.model import User
from test_technical_alerts import admins


@pytest.mark.parametrize("general,shipments", [(False, False), (True, False), (False, True), (True, True)])
@pytest.mark.parametrize("second", [15, 45])
def test_schedule_staggered_after_start(monkeypatch, general, shipments, second):
    now = datetime(2026, 12, 26, 9, 0, second, tzinfo=UTC)
    fake = Mock()
    monkeypatch.setattr(scheduler, "scheduler", fake)
    monkeypatch.setattr(scheduler, "datetime", Mock(now=Mock(return_value=now)))
    monkeypatch.setattr(scheduler.settings, "scheduler_enabled", general)
    monkeypatch.setattr(scheduler.settings, "jst_shipment_sync_enabled", shipments)
    scheduler.start_scheduler()
    jobs = [call for call in fake.add_job.call_args_list if call.kwargs["id"] == "customer_sales_refresh"]
    if not general or not shipments:
        assert not jobs
        return
    job, = jobs
    assert job.args[1] == "cron"
    trigger = CronTrigger(minute=job.kwargs["minute"], second=job.kwargs["second"], timezone=UTC)
    day = now.replace(hour=0, minute=0, second=0)
    fire = trigger.get_next_fire_time(None, day)
    for n in range(96):
        assert fire == day + timedelta(minutes=3 + n * 15, seconds=job.kwargs["second"])
        fire = trigger.get_next_fire_time(fire, fire)
    assert fire.date() == (day + timedelta(days=1)).date()
    delta, = [c for c in fake.add_job.call_args_list if c.kwargs["id"] == "jst_shipment_delta"]
    assert delta.kwargs["minute"] == "2-59/5" and delta.kwargs["second"] == 0
    assert job.kwargs["second"] not in (now.second, 0)
    assert (job.kwargs["second"] - now.second) % 60 >= 15
    assert job.kwargs["max_instances"] == 1 and job.kwargs["coalesce"] is True
    assert "next_run_time" not in job.kwargs


@pytest.fixture
def job_db(admins):
    db, session = admins
    ExternalSyncWatermark.__table__.create(db.get_bind())

    @asynccontextmanager
    async def sessions():
        yield session

    return db, sessions


@pytest.mark.anyio
async def test_failure_skip_recovery_and_retry(job_db, monkeypatch):
    from app.modules.analytics.customer_sales_job import run

    db, sessions = job_db
    failure = ValueError("RAW_EXCEPTION")
    # 跳过不计成功或失败；无变化的成功核对也能结束故障。
    outcomes = [None, failure, failure, 0, failure, None, failure, failure, failure, None, 0, 12,
                failure, failure, failure, 4]
    monkeypatch.setattr("app.modules.analytics.customer_sales_store.refresh", AsyncMock(side_effect=outcomes))
    for index, count in enumerate([0, 0, 0, 0, 0, 0, 0, 1, 1, 1, 2, 2, 2, 2, 3, 4]):
        await run(sessions=sessions)
        db.expire_all()
        assert db.query(Notification).count() == count, index
        if index == 0:
            assert db.query(ExternalSyncWatermark).count() == 0
    alerts = db.scalars(select(Notification).order_by(Notification.id)).all()
    assert [(row.user_id, row.title) for row in alerts] == [
        (5, "客户销售汇总同步连续失败"), (5, "客户销售汇总同步已恢复"),
    ] * 2
    assert all(row.type == "system_alert" and row.business_type == "customer_sales_sync" for row in alerts)
    assert all("RAW_EXCEPTION" not in row.content and "日志" not in row.content for row in alerts)
    cursor = db.scalars(select(ExternalSyncWatermark)).one()
    assert cursor.status == "idle" and cursor.retry_count == 0 and cursor.last_error is None


@pytest.mark.anyio
async def test_no_fallback_recipient_or_false_alert_on_shutdown(job_db, monkeypatch):
    from app.modules.analytics.customer_sales_job import run

    db, sessions = job_db
    db.get(User, 5).status = "inactive"
    db.commit()
    outcomes = [asyncio.CancelledError(), *[RuntimeError("PRIVATE") for _ in range(3)]]
    monkeypatch.setattr("app.modules.analytics.customer_sales_store.refresh", AsyncMock(side_effect=outcomes))
    with pytest.raises(asyncio.CancelledError):
        await run(sessions=sessions)
    assert not db.query(ExternalSyncWatermark).count()
    for _ in range(3):
        await run(sessions=sessions)
    cursor = db.scalars(select(ExternalSyncWatermark)).one()
    assert cursor.retry_count == 3 and "PRIVATE" not in cursor.last_error
    assert not db.query(Notification).count()
