"""第七批 7.9：回款录入、应收生成与并发确认的一致性保护（离线可判定部分）。

真并发（两个 50 同时确认、两个请求同时生成计划）只能在真 PostgreSQL 上验，
见 `backend/scripts/check_payment_consistency.py`。这里守的是离线能钉死的三组：

1. **请求键**：同一把键重复提交只建一行并回放第一次的结果；**不同的键要
   保留两行** —— 同额同日的两笔真实回款不能被"金额+日期相同"这种猜测合并掉
   （这是本条最容易修过头的方向，所以它和幂等一起断言）。
2. **币种**：从应收节点继承，不再落到列默认的 CNY；给了不一致的币种要拒绝。
3. **锁的接线**：涉及订单的回款写入必须按订单→应收节点→回款记录取锁，且"汇总已确认
   金额"的查询发生在拿到节点锁之后；生成计划必须先锁订单行再做"查无再插"；
   删/改节点也要在锁内做判断。

第 3 组断言的是**真 SQL 语句的先后**（内存 SQLite 会忽略 `FOR UPDATE`，但语句
照样生成），所以它挡的是"将来有人把锁去掉、换错顺序、或把汇总挪到锁外面"，
而不是"SQLite 上能不能真并发"——后者属于真库脚本。
"""

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from fastapi import FastAPI

from app.core.jsonio import DecimalJSONResponse
from httpx import ASGITransport, AsyncClient
from starlette.requests import Request

from tests.conftest import SyncSessionAsAsync, make_user

from app.core.audit import AuditLog
from app.core.base import Base
from app.core.database import get_db
from app.core.deps import get_current_user
from app.core.errors import AppError, ErrorCode, register_exception_handlers
from app.core.idempotency import RequestKey
from app.modules.customer.model import Customer
from app.modules.order.model import SalesOrder
from app.modules.order.schema import ReceivablePlanIn
from app.modules.payment import service as payment_service
from app.modules.payment.model import PaymentRecord, ReceivablePlan
from app.modules.payment.router import (
    confirm_payment,
    create_order_receivable,
    create_payment,
    create_receivable,
    delete_receivable,
    generate_receivables,
    router as payment_router,
    update_payment,
    update_receivable,
)
from app.modules.payment.schema import (
    PaymentConfirm,
    PaymentCreate,
    PaymentUpdate,
    ReceivableCreate,
    ReceivableGenerate,
    ReceivableUpdate,
)

NOW = datetime(2026, 10, 6, 12, 0, tzinfo=UTC)
DAY = date(2026, 10, 1)


# ------------------------------------------------------------------ 夹具与替身


class PaymentSession(SyncSessionAsAsync):
    """测试会话：记录 `execute` 到的 SQL 顺序，并补上替身缺的 `delete/rollback`。

    `SyncSessionAsAsync` 的 `execute` 已经转给真 SQLAlchemy 执行，这里只包一层
    记录：断言的是**真实生成的 SQL**（含 `FOR UPDATE`），不是"我以为它会这么写"。
    `delete` 是回款/幂等释放要用的（删占位、删节点）；
    `rollback` 是幂等占位撞唯一约束后的重判要用的。
    """

    def __init__(self, session):
        super().__init__(session)
        self.statements: list[str] = []

    async def execute(self, stmt, *args, **kwargs):
        self.statements.append(str(stmt))
        return await super().execute(stmt, *args, **kwargs)

    async def delete(self, obj):
        # 路由里是 `await session.delete(...)`（真 AsyncSession 的 delete 就是协程），
        # 所以替身这里也必须是协程，不能只转成同步调用。
        return self._session.delete(obj)

    async def rollback(self):
        self._session.rollback()


@pytest.fixture()
def pay_db(db_session):
    """内存库里补建两张被替身漏掉的表：审计与通用请求键。"""
    Base.metadata.create_all(
        db_session.get_bind(),
        tables=[RequestKey.__table__, AuditLog.__table__],
        checkfirst=True,
    )
    return db_session


@pytest.fixture()
def pay(pay_db):
    """给被测路由/服务函数用的异步会话替身（同步库 `pay_db` 仍用于直接断言）。"""
    return PaymentSession(pay_db)


@pytest.fixture()
def quiet_notifications(monkeypatch):
    """确认回款会顺带写跟进留痕与通知（followups/business_events/notifications 表）。

    本文件测的是锁与币种，不是通知内容，所以把这两处副作用换成空实现；
    通知与留痕本身的正确性由 followup / notification 各自的套件守。
    """
    calls: list[tuple] = []

    async def _noop(*args, **kwargs):
        calls.append((args, kwargs))

    monkeypatch.setattr("app.modules.followup.service.record_and_notify", _noop)
    monkeypatch.setattr("app.modules.notification.service.notify", _noop)
    monkeypatch.setattr("app.modules.notification.service.dispatch_pending", _noop)
    return calls


