"""客户贡献与毛利调度和失败恢复。仅在内存 SQLite 写入任务状态。"""
import asyncio
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import select

from app.core import scheduler
from app.modules.integration.model import ExternalSyncWatermark
from app.modules.notification.model import Notification
from test_technical_alerts import admins


@pytest.mark.parametrize("general,shipments", [(False, False), (True, False), (False, True), (True, True)])
@pytest.mark.parametrize("second", [15, 45])
def test_margin_schedule(monkeypatch, general, shipments, second):
    now = datetime(2026, 12, 27, 0, 0, second, tzinfo=UTC)
    fake = Mock()
    monkeypatch.setattr(scheduler, "scheduler", fake)
    monkeypatch.setattr(scheduler, "datetime", Mock(now=Mock(return_value=now)))
    monkeypatch.setattr(scheduler.settings, "scheduler_enabled", general)
    monkeypatch.setattr(scheduler.settings, "jst_shipment_sync_enabled", shipments)
    scheduler.start_scheduler()
    jobs = [c for c in fake.add_job.call_args_list if c.kwargs["id"] == "customer_margin_refresh"]
    if not (general and shipments):
        assert not jobs
        return
    from app.modules.analytics.margin_job import run

    job, = jobs
    assert job.args == (run, "cron")
    assert job.kwargs["max_instances"] == 1 and job.kwargs["coalesce"] is True
    assert "next_run_time" not in job.kwargs
    sales, = [c for c in fake.add_job.call_args_list if c.kwargs["id"] == "customer_sales_refresh"]
    assert job.kwargs["second"] == sales.kwargs["second"] != now.second
    trigger = CronTrigger(minute=job.kwargs["minute"], second=job.kwargs["second"], timezone=UTC)
    day = now.replace(second=0)
    fire = trigger.get_next_fire_time(None, day)
    for n in range(97):
        assert fire == day + timedelta(minutes=6 + n * 15, seconds=job.kwargs["second"])
        fire = trigger.get_next_fire_time(fire, fire)


@pytest.mark.anyio
async def test_margin_failure_skip_recovery(admins, monkeypatch):
    from app.modules.analytics.margin_job import run

    db, session = admins
    ExternalSyncWatermark.__table__.create(db.get_bind())
    sales = ExternalSyncWatermark(system_type="CRM", shop_id="*", object_type="customer_sales",
                                  status="failed", retry_count=2)
    db.add(sales)
    db.commit()

    @asynccontextmanager
    async def sessions():
        yield session

    error = ValueError("PRIVATE")
    outcomes = [asyncio.CancelledError(), None, error, 0, error, error, None, error, error, None, 0, 12]
    refresh = AsyncMock(side_effect=outcomes)
    monkeypatch.setitem(sys.modules, "app.modules.analytics.margin_store", SimpleNamespace(refresh=refresh))
    with pytest.raises(asyncio.CancelledError):
        await run(sessions=sessions)
    await run(sessions=sessions)
    assert db.query(ExternalSyncWatermark).count() == 1

    for retries, notifications in [(1, 0), (0, 0), (1, 0), (2, 0), (2, 0), (3, 1),
                                   (4, 1), (4, 1), (0, 2), (0, 2)]:
        await run(sessions=sessions)
        db.expire_all()
        cursor = db.query(ExternalSyncWatermark).filter_by(
            system_type="CRM", shop_id="*", object_type="customer_margin").one()
        assert cursor.retry_count == retries
        assert cursor.status == ("failed" if retries else "idle")
        assert cursor.last_started_at <= cursor.last_finished_at
        assert bool(cursor.last_error) == bool(retries)
        assert "PRIVATE" not in (cursor.last_error or "")
        assert db.query(Notification).count() == notifications
    assert sales.retry_count == 2 and sales.status == "failed"
    alerts = db.scalars(select(Notification).order_by(Notification.id)).all()
    assert [row.title for row in alerts] == ["客户贡献与毛利同步连续失败", "客户贡献与毛利同步已恢复"]
    assert all(row.user_id == 5 and row.type == "system_alert" and row.business_type == "customer_margin_sync"
               and "PRIVATE" not in row.content for row in alerts)
