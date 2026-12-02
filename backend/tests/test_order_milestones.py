"""跟单里程碑（order/milestones.py）纯函数测试：倒推计划与状态判定。"""

import asyncio
from datetime import UTC, date, datetime

from app.modules.order.milestones import (
    MILESTONE_NODES,
    STATUS_DONE,
    STATUS_OVERDUE,
    STATUS_PENDING,
    default_plan,
    node_status,
    set_scope,
)
from app.modules.order.model import OrderMilestone, SalesOrder

DELIVERY = date(2026, 10, 20)


class TestDefaultPlan:
    def test_six_leader_nodes(self):
        assert [key for key, _label, _offset in MILESTONE_NODES] == [
            "contract",
            "deposit",
            "pre_sample_sent",
            "pre_sample_confirmed",
            "first_shipment",
            "payment",
        ]

    def test_backward_from_delivery(self):
        plan = default_plan(DELIVERY)
        # 首批发货 = 交期当天
        assert plan["first_shipment"] == DELIVERY
        # 产前样确认 = 交期前 15 天
        assert plan["pre_sample_confirmed"] == date(2026, 10, 5)
        # 产前样发出早于产前样确认，签订合同最早
        assert plan["pre_sample_sent"] < plan["pre_sample_confirmed"]
        assert plan["contract"] < plan["deposit"] < plan["pre_sample_sent"]
        # 收款在交期之后（账期）
        assert plan["payment"] > DELIVERY

    def test_unknown_delivery_gives_empty_plan(self):
        plan = default_plan(None)
        assert all(v is None for v in plan.values())


class TestNodeStatus:
    def test_actual_set_is_done_even_if_late(self):
        assert node_status(date(2026, 10, 1), date(2026, 10, 9), date(2026, 10, 10)) == STATUS_DONE

    def test_past_planned_without_actual_is_overdue(self):
        assert node_status(date(2026, 10, 1), None, date(2026, 10, 10)) == STATUS_OVERDUE

    def test_planned_today_is_pending(self):
        assert node_status(date(2026, 10, 10), None, date(2026, 10, 10)) == STATUS_PENDING

    def test_future_is_pending(self):
        assert node_status(date(2026, 10, 20), None, date(2026, 10, 10)) == STATUS_PENDING

    def test_no_planned_no_actual_is_pending(self):
        assert node_status(None, None, date(2026, 10, 10)) == STATUS_PENDING

class _ScalarRows:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return self._rows


class _ScopeSession:
    def __init__(self, rows):
        self.rows = rows
        self.flushed = False

    async def execute(self, _stmt):
        return _ScalarRows(self.rows)

    async def flush(self):
        self.flushed = True


def test_set_scope_keeps_actual_and_skipped_nodes_and_clears_excluded_plan():
    order = SalesOrder(
        id=1, delivery_date=DELIVERY, delivery_kind='shipping', transit_days=0,
        plan_offsets={'contract': 10, 'payment': -20},
    )
    rows = [
        OrderMilestone(node='contract', planned_date=date(2026, 9, 20)),
        OrderMilestone(node='deposit', planned_date=date(2026, 9, 22),
                       actual_date=date(2026, 9, 21)),
        OrderMilestone(node='pre_sample_sent', planned_date=date(2026, 9, 25), skipped_at=datetime.now(UTC)),
        OrderMilestone(node='payment', planned_date=date(2026, 11, 1)),
    ]
    session = _ScopeSession(rows)
    nodes = asyncio.run(set_scope(
        session, order, ['contract', 'first_shipment'], operator_id=1,
    ))
    assert nodes == ['contract', 'deposit', 'pre_sample_sent', 'first_shipment']
    assert set(order.plan_offsets) == {'contract', 'deposit', 'pre_sample_sent', 'first_shipment'}
    assert order.plan_offsets['contract'] == 10
    assert order.plan_offsets['deposit'] == 28
    assert session.flushed
    # 已发生/已跳过的节点保留历史计划日；未选且未发生的节点清空计划日。
    assert rows[1].planned_date == date(2026, 9, 22)
    assert rows[2].planned_date == date(2026, 9, 25)
    assert rows[3].planned_date is None
