from datetime import timedelta
from decimal import Decimal

import pytest
from app.modules.order.jst_order_read import parse_page
from app.modules.order.jst_order_store import JstOrder, import_orders
from app.modules.order.jst_sales_review import reconcile, save_report
from app.modules.shipment import service
from test_shipment_board import board, _seed, DAY8, DAY9, NOW


def sample():
    orders, report = [], []
    for oid in range(1, 17):
        split = oid <= 2
        ref = 'group' if split else str(oid)
        price = '36.50' if split else '12998.70'
        orders.append(dict(o_id=oid, shop_id=1, order_date='2026-12-06 10:00:00',
            status='Sent', type='普通订单,供销Plus', is_split=split, pay_amount=price,
            paid_amount='12998.70', node=': 胜算订单利润已修改金额为36.5',
            items=[dict(raw_so_id=ref, qty=1, price=price)]))
        if not split:
            report.append([ref, str(oid), '1', price, '36.50', '-12962.20', '0'])
    report.append(['group', '2', '2', '25997.40', '73', '-25924.40', '0'])
    return orders, report


async def replay(board, orders, report):
    db, session = board
    records = parse_page(dict(code=0, page_index=1, has_next=False, orders=orders), 1)['items']
    ids = [int(record['order_id']) for record in records]
    for oid in ids:
        await _seed(db, session, oid, o_id=oid, order_type='普通订单,供销Plus')
    await _seed(db, session, max(ids)+1, o_id=ids[0], order_type='普通订单,供销Plus')

    async def sync(n):
        await import_orders(session, records, captured_at=NOW+timedelta(minutes=n), offline_shop_ids=set())
        db.commit()
        db.expire_all()

    async def total():
        result = await service.daily_board(session, start=DAY8, end=DAY9)
        from app.modules.analytics.service import _performance_totals
        totals = await _performance_totals(session, DAY8, DAY9, None)
        amount = Decimal(result['supply']['total_goods_amount'])
        assert sum(m['amount'] for m in totals.values()) == amount
        return amount

    from types import SimpleNamespace
    from app.modules.oa.sales_facts import sales_facts

    async def facts():
        return await sales_facts(session, user=SimpleNamespace(data_scope="all"),
                                 period_start=DAY8.date(), period_end=DAY9.date())

    from app.modules.oa.result_archive import history, archive
    from app.modules.oa.sales_metric import read_sales_metric
    history.create(db.get_bind())

    async def snapshot(n):
        row = await read_sales_metric(session, user=SimpleNamespace(data_scope="all"),
            tenant_id="demo", entity_ref="company", period_start=DAY8.date(), period_end=DAY9.date(),
            rule_version=1, as_of=NOW + timedelta(minutes=n), result_id=f"result-{n}",
            evidence_refs=("test-report",))
        return await archive(session, "demo", row)

    await sync(0)
    assert (await snapshot(0)).value is None
    assert await total() == 0
    assert (await facts())["value"] is None
    refs = {r[0] for r in report}
    versions = {int(r['order_id']): r['sales_review']['version'] for r in records}
    assert await save_report(session, refs, report, versions) == 16
    db.commit()
    assert await total() == 584
    assert Decimal((await facts())["value"]) == 584
    verified = await snapshot(1)
    assert Decimal(verified.value) == 584 and verified.correction_of == "result-0"
    await sync(1)
    assert await snapshot(2) == verified
    assert await total() == 584
    assert Decimal((await facts())["value"]) == 584
    assert all(Decimal(db.get(JstOrder, oid).payload['paid_amount']) == Decimal('12998.70') for oid in ids)
    records[0]['sales_review'] = dict(records[0]['sales_review'], version='changed')
    await sync(2)
    assert await total() == 511
    disputed = await snapshot(3)
    assert disputed.value is None and disputed.correction_of == "result-1"
    assert (await facts())["value"] is None
    await save_report(session, refs, report, versions)
    assert await total() == 511


@pytest.mark.anyio
async def test_adjusted_orders(board):
    await replay(board, *sample())


def test_review_rejects_bad_evidence():
    data = {'status': 'Sent', 'items': [{'quantity': '1'}]}
    records = {'abc': {1: data}}
    row = ['abc', '1', '1', '100', '30', '-70', '0']
    assert reconcile(records, [row])[1]['amount'] == '30'
    assert not reconcile(records, [row, row])
    for index, value in enumerate(['other', '2', '2', '101', '31', '-71', '1']):
        bad = row.copy()
        bad[index] = value
        assert not reconcile(records, [bad])
    assert not reconcile({'abc': {1: dict(data, currency='USD')}}, [row])


@pytest.mark.anyio
async def test_normal_api_order_needs_no_report(board):
    db, session = board
    order = dict(o_id=100, shop_id=1, order_date='2026-12-06 10:00:00',
                 status='Sent', type='普通订单,供销Plus', pay_amount=88, paid_amount=0,
                 node='月结客户', items=[dict(qty=1, price=88)])
    record = parse_page(dict(code=0, page_index=1, has_next=False, orders=[order]), 1)['items'][0]
    assert 'sales_review' not in record
    await _seed(db, session, 1, o_id=100, order_type='普通订单,供销Plus')
    await import_orders(session, [record], captured_at=NOW, offline_shop_ids=set())
    db.commit()
    result = await service.daily_board(session, start=DAY8, end=DAY9)
    assert Decimal(result['supply']['total_goods_amount']) == 88


def test_recheck_when_verified_split_members_change():
    from app.modules.order.jst_sales_review import pending_refs

    def member(*ids):
        return dict(status="Sent", sales_review={"ref": "group"},
                    verified_sales={"members": list(ids)})

    assert pending_refs([(1, member(1, 2)), (2, member(1, 2))]) == []
    assert pending_refs([(1, member(1, 2))]) == ["group"]
    assert pending_refs([(1, member(1)), (2, member(2))]) == ["group"]
    assert pending_refs([(1, member(1)), (2, dict(member(2), status="Cancelled"))]) == []


@pytest.mark.anyio
async def test_month_across_pages_counts_first_batch_once(board):
    from app.modules.analytics.service import _performance_totals
    from app.modules.shipment.model import JstShipment

    db, session = board
    db.add(JstOrder(order_id=100, ordered_at=DAY8, synced_at=NOW,
                    payload={"amount": "36.50", "status": "Sent"}))
    for io_id in range(1, 1002):
        db.add(JstShipment(io_id=io_id, o_id=100, shop_id="1", status="Confirmed",
                           io_date=DAY8, raw={"created": "2026-12-08 12:00:00"}))
    db.commit()
    assert await _performance_totals(session, DAY8, DAY9, None) == {
        "2026-12": {"amount": Decimal("36.50"), "count": 1, "missing": 0}
    }