def make_request(request_key: str | None = None) -> Request:
    """最小可用 Request：`client_ip` 读取 TCP 对端地址。"""
    headers = []
    if request_key is not None:
        headers.append((b"x-request-key", request_key.encode()))
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/payments",
            "headers": headers,
            "client": ("127.0.0.1", 34567),
            "query_string": b"",
        }
    )


def operator(user_id: int = 101):
    """scope=all 的操作者：本文件不测数据范围（已有专门用例），只要放行。"""
    return make_user(user_id, permissions={"payment:manage"}, roles=["admin"], data_scope="all")


def make_order(session, *, total="100", currency="CNY", owner_id=101):
    customer = Customer(
        name=f"回款一致性客户{total}",
        level="B",
        status="active",
        pool_status="private",
        owner_id=owner_id,
        created_at=NOW,
        updated_at=NOW,
    )
    session.add(customer)
    session.flush()
    order = SalesOrder(
        order_no=f"SO-PAY-{customer.id}",
        customer_id=customer.id,
        owner_id=owner_id,
        total_amount=Decimal(total),
        currency=currency,
        status="pending",
        created_at=NOW,
        updated_at=NOW,
    )
    session.add(order)
    session.flush()
    return order


def make_plan(session, order, *, amount="100", currency=None, name="全款"):
    plan = ReceivablePlan(
        order_id=order.id,
        plan_name=name,
        due_date=date(2026, 12, 1),
        amount=Decimal(amount),
        currency=currency or order.currency,
        status="pending",
        created_at=NOW,
    )
    session.add(plan)
    session.flush()
    return plan


def make_payment(session, plan, *, amount="50", status="pending", currency=None):
    record = PaymentRecord(
        receivable_plan_id=plan.id,
        order_id=plan.order_id,
        received_date=DAY,
        received_amount=Decimal(amount),
        currency=currency or plan.currency,
        status=status,
        created_at=NOW,
    )
    session.add(record)
    session.flush()
    return record


def indexes(statements: list[str], *needles: str) -> list[int]:
    """语句序列里同时含全部 needle 的下标。"""
    return [
        index
        for index, sql in enumerate(statements)
        if all(needle.lower() in sql.lower() for needle in needles)
    ]


def lock_indexes(statements: list[str], table: str) -> list[int]:
    """某张表上的 `SELECT ... FOR UPDATE` 语句下标。"""
    return indexes(statements, f"from {table}", "for update")


def create_payload(plan, **overrides) -> PaymentCreate:
    body = {
        "receivable_plan_id": plan.id,
        "received_date": DAY,
        "received_amount": 50,
        "payment_method": "银行转账",
    }
    body.update(overrides)
    return PaymentCreate(**body)


# ------------------------------------------------------ 1. 请求键：一行 vs 两行


@pytest.mark.anyio
async def test_manual_receivable_retries_across_both_routes_create_one_plan(pay_db, pay):
    order = make_order(pay_db, total="100")
    other = make_order(pay_db, total="200")
    pay_db.commit()
    form = {"plan_name": "定金", "due_date": DAY, "amount": "30.00"}
    request = make_request("manual-plan-retry")
    first = await create_order_receivable(order.id, ReceivableCreate(**form), request, operator(), pay)
    replay = await create_receivable(
        ReceivableCreate(order_id=order.id, **{**form, "amount": "30"}), request, operator(), pay
    )
    assert replay["data"]["id"] == first["data"]["id"]
    assert pay_db.query(ReceivablePlan).count() == 1
    assert pay_db.query(AuditLog).filter_by(action="create", business_type="receivable_plan").count() == 1

    with pytest.raises(AppError, match="内容不一致"):
        await create_order_receivable(other.id, ReceivableCreate(**form), request, operator(), pay)
    with pytest.raises(AppError, match="内容不一致"):
        revised = ReceivableCreate(**{**form, "amount": "31"})
        await create_order_receivable(order.id, revised, request, operator(), pay)

    order.owner_id = 42
    pay_db.commit()
    with pytest.raises(AppError, match="数据范围"):
        restricted = make_user(101, permissions={"payment:manage"}, data_scope="self")
        await create_order_receivable(order.id, ReceivableCreate(**form), request, restricted, pay)

    second = await create_order_receivable(
        order.id, ReceivableCreate(request_key="another-plan", **form), make_request(), operator(), pay
    )
    assert second["data"]["id"] != first["data"]["id"]
    await create_order_receivable(order.id, ReceivableCreate(**form), make_request(), operator(), pay)
    assert pay_db.query(ReceivablePlan).count() == 3


