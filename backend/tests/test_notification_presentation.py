from unittest.mock import AsyncMock

import pytest

from app.modules.notification.model import Notification
from app.modules.notification.router import serialize
from app.modules.notification.service import build_digest


@pytest.mark.parametrize("stage,impact", [
    ("出货台账同步", "业绩"),
    ("分销商档案同步", "分销商资料"),
    ("供销已付金额同步", "已付金额"),
])
def test_old_sync_failure_is_short_without_changing_history(stage, impact):
    raw = "原因：ValueError: 读取失败。补齐方式：cd /opt/crm && PYTHONPATH=. .venv/bin/python"
    row = Notification(title=f"{stage}失败（2026-12-24）", content=raw,
                       business_type="jst_shipment", type="system_alert")
    data = serialize(row)
    assert impact in data["content"] and "重新同步" in data["content"]
    assert all(s not in data["content"] for s in ("ValueError", "/opt", "python", "PYTHONPATH"))
    assert row.content == raw and not data["read"]


@pytest.mark.parametrize("kind,raw,title,impact", [
    ("询价", "版本 1→2。新模板里找不到 CRM 需要的字段：delivery_time、quote_scope", "询价表单已更新", "自动填入"),
    ("打样", "新增未映射字段：extra", "打样表单已更新", "提交前核对"),
    ("商品编码申请", "当前只支持版本 1，OA 版本 2，提交已暂停。", "商品编码申请提交已暂停", "恢复后再提交"),
])
def test_oa_template_summary_preserves_submission_pause(kind, raw, title, impact):
    row = Notification(title=f"OA {kind}模板字段已变更", content=raw,
                       business_type="oa_template", type="system")
    data = serialize(row)
    assert data["title"] == f"OA {title}" and impact in data["content"]
    assert all(s not in data["content"] for s in ("版本", "delivery_time", "quote_scope", "extra"))
    assert data["title"] in build_digest([row])[1]
    assert row.content == raw


def test_business_copy_not_filtered():
    row = Notification(title="报价已通过", content="SKU_123", type="approval", business_type="quote")
    assert serialize(row)["content"] == row.content


@pytest.mark.anyio
async def test_new_sync_failure_does_not_save_commands(monkeypatch):
    from app.modules.shipment import service as shipment
    from app.modules.notification import service
    session = AsyncMock()
    monkeypatch.setattr(shipment, "SessionLocal", lambda: session)
    send = AsyncMock(return_value=1)
    monkeypatch.setattr(service, "notify_roles", send)
    monkeypatch.setattr(service, "dispatch_pending", AsyncMock())
    assert await shipment.send_sync_failure_alert(ValueError("private trace")) == 1
    body = send.await_args.kwargs["content"]
    assert "业绩" in body and "private trace" not in body and "python" not in body


@pytest.mark.anyio
async def test_wecom_redispatch_matches_inbox(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from app.core import config, database
    from app.modules.notification.service import dispatch_pending
    from app.modules.wecom import client

    row = Notification(id=9, user_id=5, title="OA 询价模板字段已变更",
                       type="system", business_type="oa_template", wecom_status="pending",
                       content="新模板里找不到 CRM 需要的字段：delivery_time")
    user = SimpleNamespace(id=5, status="active", wecom_userid="mock-only")
    session = AsyncMock()
    results = [MagicMock(), MagicMock()]
    for result, item in zip(results, (row, user)):
        result.scalars.return_value.all.return_value = [item]
    session.execute.side_effect = results
    ctx = AsyncMock()
    ctx.__aenter__.return_value = session
    sender = AsyncMock()
    monkeypatch.setattr(database, "SessionLocal", lambda: ctx)
    monkeypatch.setattr(client, "get_client", lambda: sender)
    monkeypatch.setattr(config, "settings", SimpleNamespace(
        wecom_agent_id="mock", wecom_contact_ready=True, wecom_push_off=False))
    monkeypatch.setattr("app.modules.notification.service.retry_policy", AsyncMock(return_value={}))
    result = await dispatch_pending(session, only_ids={row.id})
    assert result["sent"] == 1
    data = serialize(row)
    sender.send_text_card.assert_awaited_once_with(
        to_user="mock-only", title=data["title"], description=data["content"])
