"""企微只读列表与导入预览对照。所有数据在独立内存库中创建。"""

from datetime import UTC, datetime

import pytest
from sqlalchemy import event

from app.modules.lead.model import Lead
from app.modules.user.model import User
from app.modules.wecom import lead_import, service
from app.modules.wecom.grouping import company_groups
from app.modules.wecom.model import WeComExternalContact, WeComFollowRelationship
from tests.test_wecom_auto_leads import contacts  # noqa: F401


@pytest.mark.anyio
async def test_review_matches_import_after_changes(contacts):
    db, session = contacts

    async def check():
        db.commit()
        summary, _, held = lead_import._plan(await lead_import._snapshot(session))
        ready, reasons, members = await lead_import.lead_review(session)
        assert ready == summary["import_leads"]
        assert reasons == held
        counts = (await service.readiness(session))["counts"]
        assert counts["hold_reasons"] == summary["held_reasons"]
        assert counts["unbound_contacts"] == len(held)
        return reasons, members

    rels = db.query(WeComFollowRelationship).filter_by(external_contact_id=1)
    first = rels.filter_by(wecom_userid="W1").one()
    later = rels.filter_by(wecom_userid="W2").one()
    first.remark, later.remark = "甲" * 65, "乙"
    # 两人同时添加，以关系编号判定，不能使用后一位的备注。
    assert (await check())[0][1] == lead_import.HOLD_NAME
    first.add_time = datetime(2025, 2, 1, tzinfo=UTC)
    later.add_time = datetime(2025, 1, 1, tzinfo=UTC)
    assert 1 not in (await check())[0]
    db.get(User, 2).status = "inactive"
    assert (await check())[0][1] == lead_import.HOLD_NAME
    # 重复绑定无法确定添加人，两位员工都受影响。
    db.get(User, 3).wecom_userid = "W1"
    assert (await check())[1] == {"W1": {1, 4, 6}, "W2": {1}, "W3": {2}}
    first.status = "deleted"
    db.get(User, 3).wecom_userid = "W3"
    db.add(Lead(name="已有线索", external_userid="X6", status="invalid"))
    db.get(WeComExternalContact, 3).crm_customer_id = 101
    assert (await check())[0] == {1: lead_import.HOLD_UNMAPPED, 4: lead_import.HOLD_NAME}
    db.get(User, 2).status = "active"
    first.status = "active"
    later.status = "deleted"
    first.remark = "　" + "甲" * 64 + "\n"
    assert (await check())[0] == {4: lead_import.HOLD_NAME}


@pytest.mark.anyio
async def test_large_review_reads_only_current_page(contacts):
    db, session = contacts
    db.bulk_insert_mappings(Lead, [
        dict(name="已有线索", external_userid=f"existing{i}") for i in range(500)
    ])
    db.bulk_insert_mappings(WeComExternalContact, [
        dict(id=i, external_userid=f"new{i}", name=f"好友{i}", normalize_status="pending",
             raw_data={"corp_full_name": "测试公司"} if i == 100 else {"bio": "x" * 1024})
        for i in range(100, 600)
    ])
    db.commit()
    statements, loaded = [], []
    event.listen(db.get_bind(), "before_cursor_execute", lambda *args: statements.append(args[2]))
    event.listen(db, "loaded_as_persistent", lambda _, obj: loaded.append(type(obj)))
    counts = (await service.readiness(session))["counts"]
    assert counts["unbound_contacts"] == 503 and counts["importable_contacts"] == 2
    assert len(statements) == 2 and not loaded
    assert (await service.unmatched_user_impacts(session))["blocked_contacts"] == 1
    assert len(statements) == 4 and not loaded
    options = dict(keyword=None, page_size=20, exceptions_only=True)
    groups, total = await company_groups(session, **options, page=1, hold_reason=None)
    assert total == 1 and groups[0]["contacts"][0]["id"] == 100
    assert not loaded
    for page in (1, 24):
        statements.clear()
        loaded.clear()
        rows, total = await service.unbound_contacts(session, **options, page=page)
        assert total == 503 and len(rows) == 20 and rows[0]["id"] == 599 - 20 * (page - 1)
        assert loaded.count(WeComExternalContact) == 20
        assert Lead not in loaded and len(statements) <= 6
    rows, total = await service.unbound_contacts(
        session, **{**options, "keyword": "测试公司"}, page=1, hold_reason=lead_import.HOLD_NO_FOLLOWER,
    )
    assert total == 1 and rows[0]["id"] == 100
