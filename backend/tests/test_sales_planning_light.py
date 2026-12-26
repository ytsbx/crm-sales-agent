"""任务列表个人目标和周计划人员：独立 SQLite，逐项对照原月度目标。"""
from datetime import date

import pytest
from sqlalchemy import event

from app.core.errors import AppError
from app.modules.analytics import jst_goals as goals, performance_snapshot, planning, planning_router
from app.modules.order.jst_after_sales import import_after_sales
from app.modules.order.jst_order_store import JstOrder
from app.modules.shipment import service as shipments
from app.modules.user.model import User
from test_sales_planning import NOW, WEEK, bench, goal, shipment  # noqa: F401


async def _check_person(session, actor, period):
    full = await goals.overview(session, actor, period, include_details=False)
    expected = next(r for r in full["rows"] if r["user_id"] == actor.id)
    response = await planning_router.my_goal(period=period, user=actor, session=session)
    assert response["data"] == expected
    return expected


@pytest.mark.anyio
async def test_week_context_matches_active_people_without_month_or_order_reads(bench):
    db, session, users = bench
    db.get(User, 4).status = "disabled"
    db.commit()
    for actor in (users[1], users[2], users[3]):
        full = await goals.overview(session, actor, "2026-12", include_details=False)
        queries = []

        def observe(conn, cursor, statement, params, context, many):
            queries.append(statement)

        engine = session.get_bind()
        event.listen(engine, "before_cursor_execute", observe)
        try:
            old = await planning_router.weeks(WEEK, actor, session)
            new = await planning_router.weeks(WEEK, actor, session, with_people=True)
        finally:
            event.remove(engine, "before_cursor_execute", observe)
        assert old["data"] == []
        assert new["data"] == {"plans": [], "people": full["people"], "can_manage": full["can_manage"]}
        assert all(p["id"] != 4 for p in new["data"]["people"])
        assert not any(table in q.lower() for table in ("jst_shipments", "jst_orders", "sales_targets") for q in queries)
    users[2].permissions.remove("customer:view")
    with pytest.raises(AppError):
        await planning.get_week(session, users[2], WEEK, with_people=True)


@pytest.mark.anyio
async def test_person_goal_preserves_scope_dates_unassigned_and_current_ownership(bench):
    db, session, users = bench
    await goal(bench)
    shipment(db, 1, owner=1, created="2026/12/02", amount="77.33")
    shipment(db, 2, owner=2, created="2026-12-01 00:00:00", amount="56.78")
    shipment(db, 3, owner=3, created="2026-11-31 23:59:59")
    shipment(db, 4, owner=4, currency="USD")
    shipment(db, 5, owner=4, amount=None)
    shipment(db, 6, owner=None, supply=True)
    shipment(db, 7, owner=None, status="Cancelled")
    shipment(db, 8, owner=None, created="2026-11-30 23:59:59")
    db.commit()
    for actor in users.values():
        assert not (await _check_person(session, actor, "2026-12"))["attribution_pending"]
    for actor in (users[2], users[3]):
        with pytest.raises(AppError):
            await goals.person_goal(session, actor, "2026-12", 4)
    pending = shipment(db, 9, owner=None, created=None, amount="1.23")
    db.commit()
    for actor in users.values():
        row = await _check_person(session, actor, "2026-12")
        assert row["attribution_pending"] and row["achievement"] is None
    pending.sales_owner_id = 2
    pending.raw = {"created": "2026-12-02 10:00:00"}
    db.commit()
    own = await _check_person(session, users[2], "2026-12")
    assert own["known_amount"] == "58.01" and own["complete"]
    pending.sales_owner_id = 4
    db.commit()
    assert (await _check_person(session, users[2], "2026-12"))["known_amount"] == "56.78"


@pytest.mark.anyio
async def test_new_split_batch_with_different_owner_reprices_visible_root_only(bench, monkeypatch):
    db, session, users = bench
    for oid in (101, 102, 103, 104):
        db.add(JstOrder(order_id=oid, ordered_at=NOW, synced_at=NOW, payload={"original_order_id": 100}))
    db.add(JstOrder(order_id=100, ordered_at=NOW, synced_at=NOW, payload={"amount": "250.75"}))
    shipment(db, 11, owner=3, oid=101, created="2026-12-09 10:00:00")
    db.commit()
    cached = await performance_snapshot.build(session, NOW)
    shipment(db, 12, owner=2, oid=102, created="2026-12-08 10:00:00")
    shipment(db, 13, owner=4, oid=103, created="2026-12-10 10:00:00")
    shipment(db, 14, owner=None, oid=104, supply=True)
    shipment(db, 15, owner=2, oid=200)
    shipment(db, 16, owner=None, oid=300)
    db.commit()
    monkeypatch.setattr(performance_snapshot, "_current", cached)
    original = shipments._board_amounts
    seen = []

    async def observe(session, rows):
        seen.extend(r.io_id for r in rows)
        return await original(session, rows)

    monkeypatch.setattr(shipments, "_board_amounts", observe)
    for actor, expected in ((users[3], [11, 12]), (users[1], [11, 12, 13, 14])):
        full = await goals.overview(session, actor, "2026-12")
        seen.clear()
        row = await goals.person_goal(session, actor, "2026-12", 3)
        assert sorted(seen) == expected
        assert row == next(r for r in full["rows"] if r["user_id"] == 3)
        assert row["known_amount"] == "0.00" and row["missing_amount_count"] == 0
    seen.clear()
    assert (await goals.person_goal(session, users[1], "2026-12", 1))["shipment_count"] == 0
    assert not seen


@pytest.mark.anyio
async def test_person_and_cross_month_plan_follow_refunds_and_reversal(bench):
    db, session, users = bench
    await goal(bench, period="2026-12")
    await goal(bench, period="2027-01")
    shipment(db, 20, owner=2, oid=501, status="Confirmed", created="2026-12-31 23:59:59", amount="301.23")
    shipment(db, 21, owner=2, oid=502, created="2027-01-01 00:00:00", amount="400")
    db.commit()
    for status, expected in (("Confirmed", "291.22"), ("Cancelled", "301.23")):
        await import_after_sales(session, [dict(order_id="501", case_id="420", status=status,
            type="仅退款", refund_amount="10.01", modified_at="2027-01-02 12:00:00" if status == "Confirmed"
            else "2027-01-03 12:00:00")], captured_at=NOW)
        db.commit()
        snapshot = await planning._target_snapshot(session, users[3], 2, date(2026, 12, 28))
        for period, total in (("2026-12", expected), ("2027-01", "400.00")):
            row = await _check_person(session, users[2], period)
            assert snapshot[period]["known_amount"] == row["known_amount"] == total
