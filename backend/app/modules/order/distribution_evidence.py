"""Verified order lines for price checks only. Never overwrite payments or stock."""
import re
from collections import defaultdict
from datetime import datetime, UTC
from decimal import Decimal
from openpyxl import load_workbook
from sqlalchemy import select

from app.core.timebase import BUSINESS_TZ
from app.modules.erp.collection import record_digest
from app.modules.integration.model import ExternalRecord as Fact
from app.modules.shipment.model import JstShipment as Ship, JstShipmentItem as Item
from .jst_paid import paid_value, exported_supply_totals, SYSTEM
from .jst_order_store import JstOrder

KIND = 'supply_price_export'
FIELDS = '内部订单号 店铺编号 下单时间 应付金额 运费 币种 订单类型 商品编码 数量 商品单价 商品金额 是否赠品 原组合装商品编码'.split()


def read_lines(path, expected):
    book = load_workbook(path, read_only=True, data_only=False)
    try:
        result = defaultdict(list)
        matches = 0
        for sheet in book:
            rows = sheet.iter_rows(values_only=True)
            header = next(rows, ())
            if not all(header.count(k) == 1 for k in FIELDS):
                continue
            matches += 1
            for row in rows:
                if not any(v is not None for v in row):
                    continue
                line = dict(zip(header, row))
                key = str(line['内部订单号']).strip()
                if not key.isdecimal() or int(key) not in expected:
                    raise ValueError('核价导出含范围外订单')
                if str(line['币种'] or '').strip().upper() not in ('', 'CNY', '人民币', 'RMB'):
                    raise ValueError('核价仅支持人民币')
                result[int(key)].append(line)
        if matches != 1 or set(result) != set(expected):
            raise ValueError('核价明细表或订单范围不完整')
        return result
    finally:
        book.close()


def sale_quantities(raw, physical):
    """Group components by the original sale line, never by dividing a kit price."""
    lines = (raw or {}).get('items') or []
    if not any(line.get('combine_sku_id') for line in lines):
        return physical
    components, sold, kits = defaultdict(Decimal), defaultdict(Decimal), {}
    for line in lines:
        sku, qty = line.get('sku_id'), paid_value(line.get('qty'))
        if not sku or not qty:
            return
        components[sku] += qty
        kit = line.get('combine_sku_id')
        if not kit:
            sold[sku] += qty
            continue
        key, count = line.get('oi_id'), paid_value(line.get('combine_sku_qty'))
        if not key or not count or kits.setdefault(key, (kit, count)) != (kit, count):
            return
    if components != physical:
        return
    for kit, count in kits.values():
        sold[kit] += count
    return sold


def direct_supply_line(ship, api):
    """A source bundle label alone does not make an independent supply line a kit."""
    raw = ship.raw or {}
    lines, items = raw.get('items') or [], api.get('items') or []
    if (len(lines) != 1 or len(items) != 1 or '供销Plus' not in (ship.order_type or '')
            or str(raw.get('currency') or '').strip().upper() not in ('','CNY','RMB','人民币')
            or str(api.get('shop_id')) != ship.shop_id or api.get('is_merge') or api.get('merged_split')
            or api.get('original_order_id') or api.get('unsupported_currency')
            or api.get('currency') not in (None, 'RMB', 'CNY')):
        return False
    line, item = lines[0], items[0]
    qty, price = paid_value(item.get('quantity')), paid_value(item.get('price'))
    if (not qty or not price or not item.get('sku') or not item.get('bundle')
            or item['sku'] == item['bundle'] or item.get('gift') not in (False, 0, '0')
            or line.get('combine_sku_id') or line.get('combine_sku_qty')
            or line.get('sku_id') != item['sku'] or paid_value(line.get('qty')) != qty
            or not line.get('oi_id')):
        return False
    fee = paid_value(api.get('freight'))
    if fee is None and api.get('freight') not in (None, ''):
        return False
    if paid_value(api.get('amount')) != price * qty + (fee or 0):
        return False
    if api.get('web_supply_line'):
        if (api.get('web_supply_line') != [str(ship.io_id), str(line['oi_id'])]
                or api.get('freight') is None):
            return False
    else:
        refs = api.get('fulfillment_lines') or []
        if (api.get('status') != 'Sent' or len(refs) != 1 or refs[0].get('type') != 'normal'
                or str(refs[0].get('oi_id')) != str(line['oi_id']) or refs[0].get('sku') != item['sku']
                or paid_value(refs[0].get('quantity')) != qty):
            return False
    for field, expected in [('sale_price', price), ('sale_amount', price * qty)]:
        if api.get('web_supply_line') and line.get(field) is None:
            continue
        if paid_value(line.get(field)) != expected:
            return False
    return True


