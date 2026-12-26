"""客户档案中的商品成交汇总。仅读商品行，不分摊整单运费、优惠或退款。"""
from collections import defaultdict
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_UP
from types import SimpleNamespace

from sqlalchemy import case, func, or_, select

from app.core.data_scope import scoped_owner_ids
from app.core.errors import AppError, ErrorCode
from app.core.money import jst_line_matches
from app.modules.order.distribution_evidence import direct_supply_line, lookup, matches_kit, sale_quantities
from app.modules.order.jst_order_store import JstOrder
from app.modules.order.jst_quotes import quantities
from app.modules.product.model import Sku
from app.modules.shipment.model import AMOUNT_VERIFIED, JstShipment
from app.modules.shipment.outbound_cost import daily_fee_item, fee_codes, number
from app.modules.shipment.service import BOARD_VOID_STATUSES, VOID_STATUSES, _board_date_filters, _board_filters, _board_ids

from .customer_orders import _amount_text, is_distribution_shipment, order_sale_items
from .special_orders import excluded_orders


_BATCH = 1200


@dataclass(slots=True)
class Sale:
    code: str
    name: str | None
    qty: Decimal
    price: Decimal | None
    amount: Decimal | None


def _sale(code, name, qty, price, amount=None):
    """有明示行金额时核对后采用。缺价和不一致的行保留销量，不填零。"""
    price = number(price)
    if not price or price != price.quantize(Decimal("0.0001")):
        return Sale(code, name, qty, None, None)
    if amount in (None, ""):
        value = (price * qty).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    else:
        value = number(amount)
        if value is None or not jst_line_matches(qty, price, value):
            return Sale(code, name, qty, None, None)
    return Sale(code, name, qty, price, value)


def _gift(item):
    return item.get("gift") not in (False, 0, "0", None)


def _order_lines(group, payload, physical, sold):
    """原单按实际售出 SKU 计一次。只有整组可见、数量相符时才能取原单。"""
    items = payload.get("items") or []
    if (not items or payload.get("is_split") or payload.get("original_order_id")
            or payload.get("merged_split") or payload.get("is_merge")
            or any(payload.get("shop_id") and str(payload["shop_id"]) != s.shop_id for s in group)):
        return None
    if len(group) == 1 and direct_supply_line(group[0], payload):
        items = [{**items[0], "bundle": None}]
    refs = payload.get("fulfillment_lines") or []
    excluded = {r.get("sku") for r in refs if r.get("type") == "no_deliver"}
    items = [i for i in items if i.get("sku") not in excluded]
    bundles = {i["bundle"] for i in items if i.get("bundle")}
    if not bundles:
        counts = quantities((i.get("sku"), i.get("quantity")) for i in items)
        # 聚水潭原单只列组合装，出库则可能仅列拆开的实物子件。
        if not counts:
            return None
        if counts != sold:
            kit = payload.get("catalog_kit")
            explicit = (len(items) == len(refs) == 1 and refs[0].get("type") == "combine"
                        and quantities([(refs[0].get("sku"), refs[0].get("quantity"))]) == counts)
            verified = (kit and len(group) == 1 and matches_kit(kit, group[0].io_id, group[0].raw)
                        and quantities([(kit["sku"], kit["quantity"])]) == counts)
            if sold != physical or counts.keys() & physical.keys() or not (explicit or verified):
                return None
        return [_sale(str(i["sku"]).strip(), i.get("name"), Decimal(str(i["quantity"])),
                      i.get("price"), i.get("amount")) for i in items if not _gift(i)]

    # 原单同时提供父行和子件时，父行单价不能与子件分摊价重复累加。
    parts = [i for i in items if i.get("bundle") or i.get("sku") not in bundles]
    if quantities((i.get("sku"), i.get("quantity")) for i in parts) != physical:
        return None
    parents = [i for i in items if not i.get("bundle") and i.get("sku") in bundles]
    if len(parents) != len(bundles) or len({i["sku"] for i in parents}) != len(bundles):
        return None
    lines = []
    for item in items:
        code = item.get("sku")
        if item.get("bundle") or _gift(item):
            continue
        qty = number(item.get("quantity"))
        if code in bundles:
            if sold != physical:
                if qty and qty != sold.get(code):
                    return None
                qty = sold.get(code)
            elif qty:
                # 原单父行件数应与各组件件数相符，不能用整单数量放大部分发货。
                children = [i for i in parts if i.get("bundle") == code]
                if any(Decimal(str(i["quantity"])) % qty for i in children):
                    return None
            else:
                # 聚水潭有时把父行数量记为 0，须由子件合计和整套单价相互印证。
                children = [i for i in parts if i.get("bundle") == code]
                restored = order_sale_items([item, *children])
                if not restored or any(number(i.get("price")) is None or not number(i.get("quantity"))
                                       for i in children):
                    return None
                qty = number(restored[0]["qty"])
                unit = number(item.get("price"))
                if not qty or not unit or qty * unit != sum(number(i["price"]) * number(i["quantity"]) for i in children):
                    return None
        if not qty:
            return None
        amount = item.get("amount")
        if code in bundles and not number(item.get("quantity")) and number(amount) == 0:
            amount = None
        lines.append(_sale(code, item.get("name"), qty, item.get("price"), amount))
    return lines


