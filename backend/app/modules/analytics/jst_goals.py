"""聚水潭业务目标：建单日、已知金额与缺口分开；绝不冒充财务回款或净额。"""
import asyncio
from datetime import UTC, datetime
from decimal import Decimal

from app.modules.analytics import performance_snapshot
from app.modules.order.jst_order_store import JstOrder, shipment_order_key
from sqlalchemy import or_, select

from app.core.audit import write_audit
from app.core.data_scope import department_member_ids, ensure_in_scope, scoped_owner_ids
from app.core.errors import AppError, ErrorCode
from app.core.timebase import to_business
from app.modules.analytics.model import SalesTarget
from app.modules.analytics.targets import normalize_period, upsert_target
from app.modules.shipment.model import JstShipment
from app.modules.shipment.service import _board_filters, SUPPLY_KEYWORD, _dt
from app.modules.user.model import Department, User

BASIS = "jst_created_business"
NOTE = "按聚水潭出库单建单日计，待出库计入，作废/取消剔除；按原单最终应付去重，线下缺原单时取出库单应付。已确认退货及仅退款扣回原销售月。"


def manager(user):
    return "admin" in user.roles or ("sales_manager" in user.roles and user.has("task:manage"))


def require_manager(user):
    if not manager(user):
        raise AppError(ErrorCode.FORBIDDEN, "仅管理员或有任务管理权限的销售主管可维护目标和审核计划", 403)


async def owner_scope(session, user):
    # 与销售任务规则一致：其它角色即便 all 也不能借计划读取全员任务。
    if not manager(user):
        return [user.id]
    return await scoped_owner_ids(session, user)


def money(value):
    return str(Decimal(str(value or 0)).quantize(Decimal("0.01")))


def _bucket():
    return {"known_amount": Decimal(0), "shipment_count": 0, "missing_amount_count": 0,
            "missing_date_count": 0, "unsupported_currency_count": 0, "unassigned_count": 0,
            "detail": []}


def _merge(buckets):
    result = _bucket()
    for bucket in buckets:
        for key in result:
            if key == "detail":
                result[key].extend(bucket[key])
            else:
                result[key] += bucket[key]
    return result


async def _goal_amounts(session, selected, scope):
    """Read current ownership and dates every time. Reprice a whole root on any miss."""
    from app.modules.shipment.service import _board_amounts

    if selected and performance_snapshot.latest_snapshot() is None:
        # Share the startup calculation instead of running the same month twice.
        try:
            await asyncio.wait_for(performance_snapshot.wait_for_first_build(), timeout=9)
        except TimeoutError:
            pass
    snapshot = performance_snapshot.latest_snapshot()

    def group(row):
        return ("order", row.root) if row.root else ("shipment", row.id)

    live = {group(row) for row in selected if snapshot is None or
            snapshot.identity.get(row.id) != (row.o_id, row.q_created, row.q_currency)}
    cached = [row for row in selected if group(row) not in live]
    result = performance_snapshot.project_amounts(snapshot, cached) if cached else ({}, {}, {})
    ids = [row.id for row in selected if group(row) in live]
    if ids:
        # Do not wait for the six-month background rebuild on a cold start.
        rows = []
        for start in range(0, len(ids), 10000):
            stmt = select(JstShipment).where(JstShipment.id.in_(ids[start:start + 10000]), *_board_filters(scope))
            rows.extend((await session.scalars(stmt)).all())
        for target, values in zip(result, await _board_amounts(session, rows)):
            target.update(values)
    return result