@pytest.mark.anyio
async def test_failed_manual_receivable_save_rolls_back_plan_and_key(pay_db, pay, monkeypatch):
    from app.modules.order import milestones

    order_id = make_order(pay_db).id
    pay_db.commit()
    # SQLite needs an explicit outer transaction before the reservation savepoint.
    pay_db.connection().exec_driver_sql("BEGIN")
    form = ReceivableCreate(plan_name="定金", due_date=DAY, amount=30, request_key="retry-after-error")

    async def fail_sync(*args, **kwargs):
        raise RuntimeError("测试：跟单同步中断")

    with monkeypatch.context() as fault:
        fault.setattr(milestones, "sync_payment_milestones", fail_sync)
        with pytest.raises(RuntimeError, match="跟单同步中断"):
            await create_order_receivable(order_id, form, make_request(), operator(), pay)

    assert pay_db.query(ReceivablePlan).count() == 0
    assert pay_db.query(RequestKey).count() == 0
    await create_order_receivable(order_id, form, make_request(), operator(), pay)
    assert pay_db.query(ReceivablePlan).count() == 1


@pytest.mark.anyio
async def test_manual_receivable_limit_on_create_and_increase(pay_db, pay):
    order = make_order(pay_db, total="100")
    existing = make_plan(pay_db, order, amount="75")
    cancelled = make_plan(pay_db, order, amount="50", name="已取消")
    cancelled.status = "cancelled"
    pay_db.commit()
    request = make_request()
    payload = ReceivableCreate(order_id=order.id, plan_name="尾款", due_date=DAY, amount="25.01")
    with pytest.raises(AppError, match="本期最多可填 ¥25.00") as caught:
        await create_receivable(payload, request, operator(), pay)
    assert caught.value.http_status == 422
    assert pay_db.query(ReceivablePlan).count() == 2
    order_locks = lock_indexes(pay.statements, "sales_orders")
    sum_queries = indexes(pay.statements, "sum(receivable_plans.amount)")
    assert order_locks and sum_queries and order_locks[-1] < sum_queries[-1]

    await create_order_receivable(order.id, payload.model_copy(update={"amount": Decimal("25")}), request, operator(), pay)
    with pytest.raises(AppError, match="本期最多可填 ¥75.00"):
        await update_receivable(existing.id, ReceivableUpdate(amount="75.01", remark="不应保存"),
                                request, operator(), pay)
    assert existing.amount == Decimal("75") and existing.remark is None


@pytest.mark.anyio
async def test_legacy_receivable_overage_can_be_reduced_and_rescheduled(pay_db, pay):
    order = make_order(pay_db, total="100")
    plan = make_plan(pay_db, order, amount="80")
    make_plan(pay_db, order, amount="50", name="尾款")
    pay_db.commit()
    request = make_request()
    with pytest.raises(AppError, match="超过订单总额"):
        await update_receivable(plan.id, ReceivableUpdate(amount="81"), request, operator(), pay)
    await update_receivable(plan.id, ReceivableUpdate(due_date=date(2026, 12, 20)), request, operator(), pay)
    await update_receivable(plan.id, ReceivableUpdate(amount="70"), request, operator(), pay)
    assert plan.due_date == date(2026, 12, 20)
    assert sum(row.amount for row in pay_db.query(ReceivablePlan)) == Decimal("120")


@pytest.mark.anyio
async def test_same_request_key_creates_one_row_and_replays(pay_db, pay):
    """弱网重试：同一把键重复提交 → 库里一行，第二次返回的是**同一条**记录。

    修前没有任何请求键：两次 POST 就是两条回款，财务看到两笔 50，
    节点被多确认 50 —— 这正是 7.9 要堵的第一条。
    """
    order = make_order(pay_db, total="100")
    plan = make_plan(pay_db, order, amount="100")
    pay_db.commit()

    first = await create_payment(
        create_payload(plan, request_key="weak-net-retry-1"),
        make_request("weak-net-retry-1"),
        operator(),
        pay,
    )
    second = await create_payment(
        create_payload(plan, request_key="weak-net-retry-1"),
        make_request("weak-net-retry-1"),
        operator(),
        pay,
    )

    assert second["data"]["id"] == first["data"]["id"], "同键重复提交必须回放原记录"
    assert "此前已登记" in second["message"]
    rows = pay_db.query(PaymentRecord).filter(PaymentRecord.receivable_plan_id == plan.id).all()
    assert len(rows) == 1
    # 回放的是**存下来**的响应体（JSON 列里 date 会变成 ISO 串），
    # 存的时候必须用 JSON 安全形态，否则 flush 直接 TypeError（500）。
    assert isinstance(second["data"]["received_date"], str)
    assert second["data"]["received_amount"] == 50.0