def _lines(group, payload):
    if any(not (s.raw or {}).get("items") for s in group):
        return None
    raw = [i for s in group for i in s.raw["items"]]
    physical = quantities((i.get("sku_id"), i.get("qty")) for i in raw)
    if not physical:
        return None
    sold = sale_quantities({"items": raw}, physical)
    if not sold:
        return None
    original = _order_lines(group, payload, physical, sold)
    if original is not None:
        return original
    # 不能核对原单时只看本次可见的出库行，不取父单或其他批次的价格。
    if (any(_gift(i) or i.get("bundle") for i in payload.get("items") or [])
            or payload.get("catalog_kit")
            or any(r.get("type") == "combine" for r in payload.get("fulfillment_lines") or [])):
        return None
    result = []
    for ship in group:
        for i in ship.raw["items"]:
            if i.get("combine_sku_id") or i.get("is_gift") is True:
                continue
            result.append(_sale(str(i["sku_id"]).strip(), i.get("name"), Decimal(str(i["qty"])),
                                i.get("sale_price") if ship.amount_status == AMOUNT_VERIFIED else None,
                                i.get("sale_amount")))
    # 不用组件分摊价冒充整套成交价。
    for code in {i["combine_sku_id"] for i in raw if i.get("combine_sku_id")}:
        qty = sold[code] - sum(line.qty for line in result if line.code == code)
        result.append(Sale(code, None, qty, None, None))
    return result


async def _shipment_batches(session, stmt):
    """按原单聚集的流式结果。一个原单的出库批次始终一起核对。"""
    stmt = stmt.execution_options(yield_per=_BATCH)
    if hasattr(session, "stream"):
        result = await session.stream(stmt)
        try:
            async for rows in result.partitions(_BATCH):
                yield rows
        finally:
            await result.close()
    else:
        # 隔离测试的同步 SQLite 适配器。
        for rows in (await session.execute(stmt)).partitions(_BATCH):
            yield rows


async def _sales_query(session, customer_id, owners, start, end, *, projected=False):
    """一次汇总范围内和整单的出库批次，只在最后一批上挂载已核实的原单。"""
    ship = JstShipment
    visible = select(ship.id, ship.o_id).where(
        ship.customer_id == customer_id, *_board_filters(owners), *_board_date_filters(start, end)
    )
    excluded = await excluded_orders(session)
    if excluded:
        visible = visible.where(or_(ship.o_id.is_(None), ~_board_ids(session, ship.o_id, excluded)))
    visible = visible.cte()
    if projected:
        from .customer_sales_store import sales_with_projection
        return sales_with_projection(visible, owners)
    return _live_rows(visible, owners)


def _live_rows(visible, owners):
    ship = JstShipment
    # 每张有效出库单都在可见集合中，才允许取原单明细。跨客户、跨期也按此规则。
    active = ship.status.notin_(BOARD_VOID_STATUSES)
    complete = func.count().filter(active) == func.count(visible.c.id)
    if owners is not None:
        # 同 order_owners_stmt，SentCancelled 也要参与原单权限核验。
        assigned = ship.status.notin_(VOID_STATUSES)
        owner = ship.sales_owner_id
        complete &= (func.count(owner.distinct()).filter(assigned) == 1)
        complete &= func.min(owner).filter(assigned).in_(owners)
    scope = (select(ship.o_id, func.max(visible.c.id).label("last_id"), complete.label("complete"))
             .select_from(ship).outerjoin(visible, visible.c.id == ship.id)
             .where(ship.o_id.in_(select(visible.c.o_id)), ship.o_id != 0)
             .group_by(ship.o_id).subquery())
    # 仅对部分可见的原单取币种，不取交易商品及其单价。
    partial = scope.c.complete.is_not(True)
    return (select(ship.id, ship.o_id, ship.io_id, ship.shop_id, ship.order_type,
                   ship.drp_co_id_from, ship.amount_status, ship.q_currency, ship.raw["items"],
                   scope.c.complete, JstOrder.order_id, case((scope.c.complete, JstOrder.payload)),
                   case((partial, JstOrder.payload["currency"].as_string())),
                   case((partial, JstOrder.payload["unsupported_currency"].as_boolean())))
            .select_from(ship).join(visible, visible.c.id == ship.id)
            .outerjoin(scope, (scope.c.o_id == ship.o_id) & (scope.c.last_id == ship.id))
            .outerjoin(JstOrder, (scope.c.last_id.is_not(None)) & (JstOrder.order_id == ship.o_id))
            .order_by(ship.o_id.desc(), ship.id.desc()))