async def overview(session, user, period):
    period = normalize_period(period)
    scope = await owner_scope(session, user)
    people_stmt = select(User).where(User.status == "active").order_by(User.name, User.id)
    if scope is not None:
        people_stmt = people_stmt.where(User.id.in_(scope))
    people = list((await session.scalars(people_stmt)).all())
    people_names = {person.id: person.name for person in people}
    targets_stmt = select(SalesTarget).where(SalesTarget.period == period, SalesTarget.deleted_at.is_(None))
    targets = list((await session.scalars(targets_stmt)).all())
    visible_targets = []
    department_members = {}
    for target in targets:
        if target.user_id is not None:
            if scope is None or target.user_id in scope:
                visible_targets.append(target)
        elif target.department_id is not None and manager(user):
            members = await department_member_ids(session, target.department_id)
            if scope is None or (members and set(members).issubset(scope)):
                visible_targets.append(target)
                department_members[target.department_id] = members
        elif scope is None and manager(user):
            visible_targets.append(target)

    # Never fetch historical shipment JSON just to inspect dates. Unassigned
    # shipments can affect the global pending flag but stay out of scoped results.
    visible = JstShipment.sales_owner_id.in_(scope) if scope is not None else None
    stmt = select(JstShipment.id, JstShipment.io_id, JstShipment.o_id, JstShipment.order_type,
                  JstShipment.sales_owner_id, JstShipment.status, JstShipment.q_created,
                  JstShipment.q_currency, shipment_order_key().label("root")).outerjoin(
        JstOrder, JstOrder.order_id == JstShipment.o_id).where(*_board_filters(None))
    if visible is not None:
        stmt = stmt.where(or_(visible, JstShipment.sales_owner_id.is_(None)))
    attribution_pending = False
    selected, missing_dates, dates = [], [], {}
    for shipment in await session.execute(stmt):
        # The ERP stores canonical timestamps in local time. Retain the original
        # parser for all alternate formats and invalid dates (counted as gaps).
        stamp = shipment.q_created
        if isinstance(stamp, str) and len(stamp) == 19 and stamp[10] == " " and stamp[:7] != period:
            try:
                parsed = datetime.fromisoformat(stamp)
                if parsed.tzinfo is None and parsed.isoformat(" ") == stamp:
                    continue
            except ValueError:
                pass
        created = _dt(stamp)
        if created is not None and to_business(created).strftime("%Y-%m") != period:
            continue
        if shipment.sales_owner_id is None:
            if SUPPLY_KEYWORD not in (shipment.order_type or ""):
                attribution_pending = True
            if scope is not None:
                continue
        if created is None:
            missing_dates.append(shipment)
        else:
            selected.append(shipment)
            dates[shipment.id] = created
    counted, first, deductions = await _goal_amounts(session, selected, scope)
    offline = {}
    supply = _bucket()
    for shipment in selected + missing_dates:
        is_supply = SUPPLY_KEYWORD in (shipment.order_type or "")
        bucket = supply if is_supply else offline.setdefault(shipment.sales_owner_id, _bucket())
        created = dates.get(shipment.id)
        if created is None:
            bucket["missing_date_count"] += 1
            continue
        bucket["shipment_count"] += 1
        if shipment.sales_owner_id is None:
            bucket["unassigned_count"] += 1
        currency_ok = str(shipment.q_currency or "").upper().strip() in ("", "CNY", "RMB")
        amount = counted.get(shipment.id) if currency_ok else None
        later_batch = first.get(shipment.o_id, shipment.id) != shipment.id
        if not currency_ok:
            bucket["unsupported_currency_count"] += 1
        elif amount is None and not later_batch:
            bucket["missing_amount_count"] += 1
        if amount is not None:
            bucket["known_amount"] += amount
        bucket["detail"].append({"io_id": str(shipment.io_id), "order_id": str(shipment.o_id) if shipment.o_id else None,
            "created_date": to_business(created).isoformat(), "status": shipment.status,
            "amount": money(amount) if amount is not None else None,
            "amount_note": f"已扣售后 ¥{money(deductions[shipment.id])}" if shipment.id in deductions else
                           "分批已在首张计入" if later_batch else ("非人民币，拒绝计入" if not currency_ok else None),
            "sales_owner_id": shipment.sales_owner_id})
    department_names = dict((await session.execute(select(Department.id, Department.name))).all()) if manager(user) else {}
    department_options = []
    for did, name in department_names.items():
        members = department_members.get(did)
        if members is None:
            members = await department_member_ids(session, did)
        if scope is None or (members and set(members).issubset(scope)):
            department_options.append({"id": did, "name": name})
    all_offline = _merge(offline.values())
    rows = []

    def make_row(target, uid=None, did=None):
        if uid is not None:
            data = offline.get(uid, _bucket())
            name = people_names.get(uid, f"员工编号 {uid}")
        elif did is not None:
            data = _merge(offline.get(member, _bucket()) for member in department_members.get(did, []))
            name = department_names.get(did, f"部门编号 {did}")
        else:
            data = all_offline
            name = "全公司（线下业务）"
        legacy = target is not None and target.assess_basis != BASIS
        amount_target = target.sales_target if target is not None and not legacy else None
        missing = data["missing_date_count"] + data["missing_amount_count"] + data["unsupported_currency_count"]
        owner_pending = attribution_pending and (uid is not None or did is not None)
        actual = None if missing or owner_pending else money(data["known_amount"])
        rows.append({"target_id": target.id if target else None, "period": period,
            "user_id": uid, "department_id": did, "user_name": name,
            "target_amount": money(amount_target) if amount_target is not None else None,
            "known_amount": money(data["known_amount"]), "actual_amount": actual,
            "remaining_amount": money(max(Decimal(0), amount_target - data["known_amount"])) if amount_target is not None else None,
            "achievement": float(data["known_amount"] / amount_target) if amount_target and not missing and not owner_pending else None,
            "complete": not bool(missing or owner_pending), "legacy_target": legacy,
            "attribution_pending": owner_pending,
            "updated_at": (target.updated_at or target.created_at).isoformat() if target else None,
            "new_customer_target": target.new_customer_target if target else 0,
            "repeat_customer_target": money(target.repeat_customer_target) if target else "0.00",
            **{key: value for key, value in data.items() if key not in ("known_amount", "detail")}})

    seen = set()
    for target in visible_targets:
        make_row(target, target.user_id, target.department_id)
        seen.add((target.user_id, target.department_id))
    for uid in sorted(set(people_names) | {uid for uid in offline if uid is not None}):
        if (uid, None) not in seen:
            make_row(None, uid)
    if scope is None and (None, None) not in seen:
        make_row(None)
    # 对本人只返回本人能看的单据数据，不泄露全公司未归属数量。
    details = [item for bucket in offline.values() for item in bucket["detail"]]
    return {"period": period, "assess_basis": BASIS, "note": NOTE, "computed_at": datetime.now(UTC).isoformat(),
        "can_manage": manager(user), "rows": rows, "details": details,
        "people": [{"id": person.id, "name": person.name} for person in people],
        "departments": department_options, "can_set_company": scope is None and manager(user),
        "supply": {key: (money(value) if key == "known_amount" else value) for key, value in supply.items() if key != "detail"} if scope is None else None,
        "unassigned": {key: (money(value) if key == "known_amount" else value) for key, value in offline.get(None, _bucket()).items() if key != "detail"} if scope is None else None,
        "customer_metrics_note": "历史成交及客户对应尚未核全，新客首单和老客净额暂不计算达成率；原目标保留。",
        "refund_note": "已按聚水潭确认的退货及仅退款扣减原销售月业绩，资金到账另计。"}