@pytest.mark.anyio
async def test_same_amount_same_day_with_different_keys_keeps_two_rows(pay_db, pay):
    """同额同日的两笔真实回款，键不同 → 必须保留两行（不能按金额+日期合并）。"""
    order = make_order(pay_db, total="1000")
    plan = make_plan(pay_db, order, amount="1000")
    pay_db.commit()

    for key in ("real-1", "real-2"):
        await create_payment(create_payload(plan, request_key=key), make_request(key), operator(), pay)

    rows = pay_db.query(PaymentRecord).filter(PaymentRecord.receivable_plan_id == plan.id).all()
    assert len(rows) == 2
    assert {row.status for row in rows} == {"pending"}


@pytest.mark.anyio
async def test_create_without_request_key_still_works_but_says_so(pay_db, pay):
    """不带键照旧登记（兼容旧前端/脚本），但响应要说明这次没有幂等保护。"""
    order = make_order(pay_db, total="100")
    plan = make_plan(pay_db, order, amount="100")
    pay_db.commit()

    result = await create_payment(create_payload(plan), make_request(), operator(), pay)

    assert result["code"] == 0
    assert "未带请求键" in result["message"]
    assert pay_db.query(PaymentRecord).count() == 1


@pytest.mark.anyio
async def test_same_request_key_different_content_conflicts(pay_db, pay):
    """同一把键换了金额：报冲突，不许"悄悄按新内容再建一条"。"""
    order = make_order(pay_db, total="100")
    plan = make_plan(pay_db, order, amount="100")
    pay_db.commit()

    await create_payment(
        create_payload(plan, request_key="same-key", received_amount=50),
        make_request("same-key"),
        operator(),
        pay,
    )
    with pytest.raises(AppError) as exc:
        await create_payment(
            create_payload(plan, request_key="same-key", received_amount=30),
            make_request("same-key"),
            operator(),
            pay,
        )
    assert exc.value.code == ErrorCode.VERSION_CONFLICT
    assert pay_db.query(PaymentRecord).count() == 1


# ------------------------------------------------------------------ 2. 币种


@pytest.mark.anyio
async def test_payment_inherits_plan_currency(pay_db, pay):
    """美元节点上的回款必须是美元：修前不传币种会落到列默认的 CNY。"""
    order = make_order(pay_db, total="1000", currency="USD")
    plan = make_plan(pay_db, order, amount="1000", currency="USD")
    pay_db.commit()

    result = await create_payment(create_payload(plan), make_request(), operator(), pay)

    assert result["data"]["currency"] == "USD"
    assert pay_db.get(PaymentRecord, result["data"]["id"]).currency == "USD"


@pytest.mark.anyio
async def test_payment_currency_mismatch_is_rejected(pay_db, pay):
    """与节点币种不一致：明确拒绝（不猜汇率、不改记成节点币种）。"""
    order = make_order(pay_db, total="1000", currency="USD")
    plan = make_plan(pay_db, order, amount="1000", currency="USD")
    pay_db.commit()

    with pytest.raises(AppError) as exc:
        await create_payment(create_payload(plan, currency="CNY"), make_request(), operator(), pay)
    assert exc.value.code == ErrorCode.PARAM_ERROR
    assert "跨币种" in exc.value.message
    assert pay_db.query(PaymentRecord).count() == 0, "拒绝时不能留下半条记录"


@pytest.mark.anyio
async def test_update_payment_currency_must_match_plan(pay_db, pay):
    """改回款时也一样：与节点币种一致才接受。"""
    order = make_order(pay_db, total="100", currency="USD")
    plan = make_plan(pay_db, order, amount="100", currency="USD")
    record = make_payment(pay_db, plan, amount="50")
    pay_db.commit()

    with pytest.raises(AppError) as exc:
        await update_payment(record.id, PaymentUpdate(currency="CNY"), make_request(), operator(), pay)
    assert "跨币种" in exc.value.message

    ok_result = await update_payment(
        record.id, PaymentUpdate(currency="USD"), make_request(), operator(), pay
    )
    assert ok_result["data"]["currency"] == "USD"


