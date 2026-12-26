"""按出库单建单日展示聚水潭净业绩，按实际账单及产品成本估算毛利。"""
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from sqlalchemy import select

from app.core.errors import AppError, ErrorCode
from app.core.data_scope import scoped_owner_ids
from app.modules.customer.model import Customer
from app.modules.customer.visibility import customer_scope_clause_from
from .contribution import customer_contribution
from app.modules.order.jst_freight import matches
from app.modules.shipment.outbound_cost import actual_web_totals, closed_day, fee_codes, zero_cost_sale
from .return_difference import render_differences
from .return_cost import apply_after_sales, outbound_total
from app.modules.shipment.model import JstFreightBill, JstShipment
from app.modules.shipment.service import (
    _board_amounts, _board_created_column, _board_date_filters, _board_filters,
    _board_ids, _board_source, _board_time, _missing_board_dates, _prepare_board_read,
)
from app.modules.user.model import User


async def billed_fees(session, ships):
    bills = {}
    for offset in range(0, len(ships), 3000):
        batch = ships[offset:offset+3000]
        bills.update({b.io_id: b for b in (await session.scalars(select(JstFreightBill).where(
            _board_ids(session, JstFreightBill.io_id, [s.io_id for s in batch])))).all()})

    fees = {s.id: bills[s.io_id].amount if s.io_id in bills and matches(s, bills[s.io_id]) else None
            for s in ships}
    return fees


async def financials(session, ships, load, *, load_costs=None, external=None, **options):
    from .profit_source import verified
    from .manual_cost import adjust_costs

    from .external_orders import tagged, external_rows
    receipts = {}
    if any(tagged(s) for s in ships):
        options["external_receipts"] = receipts
    reports = await verified(session, ships)
    pending = [s for s in ships if s.id not in reports]
    if pending:
        net, first, refunds = await load(session, pending)
        if options.get('differences') is None:
            options['differences'] = {}
        costs, fees, personal = await (load_costs or shipment_costs)(session, pending, **options)
        adjustments = await adjust_costs(session, pending, costs, net, refunds, personal)
    else:
        net, first, refunds = {}, {}, {}
        costs, fees, personal, adjustments = {}, {}, {}, {}
    direct = [s for s in ships if s.id in reports]
    fees.update(await billed_fees(session, direct))
    for ship in direct:
        sid = ship.id
        row = reports[sid]
        first[ship.o_id] = sid
        net[sid], refunds[sid], costs[sid] = row['net'], row['refund'], row['cost']
        if fees[sid] is not None and options.get('billed_main') is not None:
            options['billed_main'].add(sid)
    differences = options.get('differences') or {}
    candidates = [s for s in pending if s.id in differences
                  and (differences[s.id].get('company_ok') or differences[s.id].get('eligible') and net.get(s.id) == 0)
                  and costs.get(s.id) is None and net.get(s.id) is not None
                  and refunds.get(s.id) == differences[s.id]['refund']
                  and first.get(s.o_id, s.id) == s.id]
    if candidates:
        matched = await verified(session, candidates, returns=differences)
        for sid, row in matched.items():
            if net[sid] + row['adjustment'] != row['net']:
                continue
            reports[sid] = row
            net[sid] = row['net']
            costs[sid] = row['cost']
    if "external_receipts" in options:
        rows = await external_rows(session, ships, net, costs, reports, receipts)
        if external is not None:
            external.extend(rows)
    # 公司采用发货报表，保留核验前的业务员金额和成本。
    company = [s for s in pending if s.id not in reports
               and refunds.get(s.id) and net.get(s.id) is not None
               and (costs.get(s.id) is None or costs[s.id] <= 0)
               and first.get(s.o_id, s.id) == s.id]
    if company:
        matched = await verified(session, company, company_refunds=refunds)
        for sid, row in matched.items():
            if costs.get(sid) == 0 and not row.get('other_income'):
                continue
            if net[sid] + row['adjustment'] != row['net']:
                continue
            personal.setdefault(sid, (costs.get(sid), fees.get(sid)))
            reports[sid] = dict(row, company_return=True, reason=(
                "退回成本高于发货成本，采用聚胜算商品毛利" if row['cost'] < 0 else "退货及退款已核对，采用聚胜算商品毛利"))
            costs[sid], net[sid] = row['cost'], row['net']
        if external is not None and "external_receipts" in options:
            resolved = {str(s.o_id): reports[s.id] for s in company if s.id in reports}
            for item in rows:
                if item['orders'] == [item['root']] and item['root'] in resolved:
                    result = resolved[item['root']]
                    item.update(cost=str(result['cost']), net=str(result['net']), review=False)
    from .profit_source import monthly_return_reports
    monthly = [s for s in pending if s.id not in reports and net.get(s.id) == 0
               and s.pay_amount is None and '月结（业务用）' in (s.labels or '')
               and '拼多多' in (s.shop_name or '') and not tagged(s)]
    if monthly:
        for sid, row in (await monthly_return_reports(session, monthly)).items():
            personal.setdefault(sid, (costs.get(sid), fees.get(sid)))
            reports[sid] = row
            costs[sid] = row['cost']
    from .profit_source import verified_supply_sales
    supply = [s for s in pending if costs.get(s.id) is None and s.id not in reports
              and net.get(s.id) and not refunds.get(s.id) and first.get(s.o_id, s.id) == s.id]
    for sid, row in (await verified_supply_sales(session, supply)).items():
        if net[sid] == row['net']:
            personal.setdefault(sid, (None, fees.get(sid)))
            reports[sid] = dict(row, company_only=True, reason='网页金额与聚胜算发货报表一致')
            costs[sid] = row['cost']
    from .special_orders import excluded_orders
    brushes = await excluded_orders(session)
    for ship in ships:
        if ship.o_id in brushes:
            sid = ship.id
            net[sid] = costs[sid] = Decimal(0)
            for mapping in (refunds, personal, reports, adjustments, differences):
                mapping.pop(sid, None)
    return net, first, refunds, costs, fees, personal, adjustments, reports


