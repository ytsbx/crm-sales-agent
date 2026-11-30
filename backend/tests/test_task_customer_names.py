"""任务名称补全必须遵循客户查看权限、数据范围及软删除边界。"""
from datetime import UTC, datetime

import pytest
from sqlalchemy.orm import Session

from conftest import SyncSessionAsAsync, make_engine, make_user
from app.modules.customer.model import Customer
from app.modules.task.model import Task
from app.modules.task.router import list_tasks


@pytest.mark.anyio
@pytest.mark.parametrize("scope,quote_expected,order_expected", [
    ("self", None, None),
    ("all", "BJ-DOC-5", "SO-DOC-6"),
])
async def test_list_task_doc_numbers_respect_data_scope(scope, quote_expected, order_expected):
    """B22-05：任务能看，不代表它引用的报价/订单编号能给。"""
    from app.modules.order.model import SalesOrder
    from app.modules.quote.model import Quote

    engine = make_engine()
    Task.__table__.create(engine)
    try:
        with Session(engine) as raw:
            raw.add(Customer(id=2, name='范围客户', owner_id=1))
            raw.add(Quote(id=5, quote_no='BJ-DOC-5', customer_id=2, owner_id=2))
            raw.add(SalesOrder(id=6, order_no='SO-DOC-6', customer_id=2, owner_id=2))
            raw.add(Task(id=1, title='跟单', owner_id=1, quote_id=5, order_id=6))
            raw.commit()
            result = await list_tasks(
                status=None, owner_id=None, mine=False, overdue=False,
                opportunity_id=None, customer_id=None, page=1, page_size=20,
                user=make_user(1, permissions=['quote:view', 'order:view'], data_scope=scope),
                session=SyncSessionAsAsync(raw),
            )
            item = result['data']['items'][0]
            assert item['quote_no'] == quote_expected
            assert item['order_no'] == order_expected
    finally:
        engine.dispose()


@pytest.mark.anyio
async def test_batch_complete_only_marks_changed_tasks_for_review():
    from starlette.requests import Request

    from app.core.audit import AuditLog
    from app.modules.task.router import batch_complete_tasks
    from app.modules.task.schema import TaskBatchComplete

    engine = make_engine()
    Task.__table__.create(engine)
    AuditLog.__table__.create(engine)
    seen = datetime(2026, 11, 28, 10, tzinfo=UTC)
    changed = seen.replace(minute=1)
    try:
        with Session(engine) as raw:
            raw.add_all([
                Task(id=1, title='可完成', owner_id=1, updated_at=seen),
                Task(id=2, title='刚更新', owner_id=1, updated_at=changed),
                Task(id=3, title='已取消', owner_id=1, status='cancelled', updated_at=seen),
                Task(id=4, title='已转出范围', owner_id=2, updated_at=seen),
                Task(id=5, title='合同回签', owner_id=1, task_type='contract_signed_upload', updated_at=seen),
            ])
            raw.commit()
            ids = [1, 2, 3, 4, 5, 6]
            request = Request({'type': 'http', 'headers': []})
            user = make_user(1, permissions=('task:manage',), data_scope='self')
            session = SyncSessionAsAsync(raw)
            result = await batch_complete_tasks(
                TaskBatchComplete(task_ids=ids, expected_versions=dict.fromkeys(ids, seen)),
                request, user, session,
            )
            assert result['data']['completed'] == [1]
            skipped = {row['task_id']: row for row in result['data']['skipped']}
            assert set(skipped) == {2, 3, 4, 5, 6}
            assert [task_id for task_id, row in skipped.items() if row.get('retryable')] == [2]
            assert raw.get(Task, 2).status == 'pending'
            retry = await batch_complete_tasks(
                TaskBatchComplete(task_ids=[2], expected_versions={2: changed}),
                request, user, session,
            )
            assert retry['data'] == {'completed': [2], 'skipped': []}
    finally:
        engine.dispose()

@pytest.mark.anyio
@pytest.mark.parametrize('permissions,scope,owner,deleted,expected', [
    (['customer:view'], 'self', 1, False, '名称测试客户'),
    (['customer:view'], 'self', 2, False, None),
    (['customer:view'], 'self', None, False, '名称测试客户'),
    (['customer:view'], 'all', 2, False, '名称测试客户'),
    (['customer:view'], 'all', 1, True, None),
    ([], 'all', 1, False, None),
])
async def test_list_task_customer_name_scope(permissions, scope, owner, deleted, expected):
    engine = make_engine()
    Task.__table__.create(engine)
    try:
        with Session(engine) as raw:
            raw.add(Customer(id=2, name='名称测试客户', owner_id=owner,
                             pool_status='public' if owner is None else 'private',
                             deleted_at=datetime.now(UTC) if deleted else None))
            raw.flush()
            if owner is not None:
                from tests.conftest import follow_customer

                follow_customer(raw, 2, owner)
            raw.add(Task(id=1, title='敲定订单', owner_id=1, customer_id=2))
            raw.commit()
            result = await list_tasks(
                status=None, owner_id=None, mine=False, overdue=False,
                opportunity_id=None, customer_id=None, page=1, page_size=20,
                user=make_user(1, permissions=permissions, data_scope=scope),
                session=SyncSessionAsAsync(raw),
            )
            item = result['data']['items'][0]
            assert item['customer_name'] == expected
            assert item['customer_id'] == 2
            # 客户已删除时单独标记，前端显示「客户已删除」，不写成「不可查看」
            assert item['customer_deleted'] is (deleted and scope == 'all' and 'customer:view' in permissions)
    finally:
        engine.dispose()


@pytest.mark.anyio
async def test_cancel_task_audit_keeps_due_date():
    """B22-09：取消待办的审计要能回答"原本该哪天做"。"""
    from starlette.requests import Request

    from app.core.audit import AuditLog
    from app.modules.task import router as task_router

    engine = make_engine()
    Task.__table__.create(engine)
    AuditLog.__table__.create(engine)
    try:
        with Session(engine) as raw:
            raw.add(Task(id=1, title='跟进客户', owner_id=1,
                         due_at=datetime(2026, 12, 1, tzinfo=UTC)))
            raw.commit()
            await task_router.cancel_task(
                1, Request({'type': 'http', 'headers': []}),
                user=make_user(1, permissions=('task:manage',), data_scope='all'),
                session=SyncSessionAsAsync(raw),
            )
            audit = raw.query(AuditLog).filter_by(action='cancel', business_id=1).one()
            assert audit.before_data['status'] == 'pending'
            assert audit.before_data['due_at'].startswith('2026-12-01')
            assert audit.before_data['title'] == '跟进客户'
    finally:
        engine.dispose()