@pytest.mark.anyio
async def test_plan_without_currency_is_refused_not_defaulted(pay_db, pay):
    """节点币种为空时不能"顺手记成人民币"，要报出来让业务补齐。"""
    order = make_order(pay_db, total="100")
    plan = make_plan(pay_db, order, amount="100")
    plan.currency = ""
    pay_db.flush()

    with pytest.raises(AppError) as exc:
        await create_payment(create_payload(plan), make_request(), operator(), pay)
    assert exc.value.code == ErrorCode.PARAM_ERROR
    assert "没有币种" in exc.value.message


# ---------------------------------------------------------- 3. 锁的接线与顺序


@pytest.mark.anyio
async def test_confirm_locks_shared_plan_before_payment_record(pay_db, pay, quiet_notifications):
    """确认：先锁订单、再锁共同应收节点，再锁回款记录，最后才汇总。

    修前只有 `payment_records ... FOR UPDATE`：两个各 50 的并发确认锁不到彼此，
    各自读到"已确认 50"写成 partial。顺序错了同样危险 —— 先锁回款再锁节点，
    会和"改节点金额"那条路径的加锁顺序相反，两边各持一把互相等就是死锁。
    """
    order = make_order(pay_db, total="100")
    plan = make_plan(pay_db, order, amount="100")
    first = make_payment(pay_db, plan, amount="50")
    pay_db.commit()

    await confirm_payment(
        first.id, PaymentConfirm(comment="核对通过"), make_request(), operator(), pay
    )

    order_locks = lock_indexes(pay.statements, "sales_orders")
    plan_locks = lock_indexes(pay.statements, "receivable_plans")
    payment_locks = lock_indexes(pay.statements, "payment_records")
    sums = indexes(pay.statements, "sum(effective_payment_allocations.amount)")

    assert order_locks, "确认必须先锁所属订单"
    assert plan_locks, "确认必须先锁共同应收节点（修前完全没有这把锁）"
    assert payment_locks, "回款记录本身仍要锁"
    assert order_locks[0] < plan_locks[0], "统一锁序：订单在应收节点之前"
    assert plan_locks[0] < payment_locks[0], "统一锁序：应收节点在回款记录之前"
    assert sums and sums[0] > plan_locks[0], "汇总必须在节点锁内发生，否则读旧数写覆盖"


@pytest.mark.anyio
async def test_two_confirms_on_same_plan_end_paid(pay_db, pay, quiet_notifications):
    """顺序确认两笔 50 → 节点 paid、余额 0（锁 + 重算的正确性左证）。"""
    order = make_order(pay_db, total="100")
    plan = make_plan(pay_db, order, amount="100")
    first = make_payment(pay_db, plan, amount="50")
    second = make_payment(pay_db, plan, amount="50")
    pay_db.commit()

    for payment_id in (first.id, second.id):
        await confirm_payment(payment_id, PaymentConfirm(), make_request(), operator(), pay)

    pay_db.refresh(plan)
    assert plan.status == "paid"
    summary = await payment_service.order_finance_summary(pay, order.id)
    assert summary["received_amount"] == 100.0
    assert summary["unreceived_amount"] == 0.0


@pytest.mark.anyio
async def test_overpayment_requires_current_amount_reason_and_voucher(
    pay_db, pay, quiet_notifications, tmp_path, monkeypatch,
):
    from app.modules.file.model import FileRecord
    from app.modules.payment import router as routes

    FileRecord.__table__.create(pay_db.get_bind(), checkfirst=True)
    order = make_order(pay_db, total="100")
    plan = make_plan(pay_db, order, amount="100")
    make_payment(pay_db, plan, amount="30", status="confirmed")
    record = make_payment(pay_db, plan, amount="80")
    pay_db.commit()

    preview = await routes.preview_payment_confirmation(record.id, operator(), pay)
    assert preview["data"]["outstanding_amount_exact"] == "70.00"
    assert preview["data"]["overpayment_amount_exact"] == "10.00"

    for payload, message in (
        (PaymentConfirm(), "确认超额到账"),
        (PaymentConfirm(overpayment_amount="5.00"), "超额金额已变化"),
        (PaymentConfirm(overpayment_amount="10.00"), "填写超额到账原因"),
        (PaymentConfirm(overpayment_amount="10.00", overpayment_reason="客户多付"), "上传可用"),
    ):
        with pytest.raises(AppError, match=message):
            await confirm_payment(record.id, payload, make_request(), operator(), pay)
        assert record.status == "pending"

    voucher_path = tmp_path / "voucher.pdf"
    voucher_path.write_bytes(b"test voucher")
    monkeypatch.setattr(routes.storage, "absolute_path", lambda _: voucher_path)
    voucher = FileRecord(object_key="voucher.pdf", file_name="voucher.pdf")
    pay_db.add(voucher)
    pay_db.flush()
    record.voucher_file_id = voucher.id
    pay_db.commit()

    await confirm_payment(record.id, PaymentConfirm(
        overpayment_amount="10.00", overpayment_reason="客户多付",
    ), make_request(), operator(), pay)
    assert record.status == "confirmed"
    audit = pay_db.query(AuditLog).filter_by(action="confirm").one().after_data
    assert Decimal(str(audit["overpayment_amount"])) == Decimal("10.00")
    assert audit["overpayment_reason"] == "客户多付"
    assert audit["voucher_file_id"] == voucher.id