async def shipment_costs(session, ships, *, service_estimates=None, billed_main=None, differences=None, service_links=None, external_receipts=None):
    codes = await fee_codes(session) if ships else set()
    costs = {s.id: None if any(zero_cost_sale(i, codes) for i in (s.raw or {}).get("items") or [])
             else outbound_total(s) for s in ships}
    costs.update(await actual_web_totals(session, ships))
    fees = await billed_fees(session, ships)
    # 缺补发账单会让合计为空，合并前保留主单已匹配账单的标记。
    if billed_main is not None:
        billed_main.update(key for key, fee in fees.items() if fee is not None)
    personal = await apply_after_sales(session, ships, costs, fees, service_estimates=service_estimates,
                                       fee_skus=codes, differences=differences,
                                       service_links=service_links, external_receipts=external_receipts)
    # Keep today's sales visible, but withhold both customer and owner margins.
    for ship in ships:
        if not closed_day(ship):
            costs[ship.id] = None
            personal.pop(ship.id, None)
    return costs, fees, personal


async def margin_report(session, *, date_from: date, date_to: date, user, customer_id: int | None = None, order_view: bool = False) -> dict:
    if date_from > date_to or date_to == date.max:
        raise AppError(ErrorCode.PARAM_ERROR, "请检查统计日期", 422)
    period = {"date_from": date_from.isoformat(), "date_to": date_to.isoformat()}
    start = datetime.combine(date_from, time.min)
    end = datetime.combine(date_to + timedelta(days=1), time.min)
    owners = await scoped_owner_ids(session, user)
    await _prepare_board_read(session)
    scope = _board_filters(owners, joined_order=True)
    source = _board_source()
    if order_view:
        from app.modules.order.jst_order_store import shipment_candidate_ids, shipment_order_key
        from .customer_orders import customer_orders
        visible = select(Customer.id).where(Customer.id == customer_id, Customer.deleted_at.is_(None))
        clause = customer_scope_clause_from(owners)
        if clause is not None:
            visible = visible.where(clause)
        if not customer_id or not user.has("customer:view") or not await session.scalar(visible):
            raise AppError(ErrorCode.NOT_FOUND, "客户不存在或无权查看", 404)
        # 连同同一原单的其他可见批次一起核算，在返回前再按客户筛选。
        key = shipment_order_key()
        roots = select(key.label("root")).select_from(source).where(
            *scope, JstShipment.customer_id == customer_id, *_board_date_filters(start, end)
        ).correlate(None).distinct().cte()
        root_ids = select(roots.c.root)
        related = JstShipment.o_id.in_(shipment_candidate_ids(root_ids)) & key.in_(root_ids)
        scope.append((JstShipment.customer_id == customer_id) | related)
    from . import margin_store
    stmt = select(JstShipment).select_from(source).where(*scope, *_board_date_filters(start, end))
    if not order_view and await margin_store.available(session):
        ships, live, saved = await margin_store.load(session, stmt, customer_id)
    else:
        ships = (await session.scalars(stmt.order_by(JstShipment.id))).all()
        live, saved = ships, []
    from app.modules.shipment.service import daily_fee_ids
    excluded = await daily_fee_ids(session, live)
    if excluded:
        ships = [s for s in ships if s.id not in excluded]
        live = [s for s in live if s.id not in excluded]
    if order_view and not ships:
        return await customer_orders(session, [], [], customer_id, owners, user)
    customer_ids = {s.customer_id for s in ships if s.customer_id}
    owner_ids = {s.sales_owner_id for s in ships if s.sales_owner_id}
    names = {}
    if customer_ids and hasattr(user, "has") and user.has("customer:view"):
        stmt = select(Customer.id, Customer.name).where(
            Customer.id.in_(customer_ids), Customer.deleted_at.is_(None))
        scope_filter = customer_scope_clause_from(owners)
        if scope_filter is not None:
            stmt = stmt.where(scope_filter)
        names = dict((await session.execute(stmt)).all())
    if customer_id is not None and customer_id not in names:
        raise AppError(ErrorCode.NOT_FOUND, "当前范围内无该客户的销售明细", 404)
    users = dict((await session.execute(select(User.id, User.name).where(
        User.id.in_(owner_ids)))).all()) if owner_ids else {}
    service_estimates = {} if order_view else None
    billed_main = set() if order_view else None
    differences = {}
    external = []
    # 变更单和明细按当前原单重算。仅凭单号、建单日和币种无法判断历史金额是否修订。
    amounts = await financials(
        session, live, _board_amounts, external=external, service_estimates=service_estimates, billed_main=billed_main,
        differences=differences if customer_id is None else None,
    )
    margin_store.restore(saved, amounts)
    net, first, refunds, costs, fees, personal, _, reports = amounts
    if saved:
        # 已核实没有同单批次、父子单或退回记录，外部订单的归组仅含本批。
        from .external_orders import summarize
        external.extend(summarize((s for s, _ in saved), {}, net, costs, reports, {}))
        external.sort(key=lambda row: (not row["review"], row["root"]))
    customers, sellers, details = {}, {}, []
    missing = owner_missing = waiting = owner_waiting = 0
    # 先在与汇总相同的数据范围内确定整单首批、退款和售后成本，再筛客户。
    # 提前按客户过滤可能让第二批重复计入原单金额。
    for s in ships:
        if customer_id is not None and s.customer_id != customer_id:
            continue
        refund = refunds.get(s.id, Decimal(0))
        later = first.get(s.o_id, s.id) != s.id
        sales = net[s.id] + refund if s.id in net else (Decimal(0) if later else None)
        cost = costs.get(s.id)
        freight = fees[s.id]
        report = reports.get(s.id)
        product = report['product_gross'] if report else (
            None if None in (sales, cost) else sales - refund - cost)
        gross = None if None in (product, freight) else product - freight
        waiting_bill = s.status == 'Confirmed' and product is not None and freight is None
        waiting += int(waiting_bill)
        missing += int(gross is None)
        amounts = dict(sales=sales, cost=cost, freight=freight, refund=refund, gross=gross)
        if customer_id is not None:
            amounts["net_sales"] = sales - refund if sales is not None else None
            details.append(dict(io_id=str(s.io_id), order_id=str(s.o_id) if s.o_id else None,
                                created=(s.raw or {}).get("created"),
                                **{k: format(v, "f") if v is not None else None for k, v in amounts.items()}))
            if report:
                from .profit_source import source_fields
                details[-1]["profit_report"] = source_fields(report)
            if order_view and s.id in service_estimates:
                details[-1]["service_estimate"] = service_estimates[s.id]
                details[-1]["main_billed"] = s.id in billed_main
            continue
        details.append(dict(name=str(s.io_id), count=1, waiting_bill_count=int(waiting_bill), **amounts))
        owner_cost, owner_fee = personal.get(s.id, (cost, freight))
        company_return = report and (report.get('company_return') or report.get('company_only'))
        if company_return:
            sales -= report.get('adjustment', Decimal(0))
        if diff := differences.get(s.id):
            if report and not company_return:
                owner_cost = personal.get(s.id, (None, None))[0]
                sales -= report.get("adjustment", Decimal(0))
            diff["reversed_cost"] = None
            if diff["eligible"] and not later and sales == refund == diff["refund"]:
                owner_cost = Decimal(0)
                diff["reversed_cost"] = diff["original_cost"]
        owner_gross = gross if report and not diff and not company_return else (None if None in (sales, owner_cost, owner_fee)
                       else sales - refund - owner_cost - owner_fee)
        owner_missing += int(owner_gross is None)
        product_gross = product if report and not diff and not company_return else (None if None in (sales, owner_cost) else sales - refund - owner_cost)
        owner_waiting_bill = s.status == 'Confirmed' and product_gross is not None and owner_fee is None
        owner_waiting += int(owner_waiting_bill)
        owner_amounts = dict(amounts, sales=sales, cost=owner_cost, freight=owner_fee, gross=owner_gross,
                             product_gross=product_gross)
        for table, key, label in (
            (customers, s.customer_id, names.get(s.customer_id)),
            (sellers, s.sales_owner_id, users.get(s.sales_owner_id)),
        ):
            # 仅空关联表示未归属。关联存在但无可见档案时不暴露姓名。
            if table is customers and key is not None and key not in names:
                label = "客户档案不可见"
            row = table.setdefault(key, dict(name=label or "未归属", count=0))
            row["count"] += 1
            row["waiting_bill_count"] = row.get("waiting_bill_count", 0) + int(
                owner_waiting_bill if table is sellers else waiting_bill)
            for field, value in (owner_amounts if table is sellers else amounts).items():
                current = row.get(field, Decimal(0))
                row[field] = current + value if current is not None and value is not None else None

    if order_view:
        return await customer_orders(session, ships, details, customer_id, owners, user)
    if customer_id is not None:
        return {"period": period, "customer": {"id": customer_id, "name": names[customer_id]},
                "items": sorted(details, key=lambda r: (r["created"], r["io_id"]), reverse=True)}

    # 只有汇总使用新客数。只需核实当前有权显示名称的客户是否有历史建单。
    old = set((await session.scalars(select(JstShipment.customer_id).select_from(source).where(
        *scope, JstShipment.customer_id.in_(names.keys()), _board_created_column() < _board_time(start),
        _board_created_column() > "").distinct())).all()) if names else set()
    new = sorted(names.keys() - old)

    def render(rows):
        result = []
        for row in rows:
            rate = round(row["gross"] / row["sales"], 4) if row["sales"] and row["gross"] is not None else None
            result.append({**{k: float(v) if isinstance(v, Decimal) else v for k, v in row.items()},
                           "margin_rate": float(rate) if rate is not None else None})
        return sorted(result, key=lambda r: (r["gross"] is not None, r["gross"] or 0), reverse=True)

    from app.modules.order.review_reasons import review_reasons
    return {
        # 命中的独立单已排除售后与撤销发货，只有实时核算的单据可能有待核实原因。
        "review_reasons": await review_reasons(session, live, owners) if hasattr(user, "has") and user.has("order:view") else [],
        "external_orders": external,
        # 退货的分批查询顺序随命中情况变化，按出库记录固定顺序。
        "return_differences": await render_differences(session, [
            row for _, row in sorted(differences.items()) if row.get("mismatch", True)
        ], user, owners),
        "contribution": customer_contribution(customers, names, ships, net, first),
        "period": period,
        "shipment_count": len(ships), "missing_margin_count": missing,
        "owner_missing_margin_count": owner_missing,
        "waiting_bill_count": waiting, "owner_waiting_bill_count": owner_waiting,
        "missing_created_count": await _missing_board_dates(session, owners),
        "new_customer_count": len(new),
        "new_customers": [{"id": cid, "name": names[cid]} for cid in new[:20]],
        "refund_total": float(sum(refunds.values())),
        "by_customer": render(customers.values()), "by_owner": render(sellers.values()),
        "by_shipment": render(details)[:50],
        "note": "按出库单建单日统计，含待出库。原单应付和已确认售后归首张有效单，退货冲回成本，换货和补发成本及运费计入原单。毛利＝销售－退款－商品净成本－实际账单运费。已出库且只缺运费账单时显示待对账，缺销售金额或商品成本时需核实。新客户按首次有效建单计算",
    }
