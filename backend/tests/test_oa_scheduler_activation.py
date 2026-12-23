"""只启用 OA 同步时，不顺带启动回收、跟单、通知等其它任务。"""
from unittest.mock import Mock

import pytest

from app.core import scheduler as module


@pytest.mark.parametrize('general,oa,expected',[
    (False,False,set()),
    (False,True,{'oa_sync','oa_template_watch'}),
    (True,False,{'auto_task_rules','notification_retry','notification_digest','lead_follower_deleted_friend','oa_sync','oa_template_watch'}),
    (True,True,{'auto_task_rules','notification_retry','notification_digest','lead_follower_deleted_friend','oa_sync','oa_template_watch'}),
])
def test_only_requested_jobs_are_started(monkeypatch,general,oa,expected):
    fake=Mock()
    monkeypatch.setattr(module,'scheduler',fake)
    monkeypatch.setattr(module.settings,'scheduler_enabled',general)
    monkeypatch.setattr(module.settings,'scheduler_oa_sync_enabled',oa)
    monkeypatch.setattr(module.settings,'wecom_callback_token','')
    module.start_scheduler()
    ids=[call.kwargs['id'] for call in fake.add_job.call_args_list]
    if general:
        expected = expected | {"sales_week_plan_drafts", "wecom_auto_leads"}
    assert 'public_pool_recycle' not in ids
    assert set(ids)==expected
    assert len(ids)==len(set(ids))
    assert fake.start.call_count==bool(expected)
    if expected:
        call=next(call for call in fake.add_job.call_args_list if call.kwargs['id']=='oa_sync')
        assert call.kwargs['minutes']==module.settings.scheduler_oa_sync_minutes
        assert call.kwargs['max_instances']==1


def test_jst_catalog_and_stock_use_separate_intervals(monkeypatch):
    fake = Mock()
    monkeypatch.setattr(module, 'scheduler', fake)
    settings = module.settings
    monkeypatch.setattr(settings, 'scheduler_enabled', False)
    monkeypatch.setattr(settings, 'scheduler_oa_sync_enabled', False)
    monkeypatch.setattr(settings, 'wecom_callback_token', '')
    monkeypatch.setattr(settings, 'jst_product_sync_enabled', True)
    monkeypatch.setattr(settings, 'jst_product_sync_minutes', 5)
    monkeypatch.setattr(settings, 'jst_product_catalog_sync_minutes', 1)
    module.start_scheduler()
    jobs = {call.kwargs['id']: call.kwargs for call in fake.add_job.call_args_list}
    assert jobs['jst_stock_sync']['minutes'] == 5
    assert jobs['jst_product_sync']['minutes'] == 1
    assert jobs['jst_product_sync']['max_instances'] == 1
    fake.start.assert_called_once()


def test_wecom_events_can_run_without_general_scheduler(monkeypatch):
    fake = Mock()
    monkeypatch.setattr(module, 'scheduler', fake)
    settings = module.settings
    monkeypatch.setattr(settings, 'scheduler_enabled', False)
    monkeypatch.setattr(settings, 'scheduler_oa_sync_enabled', False)
    monkeypatch.setattr(settings, 'wecom_corp_id', 'test-corp')
    monkeypatch.setattr(settings, 'wecom_callback_token', 'test-token')
    monkeypatch.setattr(settings, 'wecom_callback_aes_key', 'test-aes-key')
    monkeypatch.setattr(settings, 'wecom_external_contact_secret', 'test-contact-secret')
    module.start_scheduler()
    fake.add_job.assert_called_once()
    assert fake.add_job.call_args.kwargs['id'] == 'wecom_contact_events'
    assert fake.add_job.call_args.kwargs['minutes'] == 1
    fake.start.assert_called_once()


@pytest.mark.parametrize('push_off,login_off',[(False,True),(True,False),(False,False)])
def test_directory_available_for_approval_or_login(monkeypatch,push_off,login_off):
    from app.modules.dingtalk.client import DingTalkClient
    monkeypatch.setattr(module.settings,'dingtalk_push_off',push_off)
    monkeypatch.setattr(module.settings,'dingtalk_login_off',login_off)
    monkeypatch.setattr(module.settings,'dingtalk_app_key','test-key')
    monkeypatch.setattr(module.settings,'dingtalk_app_secret','test-secret')
    client=DingTalkClient()
    client._require_directory()
    if login_off:
        from app.modules.dingtalk.client import DingTalkDisabled
        with pytest.raises(DingTalkDisabled):client._require_login()


def test_jst_order_read_sync_can_run_without_general_scheduler(monkeypatch):
    fake = Mock()
    monkeypatch.setattr(module, 'scheduler', fake)
    for field in (
        'scheduler_enabled', 'scheduler_oa_sync_enabled', 'jst_product_sync_enabled',
        'jst_shipment_sync_enabled',
    ):
        monkeypatch.setattr(module.settings, field, False)
    monkeypatch.setattr(module.settings, 'wecom_callback_token', '')
    monkeypatch.setattr(module.settings, 'jst_order_sync_enabled', True)

    module.start_scheduler()

    fake.add_job.assert_called_once()
    assert fake.add_job.call_args.kwargs['id'] == 'jst_order_sync'
    fake.start.assert_called_once()


def test_distribution_daily_after_shipments_without_startup_run(monkeypatch):
    fake = Mock()
    monkeypatch.setattr(module, 'scheduler', fake)
    monkeypatch.setattr(module.settings, 'jst_shipment_sync_enabled', True)
    monkeypatch.setattr(module.settings, 'jst_shipment_sync_hour', 6)
    module.start_scheduler()
    jobs = fake.add_job.call_args_list
    rollup, = [job for job in jobs if job.kwargs['id'] == 'jst_distribution_rollup']
    assert rollup.args[1] == 'cron'
    assert (rollup.kwargs['hour'], rollup.kwargs['minute']) == (7, 0)
    assert 'next_run_time' not in rollup.kwargs
    delta, = [job for job in jobs if job.kwargs['id'] == 'jst_shipment_delta']
    assert delta.kwargs['minute'] == '2-59/5'