def verified(lines, shop, quantities, due, estimate):
    items = []
    counts = defaultdict(Decimal)
    first = lines[0]
    fee = paid_value(first['运费'])
    if due is None or not first['下单时间']:
        return
    try:
        ordered = datetime.fromisoformat(str(first['下单时间']).replace('/', '-'))
    except ValueError:
        return
    if not ordered.tzinfo:
        ordered = ordered.replace(tzinfo=BUSINESS_TZ)
    for line in lines:
        if (str(line['店铺编号']).strip() != shop or paid_value(line['应付金额']) != due
                or (fee is None and str(line['运费'] or '').strip() not in ('', '-', '—'))
                or paid_value(line['运费']) != fee or line['下单时间'] != first['下单时间']
                or line['原组合装商品编码']):
            return
        sku = str(line['商品编码'] or '').strip()
        qty, price, amount = [paid_value(line[k]) for k in ('数量','商品单价','商品金额')]
        gift = str(line['是否赠品']).strip()
        if (not sku or not qty or price is None or amount is None or abs(qty*price-amount) > Decimal('0.01')
                or gift not in ('是','否','0','1','True','False')):
            return
        counts[sku] += qty
        items.append(dict(sku=sku, quantity=str(qty), price=str(price), gift=gift in ('是','1','True')))
    if counts != quantities:
        return
    estimated = None
    if estimate and '_jt_cell_orderProfit' in estimate.get('field', '').split():
        match = re.fullmatch(r'(-?\d+(?:\.\d+)?)\((\d+(?:\.\d+)?)-(\d+(?:\.\d+)?)-(\d+(?:\.\d+)?)\)', estimate.get('formula', ''))
        if match:
            profit, base, cost, value = map(Decimal, match.groups())
            if value > 0 and base == due and abs(base - cost - value - profit) <= Decimal('0.01'):
                estimated = str(value)
    return dict(shop_id=shop, ordered_at=ordered.isoformat(), freight=str(fee) if fee is not None else None, estimated_freight=estimated,
                amount=str(due), items=items, channel='供销分销')


CHECK = 'supply_price_check'


async def lookup(session, roots, *, kind=KIND):
    if not roots:
        return {}
    return {int(r.external_id):r.payload for r in await session.scalars(select(Fact).where(
        Fact.system_type == SYSTEM, Fact.shop_id == '*', Fact.object_type == kind,
        Fact.currency == 'CNY', Fact.external_id == Fact.dedupe_key,
        Fact.external_id.in_([str(k) for k in roots])))}


def matches_kit(kit, io, raw):
    """A replaced shipment or changed component list invalidates the match."""
    actual = defaultdict(Decimal)
    for line in (raw or {}).get('items') or []:
        n = paid_value(line.get('qty'))
        if not n or line.get('combine_sku_id') or not line.get('sku_id'):
            return False
        actual[line['sku_id']] += n
    return bool(actual) and str(io) == kit['io_id'] and actual == {
        k: Decimal(q)*Decimal(kit['quantity']) for k,q in kit['components'].items()}