async def _groups(session, stmt, accept_summary=None):
    grouped, payloads, missing = defaultdict(list), {}, set()
    async with aclosing(_shipment_batches(session, stmt)) as stream:
        async for rows in stream:
            for row in rows:
                if accept_summary is not None:
                    if row[-1] is not None:
                        accept_summary(row[-1])
                        continue
                    row = row[:-1]
                (sid, oid, io_id, shop_id, kind, drp, status, currency, items,
                 complete, order_id, payload, order_currency, unsupported) = row
                _check_currency(currency)
                key = oid or ("io", sid)
                if len(grouped) >= _BATCH and key not in grouped:
                    payloads.update(await lookup(session, missing))
                    yield grouped, payloads
                    grouped, payloads, missing = defaultdict(list), {}, set()
                if complete:
                    if order_id is None:
                        missing.add(oid)
                    else:
                        payloads[oid] = payload
                elif order_id is not None:
                    _check_currency(order_currency, unsupported)
                grouped[key].append(SimpleNamespace(
                    id=sid, o_id=oid, io_id=io_id, shop_id=shop_id, order_type=kind, drp_co_id_from=drp,
                    amount_status=status, raw={"currency": currency, "items": items},
                ))
    if grouped:
        payloads.update(await lookup(session, missing))
        yield grouped, payloads


@dataclass(slots=True)
class _Product:
    name: str | None = None
    latest: tuple = ()
    levels: dict = field(default_factory=dict)

    def add(self, line, latest):
        # 仍优先用有原单号且最近入库的商品名，不能按订单号大小选名称。
        if line.name and latest > self.latest:
            self.name, self.latest = line.name, latest
        previous = self.levels.get(line.price)
        if previous is None:
            self.levels[line.price] = line
        else:
            previous.qty += line.qty
            if line.amount is not None:
                previous.amount += line.amount


def _summary(products, catalog, incomplete):
    rows, total = [], Decimal(0)
    for code, product in products.items():
        name, image = catalog.get(code, (None, None))
        levels = product.levels
        prices = []
        subtotal = Decimal(0)
        for unit in sorted((u for u in levels if u is not None), reverse=True):
            level = levels[unit]
            subtotal += level.amount
            prices.append(dict(price=_amount_text(unit), qty=_amount_text(level.qty), amount=str(level.amount)))
        total += subtotal
        rows.append(dict(code=code, name=name or product.name or code,
                         image=image, qty=_amount_text(sum(s.qty for s in levels.values())),
                         amount=str(subtotal) if prices else None, prices=prices,
                         pending_qty=_amount_text(levels[None].qty) if None in levels else None))
    rows.sort(key=lambda row: (row["amount"] is None, -Decimal(row["amount"] or 0), row["code"]))
    return dict(products=rows, amount=str(total) if any(r["prices"] for r in rows) else None,
                incomplete=incomplete or any(r["pending_qty"] for r in rows))


def _check_currency(currency, unsupported=False):
    if unsupported or str(currency or "").strip().upper() not in ("", "CNY", "RMB", "人民币"):
        raise AppError(ErrorCode.PARAM_ERROR, "产品销售仅支持人民币，请核对聚水潭币种", 422)


async def product_sales(session, *, customer_id, user, date_from, date_to):
    if date_from > date_to or date_to == date.max:
        raise AppError(ErrorCode.PARAM_ERROR, "请检查统计日期", 422)
    start = datetime.combine(date_from, time.min)
    end = datetime.combine(date_to + timedelta(days=1), time.min)
    owners = await scoped_owner_ids(session, user)
    from .customer_sales_store import projection_available
    projected = await projection_available(session)
    stmt = await _sales_query(session, customer_id, owners, start, end, projected=projected)
    fees = await fee_codes(session)
    products, incomplete = defaultdict(lambda: defaultdict(_Product)), set()

    def accept_summary(summary):
        distribution, state, code, name, latest, qty, price, amount = summary
        channel = "distribution" if distribution else "ordinary"
        if state == "currency":
            _check_currency(None, True)
        elif state == "incomplete":
            incomplete.add(channel)
        elif state == "sale" and code not in fees:
            line = Sale(code, name, Decimal(qty), Decimal(price) if price is not None else None,
                        Decimal(amount) if amount is not None else None)
            products[channel][code].add(line, (True, latest))

    async with aclosing(_groups(session, stmt, accept_summary if projected else None)) as batches:
        async for groups, payloads in batches:
            for key, group in groups.items():
                payload = payloads.get(key) or {}
                _check_currency(payload.get("currency"), payload.get("unsupported_currency"))
                channel = "distribution" if any(map(is_distribution_shipment, group)) else "ordinary"
                lines = _lines(group, payload)
                if lines is None:
                    incomplete.add(channel)
                    continue
                latest = (bool(group[0].o_id), group[0].id)
                for line in lines:
                    if not daily_fee_item({"sku_id": line.code, "name": line.name}, fees):
                        products[channel][line.code].add(line, latest)
            del payloads, groups
    catalog = {}
    if user.has("product:view"):
        codes = list({code for channel in products.values() for code in channel})
        for pos in range(0, len(codes), 500):
            rows = await session.execute(select(Sku.sku_code, Sku.name, Sku.source_image_url).where(
                Sku.deleted_at.is_(None), Sku.sku_code.in_(codes[pos:pos + 500])))
            catalog.update({code: (name, image) for code, name, image in rows})
    return {key: _summary(products[key], catalog, key in incomplete) for key in ("ordinary", "distribution")}