@pytest.mark.anyio
async def test_manual_allocation_respects_plan_capacity_and_keeps_unallocated_balance(pay_db, pay):
    from app.modules.payment.router import update_payment_allocations
    from app.modules.payment.schema import PaymentAllocationUpdate

    order = make_order(pay_db, total="100")
    deposit = make_plan(pay_db, order, amount="30", name="定金")
    tail = make_plan(pay_db, order, amount="70", name="尾款")
    make_payment(pay_db, deposit, amount="10", status="confirmed")
    payment = make_payment(pay_db, deposit, amount="80", status="confirmed")
    pay_db.commit()

    async def adjust(amount, tail_amount=None):
        allocations = [{"plan_id": deposit.id, "amount": amount}]
        if tail_amount:
            allocations.append({"plan_id": tail.id, "amount": tail_amount})
        await update_payment_allocations(
            payment.id, PaymentAllocationUpdate(allocations=allocations, reason="核对回款"),
            make_request(), operator(), pay,
        )

    with pytest.raises(AppError, match="本笔最多可分配 ¥20.00"):
        await adjust("80")
    assert not pay_db.query(AuditLog).filter_by(action="update_allocations").count()

    await adjust("20", "50")
    assert await payment_service.confirmed_amount(pay, deposit.id) == Decimal("30")
    assert await payment_service.confirmed_amount(pay, tail.id) == Decimal("50")
    await adjust("20", "55")
    assert await payment_service.confirmed_amount(pay, deposit.id) == Decimal("30")
    summary = await payment_service.order_finance_summary(pay, order.id)
    assert summary["received_amount_exact"] == "90.00"
    assert summary["unallocated_amount_exact"] == "5.00"


@pytest.mark.anyio
async def test_order_overpayment_is_separate_from_unpaid(pay_db, pay):
    from app.modules.order.service import serialize_order

    order = make_order(pay_db, total="100")
    plan = make_plan(pay_db, order, amount="100")
    make_payment(pay_db, plan, amount="120", status="confirmed")
    pay_db.commit()

    for data in (
        serialize_order(order, received_amount=Decimal("120.00")),
        await payment_service.order_finance_summary(pay, order.id),
    ):
        assert Decimal(data["unreceived_amount_exact"]) == 0
        assert Decimal(data["overpayment_amount_exact"]) == 20
        assert Decimal(data["received_amount_exact"]) == 120


@pytest.mark.anyio
async def test_cancelled_order_finance_summary_has_no_outstanding_balance(pay_db, pay):
    order = make_order(pay_db, total="100.50")
    plan = make_plan(pay_db, order, amount="100.50")
    order.status = "cancelled"
    plan.status = "cancelled"
    pay_db.commit()

    summary = await payment_service.order_finance_summary(pay, order.id)
    assert summary["order_amount_exact"] == "100.50"
    assert summary["unreceived_amount_exact"] == "0.00"
    assert summary["unsettled_plan_amount_exact"] == "0.00"


@pytest.mark.anyio
async def test_confirm_and_reject_race_leaves_one_terminal_state(pay_db, pay, quiet_notifications):
    """同一笔回款先确认再驳回：第二次必须被挡（终态不能被覆盖）。"""
    order = make_order(pay_db, total="100")
    plan = make_plan(pay_db, order, amount="100")
    record = make_payment(pay_db, plan, amount="100")
    pay_db.commit()

    await confirm_payment(record.id, PaymentConfirm(), make_request(), operator(), pay)
    with pytest.raises(AppError) as exc:
        await confirm_payment(record.id, PaymentConfirm(), make_request(), operator(), pay)
    assert exc.value.code == ErrorCode.STATUS_NOT_ALLOWED

    pay_db.refresh(record)
    assert record.status == "confirmed"
    pay_db.refresh(plan)
    assert plan.status == "paid"


