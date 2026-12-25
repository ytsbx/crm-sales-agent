"""线索中心：废弃文案统一为归档，默认首页隐藏已转客户和已归档线索。

归档沿用既有软删除语义（status=invalid + deleted_at 进回收站），不改变回收站恢复、
统计和审计动作码；这里验证列表入口和文案闭环。
"""
from datetime import UTC, datetime

import pytest
from starlette.requests import Request

from app.core.audit import AuditLog
from app.core.errors import AppError
from app.modules.lead.model import Lead
from app.modules.lead.router import discard_lead, list_leads
from app.modules.lead.schema import LeadDiscard
from app.modules.lead.service import mark_discarded
from app.modules.user.model import User
from conftest import SyncSessionAsAsync, make_user


async def _list(session, user, status=None):
    return await list_leads(
        keyword=None,
        status=status,
        source=None,
        owner_id=None,
        mine=False,
        unassigned=False,
        page=1,
        page_size=20,
        user=user,
        session=session,
    )


@pytest.mark.anyio
async def test_lead_default_list_hides_converted_and_archived(db_session):
    active = Lead(name="跟进中线索", status="following")
    converted = Lead(
        name="已转客户线索", status="converted", converted_customer_id=9001
    )
    archived = Lead(name="已归档线索", status="following")
    deleted = Lead(
        name="普通删除线索", status="following", deleted_at=datetime.now(UTC)
    )
    db_session.add_all([active, converted, archived, deleted])
    db_session.flush()
    mark_discarded(archived, reason="重复线索")
    db_session.commit()

    session = SyncSessionAsAsync(db_session)
    user = make_user(
        101,
        permissions={"lead:view", "lead:assign"},
        data_scope="all",
    )

    default = await _list(session, user)
    assert [item["name"] for item in default["data"]["items"]] == ["跟进中线索"]

    # 主动筛选时仍可查看已转客户和已归档（归档需带出回收站里的软删记录）；
    # 普通删除且未归档的线索不会被「已归档」筛选误带出来。
    archived_result = await _list(session, user, status="invalid")
    assert [item["name"] for item in archived_result["data"]["items"]] == ["已归档线索"]
    assert archived_result["data"]["items"][0]["status_label"] == "已归档"

    converted_result = await _list(session, user, status="converted")
    assert [item["name"] for item in converted_result["data"]["items"]] == ["已转客户线索"]


@pytest.mark.anyio
async def test_archive_action_reports_archive_wording_and_keeps_recycle_semantics(db_session):
    AuditLog.__table__.create(db_session.get_bind(), checkfirst=True)
    user = make_user(101, permissions={"lead:assign"})
    db_session.add(
        User(id=user.id, username="lead-archive", name="线索经办人", password_hash="test")
    )
    lead = Lead(name="待归档线索", status="following")
    converted = Lead(name="已转化线索", status="converted")
    db_session.add_all([lead, converted])
    db_session.commit()

    session = SyncSessionAsAsync(db_session)
    request = Request({"type": "http", "headers": []})

    result = await discard_lead(
        lead.id,
        LeadDiscard(reason="重复线索"),
        request,
        user,
        session,
    )
    assert result["message"] == "线索已归档"
    assert lead.status == "invalid"
    assert lead.deleted_at is not None

    with pytest.raises(AppError, match="不能归档"):
        await discard_lead(
            converted.id,
            LeadDiscard(reason="不再跟进"),
            request,
            user,
            session,
        )