async def catalog_kit(session, lines, ship, physical, api):
    """Only a complete shipment of one explicit kit SKU can use the catalog fallback."""
    from app.modules.product.model import Sku, SkuBundleComponent as Part

    code = str(lines[0]['商品编码'] or '').strip()
    if (not code or not physical or code in physical or api.get('is_split') or api.get('is_merge')
            or api.get('merged_split') or any(i.get('combine_sku_id') for i in (ship.raw or {}).get('items') or [])
            or any(r['原组合装商品编码'] or str(r['商品编码']).strip() != code
                   or str(r['是否赠品']).strip() not in ('否', '0', 'False') for r in lines)):
        return
    units = [paid_value(r['数量']) for r in lines]
    if any(not n or n != n.to_integral_value() for n in units):
        return
    if api:
        if str(api.get('shop_id')) != ship.shop_id or api.get('status') != 'Sent':
            return
        original = api.get('items') or []
        if any(i.get('sku') != code or i.get('bundle') or i.get('gift') not in (None, False, '0')
               for i in original):
            return
        from collections import Counter
        if Counter((paid_value(i.get('quantity')), paid_value(i.get('price'))) for i in original) != Counter(
                (n, paid_value(r['商品单价'])) for n, r in zip(units, lines)):
            return
    parts = dict((await session.execute(select(Part.component_code, Part.quantity)
        .join(Sku, Sku.id == Part.bundle_sku_id).where(
            Sku.sku_code == code, Sku.jst_bundle_code == code, Sku.deleted_at.is_(None),
            Sku.jst_id.is_(None), Sku.jst_enabled == 1))).all())
    count = sum(units)
    if not parts or any(q <= 0 for q in parts.values()) or physical != {k:q*count for k,q in parts.items()}:
        return
    kit = dict(sku=code, quantity=str(count), io_id=str(ship.io_id),
               components={k:str(q) for k,q in parts.items()})
    return kit if matches_kit(kit, ship.io_id, ship.raw) else None


def checked_item(ship, api, proof):
    """Revalidate a price-only export against today's snapshot and physical shipment."""
    raw = ship.raw or {}
    items, exported = api.get('items') or [], proof.get('items') or []
    if (len(items) != 1 or len(exported) != 1 or proof.get('io_id') != str(ship.io_id)
            or api.get('status') != 'Sent' or '供销Plus' not in (ship.order_type or '')
            or any(api.get(k) for k in ('is_merge','merged_split','original_order_id',
                                         'service_parent_id','unsupported_currency'))
            or api.get('currency') not in (None, 'RMB', 'CNY')
            or str(raw.get('currency') or '').strip().upper() not in ('','CNY','RMB','人民币')
            or str(api.get('shop_id')) != ship.shop_id or proof.get('shop_id') != ship.shop_id
            or paid_value(api.get('freight')) != 0 or paid_value(proof.get('freight')) != 0):
        return
    item, sale = items[0], exported[0]
    sku, qty, price = sale.get('sku'), paid_value(sale.get('quantity')), paid_value(sale.get('price'))
    if (not sku or not qty or not price or sale.get('gift') is not False
            or item.get('gift') not in (None, False, '0') or item.get('sku') != sku
            or paid_value(item.get('quantity')) != qty
            or (item.get('price') is not None and paid_value(item['price']) != price)
            or paid_value(api.get('amount')) != qty * price or paid_value(proof.get('amount')) != qty * price):
        return
    kit = proof.get('catalog_kit')
    if kit:
        if (not api.get('is_split') and not api.get('split_receipt') and not item.get('bundle')
                and kit['sku'] == sku and paid_value(kit['quantity']) == qty and matches_kit(kit, ship.io_id, raw)):
            return sale
        return
    lines = raw.get('items') or []
    label = proof.get('source_bundle')
    if len(lines) != 1 or not label or label == sku or item.get('bundle') not in (None, '', label):
        return
    line = lines[0]
    if (not line.get('oi_id') and not line.get('combine_sku_id') and not line.get('combine_sku_qty')
            and line.get('sku_id') == sku and paid_value(line.get('qty')) == qty
            and paid_value(line.get('sale_price')) == price and paid_value(line.get('sale_amount')) == qty * price):
        return sale


async def price_check(session, line, ship, physical, api):
    if len(api.get('items') or []) != 1 or paid_value(line['商品金额']) != paid_value(api.get('amount')):
        return
    label = str(line['原组合装商品编码'] or '').strip()
    kit = None
    if not label:
        original = api['items'][0]
        if original.get('price') is not None:
            return
        # Fill only a missing unit price for the catalog comparison, never edit the snapshot.
        kit = await catalog_kit(session, [line], ship, physical,
                                dict(api, items=[dict(original, price=line['商品单价'])]))
        if not kit:
            return
        physical = {kit['sku']: Decimal(kit['quantity'])}
    proof = verified([{**line, '原组合装商品编码': None}], ship.shop_id, physical, paid_value(api.get('amount')), None)
    if proof:
        proof.update(io_id=str(ship.io_id), source_bundle=label, catalog_kit=kit)
        if checked_item(ship, api, proof):
            return proof