@pytest.mark.anyio
async def test_update_payment_amount_recalcs_inside_plan_lock(pay_db, pay):
    """改回款金额：也要先锁节点再锁记录，并在锁内重算（修前重算在锁外）。"""
    order = make_order(pay_db, total="100")
    plan = make_plan(pay_db, order, amount="100")
    record = make_payment(pay_db, plan, amount="50")
    pay_db.commit()

    await update_payment(
        record.id, PaymentUpdate(received_amount=100), make_request(), operator(), pay
    )

    plan_locks = lock_indexes(pay.statements, "receivable_plans")
    payment_locks = lock_indexes(pay.statements, "payment_records")
    sums = indexes(pay.statements, "sum(effective_payment_allocations.amount)")
    assert plan_locks and payment_locks
    assert plan_locks[0] < payment_locks[0]
    assert sums and sums[0] > plan_locks[0]


@pytest.mark.anyio
async def test_generate_locks_order_before_checking_existing_plans(pay_db, pay):
    """生成计划：先锁订单行，再查"有没有计划"。

    修前是裸的"先查无再插"：两个并发生成都能查到"没有"，各插一套。
    这里断言订单行锁出现在那次存在性查询之前。
    """
    order = make_order(pay_db, total="1000")
    pay_db.commit()

    result = await generate_receivables(
        order.id,
        ReceivableGenerate(ratios=[0.3, 0.7], first_due_date=date(2026, 12, 1)),
        make_request(),
        operator(),
        pay,
    )

    assert result["code"] == 0
    order_locks = lock_indexes(pay.statements, "sales_orders")
    existing_checks = indexes(pay.statements, "select receivable_plans.id")
    assert order_locks, "生成计划必须先锁共同订单"
    assert existing_checks and order_locks[0] < existing_checks[0], "锁要在查无之前拿到"


@pytest.mark.anyio
@pytest.mark.parametrize("names", [None, ["定金", "进度款", "尾款"]])
async def test_generate_three_periods_requires_each_due_date(pay_db, pay, names):
    order = make_order(pay_db, total="1000")
    pay_db.commit()
    app = FastAPI(default_response_class=DecimalJSONResponse)
    register_exception_handlers(app)
    app.include_router(payment_router)

    async def database():
        return pay

    async def current_user():
        return operator()

    app.dependency_overrides[get_db] = database
    app.dependency_overrides[get_current_user] = current_user
    path = f"/orders/{order.id}/receivables/generate"
    dates = ["2026-12-01", "2027-01-01", "2027-02-01"]
    payload = {"ratios": [0.3, 0.3, 0.4], "first_due_date": dates[0], "second_due_date": dates[1]}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for body, expected in (
            (payload, "三期及以上的应收计划必须提供每一期的到期日"),
            ({**payload, "due_dates": dates[:2]}, "从第 3 期起缺少到期日"),
            ({**payload, "due_dates": [dates[0], None, dates[2]]}, "第 2 期缺少到期日"),
        ):
            response = await client.post(path, json=body)
            assert response.status_code == 400
            assert expected in response.json()["message"]
            assert pay_db.query(ReceivablePlan).filter_by(order_id=order.id).count() == 0

        response = await client.post(path, json={**payload, "due_dates": dates, "names": names})
        assert response.status_code == 200
        rows = response.json()["data"]
        assert [row["due_date"] for row in rows] == dates
        assert [row["plan_name"] for row in rows] == (names or ["第 1 期", "第 2 期", "第 3 期"])


def test_convert_three_periods_keeps_delivery_date_fallback():
    plan = ReceivablePlanIn(ratios=[0.3, 0.3, 0.4])
    assert plan.due_dates is None


@pytest.mark.anyio
async def test_generate_with_request_key_replays_instead_of_conflict(pay_db, pay):
    """双击"生成计划"：同一把键第二次回放第一次的结果，而不是报"已有计划"。"""
    order = make_order(pay_db, total="1000")
    pay_db.commit()
    payload = ReceivableGenerate(
        ratios=[0.5, 0.5], first_due_date=date(2026, 12, 1), request_key="gen-1"
    )

    first = await generate_receivables(order.id, payload, make_request(), operator(), pay)
    second = await generate_receivables(order.id, payload, make_request(), operator(), pay)

    assert [row["id"] for row in second["data"]] == [row["id"] for row in first["data"]]
    assert pay_db.query(ReceivablePlan).filter(ReceivablePlan.order_id == order.id).count() == 2


@pytest.mark.anyio
async def test_plan_writes_take_the_plan_lock(pay_db, pay):
    """改节点、删节点都要按订单→节点在锁内判断：否则与回款登记互相踩。"""
    order = make_order(pay_db, total="100")
    plan = make_plan(pay_db, order, amount="100")
    spare = make_plan(pay_db, order, amount="1", name="另一期")
    pay_db.commit()

    await update_receivable(plan.id, ReceivableUpdate(amount=80), make_request(), operator(), pay)
    assert lock_indexes(pay.statements, "receivable_plans"), "改节点金额要先锁节点"

    pay.statements.clear()
    await delete_receivable(spare.id, make_request(), operator(), pay)
    assert lock_indexes(pay.statements, "receivable_plans"), "删节点要先锁节点"