async def save_goal(session, user, payload):
    require_manager(user)
    scope = await owner_scope(session, user)
    uid, did = payload.user_id, payload.department_id
    if uid is not None:
        await ensure_in_scope(session, user, owner_id=uid, label="目标员工")
    elif did is not None:
        members = await department_member_ids(session, did)
        if scope is not None and (not members or not set(members).issubset(scope)):
            raise AppError(ErrorCode.FORBIDDEN, "目标部门不在你的管理范围内", 403)
    elif scope is not None:
        raise AppError(ErrorCode.FORBIDDEN, "全公司目标仅限全公司管理范围", 403)
    # 锁定同作用域的目标；未设版本的新增请求不能静默覆盖既有目标。
    from app.modules.task.scanning import _advisory_scan_lock
    await _advisory_scan_lock(session, f"sales-goal:{payload.period}:{uid}:{did}")
    existing = (await session.scalars(select(SalesTarget).where(
        SalesTarget.period == normalize_period(payload.period), SalesTarget.user_id == uid,
        SalesTarget.department_id == did, SalesTarget.deleted_at.is_(None)).with_for_update()
        .execution_options(populate_existing=True))).first()
    if existing is not None and payload.expected_updated_at is None:
        raise AppError(ErrorCode.VERSION_CONFLICT, "该目标已存在，请刷新后修改", 409)
    row, created, before = await upsert_target(session, user=user, period=payload.period, user_id=uid,
        department_id=did, new_customer_target=existing.new_customer_target if existing else 0,
        repeat_customer_target=existing.repeat_customer_target if existing else Decimal(0),
        sales_target=payload.amount, remark=existing.remark if existing else None,
        expected_updated_at=payload.expected_updated_at, assess_basis=BASIS)
    row.assess_basis = BASIS
    await write_audit(session, operator_id=user.id, action="create" if created else "update",
        business_type="sales_target", business_id=row.id, before=before,
        after={"period": row.period, "user_id": uid, "department_id": did,
               "amount": money(row.sales_target), "assess_basis": BASIS})
    await session.flush()
    return {"id": row.id, "updated_at": row.updated_at.isoformat(), "assess_basis": BASIS}