async def ingest(session, path, expected, estimates, *, dry=False):
    groups = read_lines(path, expected)
    dues = await exported_supply_totals(session, set(groups))
    orders = {o.order_id:o.payload for o in await session.scalars(select(JstOrder).where(JstOrder.order_id.in_(expected)))}
    ships = defaultdict(list)
    for ship in await session.scalars(select(Ship).where(Ship.o_id.in_(expected), Ship.status=='Confirmed')):
        ships[ship.o_id].append(ship)
    quantities = defaultdict(lambda: defaultdict(Decimal))
    for oid, code, qty in await session.execute(select(Ship.o_id, Item.sku_id, Item.qty).join(
            Item, Item.shipment_id == Ship.id).where(Ship.o_id.in_(expected), Ship.status=='Confirmed')):
        quantities[oid][code] += qty or 0
    now = datetime.now(UTC)
    saved = set()
    existing = await lookup(session, expected)
    checks = await lookup(session, expected, kind=CHECK)
    for oid, lines in groups.items():
        rows = ships[oid]
        if len(rows)!=1 or '供销Plus' not in (rows[0].order_type or ''):
            continue
        api = orders.get(oid) or {}
        if (str((rows[0].raw or {}).get('currency') or '').strip().upper() not in ('','CNY','RMB','人民币')
                or any('供销' not in str(row['订单类型']) for row in lines)):
            continue
        if (api.get('unsupported_currency') or api.get('original_order_id')
                or api.get('currency') not in (None, 'RMB', 'CNY')
                or api.get('status') in ('Cancelled','SentCancelled','Delete','Merged')):
            continue
        due = paid_value(api.get('amount'))
        web_due = dues.get(oid, (None,None))[1]
        if due is not None and web_due is not None and due != web_due:
            continue
        sold = sale_quantities(rows[0].raw, quantities[oid])
        kit = None
        if sold and any(str(r['商品编码']).strip() not in sold for r in lines):
            kit = await catalog_kit(session, lines, rows[0], quantities[oid], api)
            if kit:
                sold = {kit['sku']: Decimal(kit['quantity'])}
        payload = verified(lines, rows[0].shop_id, sold, due if due is not None else web_due,
                           estimates.get(str(oid)))
        if not payload and not api and len(lines) == 1 and lines[0]['原组合装商品编码'] and sold:
            # The original bundle code is retained and rechecked against the shipment at read time.
            line = lines[0]
            raw_items = (rows[0].raw or {}).get('items') or []
            if (len(raw_items) == 1 and str(line['是否赠品']).strip() in ('否','0','False')
                    and paid_value(line['商品金额']) == web_due and paid_value(line['运费']) == 0):
                candidate = verified([{**line, '原组合装商品编码': None}], rows[0].shop_id,
                                     sold, web_due, estimates.get(str(oid)))
                if candidate:
                    candidate['items'][0]['bundle'] = str(line['原组合装商品编码']).strip()
                    candidate['web_supply_line'] = [str(rows[0].io_id), str(raw_items[0].get('oi_id'))]
                    if direct_supply_line(rows[0], candidate):
                        payload = candidate
        kind = KIND
        if not payload and api and len(lines) == 1 and oid not in existing:
            payload = await price_check(session, lines[0], rows[0], quantities[oid], api)
            kind = CHECK
            if oid in checks and not checked_item(rows[0], api, checks[oid]):
                continue
        if not payload:
            continue
        if kit:
            payload['catalog_kit'] = kit
        payload['file_name'] = path.name
        if payload['estimated_freight'] is not None:
            payload['estimate_source'] = estimates[str(oid)]['formula']
        record = dict(system_type=SYSTEM, shop_id='*', object_type=kind, external_id=str(oid),
                      dedupe_key=str(oid), currency='CNY', payload=payload, first_seen_at=now, last_seen_at=now)
        if not dry and oid not in (checks if kind == CHECK else existing):
            session.add(Fact(**record, raw_digest=record_digest(record)))
        saved.add(oid)
    if not dry:
        await session.flush()
    return saved