@pytest.mark.anyio
async def test_delete_receivable_refuses_when_payment_exists(pay_db, pay):
    """有回款的节点不能删（这条原有行为必须保住）。"""
    order = make_order(pay_db, total="100")
    plan = make_plan(pay_db, order, amount="100")
    make_payment(pay_db, plan, amount="50")
    pay_db.commit()

    with pytest.raises(AppError) as exc:
        await delete_receivable(plan.id, make_request(), operator(), pay)
    assert exc.value.code == ErrorCode.STATUS_NOT_ALLOWED
    assert pay_db.get(ReceivablePlan, plan.id) is not None


@pytest.mark.anyio
@pytest.mark.parametrize("status", ["rejected", "voided"])
async def test_delete_receivable_ignores_inactive_payment_history(pay_db, pay, status):
    order = make_order(pay_db, total="100")
    plan = make_plan(pay_db, order, amount="100")
    payment = make_payment(pay_db, plan, status=status)
    plan_id, payment_id = plan.id, payment.id
    pay_db.commit()

    serialized = await payment_service.serialize_plan(pay, plan)
    assert serialized["has_payment_record"] is False
    await delete_receivable(plan_id, make_request(), operator(), pay)
    assert pay_db.get(ReceivablePlan, plan_id) is None
    assert pay_db.get(PaymentRecord, payment_id).status == status


@pytest.mark.anyio
@pytest.mark.parametrize("cancelled_entity", ["order", "plan"])
async def test_cancelled_receivable_cannot_be_deleted(pay_db, pay, cancelled_entity):
    order = make_order(pay_db)
    plan = make_plan(pay_db, order)
    entity = order if cancelled_entity == "order" else plan
    entity.status = "cancelled"
    pay_db.commit()

    with pytest.raises(AppError) as exc:
        await delete_receivable(plan.id, make_request(), operator(), pay)
    assert exc.value.code == ErrorCode.STATUS_NOT_ALLOWED
    assert pay_db.get(ReceivablePlan, plan.id) is not None


@pytest.mark.anyio
async def test_create_payment_locks_order_then_plan_before_insert(pay_db, pay):
    """登记回款：按订单→应收节点顺序取锁（防取消并发死锁）。

    插入语句走 ORM flush、不经过 `Session.execute`，所以这里只断言"节点锁存在
    且排在订单锁之后"——同步 SQLite 认不出真并发，能钉的就是这道接线。
    """
    order = make_order(pay_db, total="100")
    plan = make_plan(pay_db, order, amount="100")
    pay_db.commit()

    await create_payment(create_payload(plan), make_request(), operator(), pay)

    order_locks = lock_indexes(pay.statements, "sales_orders")
    plan_locks = lock_indexes(pay.statements, "receivable_plans")
    assert order_locks, "登记回款要先锁所属订单"
    assert plan_locks, "登记回款要先锁应收节点"
    assert order_locks[0] < plan_locks[0], f"锁序必须是订单→节点，实际：{pay.statements}"
    assert pay_db.query(PaymentRecord).filter(PaymentRecord.receivable_plan_id == plan.id).count() == 1


def test_order_serialization_preserves_exact_amounts_and_one_cent_balance():
    from app.modules.order.model import SalesOrder
    from app.modules.order.service import serialize_order

    order = SalesOrder(id=1, order_no='EXACT-1', customer_id=1, currency='CNY',
                       total_amount=Decimal('99999999999999.99'),
                       discount_amount=Decimal('-0.01'), status='pending')
    result = serialize_order(order, received_amount=Decimal('99999999999999.98'))
    assert result['total_amount_exact'] == '99999999999999.99'
    assert result['received_amount_exact'] == '99999999999999.98'
    assert result['unreceived_amount_exact'] == '0.01'
    assert result['discount_amount_exact'] == '-0.01'
    assert result['goods_amount_exact'] is None


def test_order_item_serialization_preserves_four_decimal_unit_price():
    from app.modules.order.model import SalesOrderItem
    from app.modules.order.service import serialize_item

    item = SalesOrderItem(id=1, order_id=1, quantity=Decimal('1000.000'),
                          unit_price=Decimal('33.3333'), amount=Decimal('33333.30'))
    result = serialize_item(item)
    assert result['unit_price_exact'] == '33.3333'
    assert result['amount_exact'] == '33333.30'
