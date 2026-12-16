import pytest
from decimal import Decimal
from app.modules.order.jst_order_read import split_evidence
from app.modules.order.jst_order_store import JstOrder
from app.modules.shipment import service
from test_shipment_board import board, _seed, DAY8, DAY9, NOW


@pytest.mark.anyio
async def test_split_receipts_count_once_then_original(board):
    db, session = board
    async def total():
        db.commit()
        result = await service.daily_board(session, start=DAY8, end=DAY9)
        return Decimal(result['supply']['total_goods_amount'])
    for oid in (1, 2):
        row = dict(shop_id='1001', o_id=oid, is_split=True, status='Sent', l_id=str(oid),
                   pay_amount='10', paid_amount='10', items=[dict(amount=10, raw_so_id='source')],
                   pays=[dict(pay_id=oid, amount=10, o_id=oid, status='Confirmed', is_order_pay=True)])
        assert 'split_receipt' not in split_evidence(dict(row, currency='USD'))
        assert 'split_receipt' not in split_evidence(dict(row, paid_amount='9'))
        db.add(JstOrder(order_id=oid, ordered_at=DAY8, synced_at=NOW,
               payload=dict(split_evidence(row), shop_id='1001', status='Sent', is_split=True,
                            amount='10', paid_amount='10')))
        await _seed(db, session, oid, o_id=oid, order_type='供销Plus', l_id=str(oid))
    await _seed(db, session, 3, o_id=1, order_type='供销Plus', l_id='3')
    assert await total() == 20
    second = db.get(JstOrder, 2)
    saved = second.payload
    second.payload = dict(saved, split_receipt=db.get(JstOrder, 1).payload['split_receipt'])
    assert await total() == 0
    second.payload = saved
    db.add(JstOrder(order_id=100, ordered_at=DAY8, synced_at=NOW,
                    payload={'status':'Split', 'amount':'20','source_group':saved['source_group']}))
    assert await total() == 20
    for oid in (1, 2):
        child = db.get(JstOrder, oid)
        child.payload = dict(child.payload, original_order_id=100)
        assert await total() == 20
    assert await total() == 20


def test_split_freight_and_exact_reversal_only():
    pay = dict(status='Confirmed', is_order_pay=True, o_id=11, pay_date='2026-12-01 11:00:00')
    row = dict(shop_id='1', o_id=11, is_split=True, status='Sent', l_id='12',
               pay_amount='78.5', paid_amount='78.5', freight='42',
               items=[dict(amount='36.5', raw_so_id='a')],
               pays=[dict(pay, pay_id=1, amount=38), dict(pay, pay_id=2, amount=-38),
                     dict(pay, pay_id=3, amount=78.5)])
    assert split_evidence(row)['split_receipt'] == split_evidence(dict(row,pays=row['pays'][2:]))['split_receipt']
    for changes in [dict(freight=41), dict(is_merge=True), dict(paid_amount='12998.70')]:
        assert 'split_receipt' not in split_evidence(dict(row, **changes))
    row['pays'][1]['amount'] = -37
    assert 'split_receipt' not in split_evidence(row)


def test_merged_split_requires_one_source_and_complete_reversals():
    pay = dict(status="Confirmed", is_order_pay=True, o_id=42)
    row = dict(o_id=42, shop_id=8, type="普通订单,供销Plus", status="Sent", is_merge=True,
               is_split=True, l_id="tracking", pay_amount=114, paid_amount=114,
               items=[dict(amount=38, raw_so_id="one") for _ in range(3)],
               pays=[dict(pay,pay_id=i+1,amount=v,pay_date=f"2026-12-03 14:19:0{i}")
                     for i,v in enumerate([114,-114,114,-114,114])])
    assert split_evidence(row)["merged_split"] and split_evidence(row)["split_receipt"]
    assert split_evidence(row)["split_receipt"] == split_evidence(dict(row,pays=row["pays"][-1:]))["split_receipt"]
    for change in (dict(paid_amount=12998.7),dict(items=[dict(amount=38,raw_so_id=str(i)) for i in range(3)]),
                   dict(pays=row["pays"][:-1]),dict(pays=row["pays"][::-1])):
        assert not split_evidence(dict(row, **change)).get("split_receipt")
    row["pays"][1]["amount"] = -113
    assert not split_evidence(row).get("split_receipt")


def test_free_replacement_requires_parent_case_and_zero_goods():
    from app.modules.order.jst_order_read import replacement_only
    row = dict(o_id=42,type="补发订单,供销Plus",link_o_id=41,as_id=123,status="Sent",
               pay_amount=-35,free_amount=35,paid_amount=0,items=[dict(amount=0,price=35)])
    assert replacement_only(row)
    for change in (dict(link_o_id=42),dict(as_id=None),dict(type="普通订单"),dict(items=[dict(amount=1)]),
                   dict(free_amount=34),dict(paid_amount=1),dict(freight=2),dict(currency="USD")):
        assert not replacement_only(dict(row,**change))


@pytest.mark.anyio
async def test_merged_reversal_repeat_and_late_parent(board):
    db, session = board
    pay = dict(status="Confirmed", is_order_pay=True, o_id=42)
    row = dict(o_id=42, shop_id=1001, type="普通订单,供销Plus", status="Sent", is_merge=True,
               is_split=True, l_id="tracking", pay_amount=114, paid_amount=114,
               items=[dict(amount=38, raw_so_id="one") for _ in range(3)],
               pays=[dict(pay, pay_id=i+1, amount=v, pay_date=f"2026-12-03 14:19:0{i}")
                     for i, v in enumerate([114, -114, 114, -114, 114])])
    evidence = split_evidence(row)
    child = JstOrder(order_id=42, ordered_at=DAY8, synced_at=NOW,
                     payload=dict(evidence, shop_id='1001', status='Sent', is_split=True,
                                  amount='114', paid_amount='114'))
    db.add(child)
    await _seed(db, session, 42, o_id=42, order_type='供销Plus', l_id='tracking')

    async def total():
        db.commit()
        result = await service.daily_board(session, start=DAY8, end=DAY9)
        return Decimal(result['supply']['total_goods_amount'])

    assert await total() == 114
    child.payload = dict(child.payload, **split_evidence(row))
    assert await total() == 114
    db.add(JstOrder(order_id=43, ordered_at=DAY8, synced_at=NOW,
                    payload=dict(source_group=evidence["source_group"], status="Sent", amount="114")))
    await _seed(db, session, 43, o_id=43, order_type='供销Plus', l_id='parent')
    assert await total() == 114
    child.payload = dict(child.payload, original_order_id=43)
    assert await total() == 114


@pytest.mark.anyio
async def test_three_settled_splits_match_monthly_sales_after_replay(board):
    """同批销售事实用于 OA 对账，分批、重复同步不增加金额或笔数。"""
    from app.modules.analytics.service import _performance_totals

    db, session = board
    for oid, amount in enumerate(("36.50", "38.00", "114.00"), 1):
        pay = dict(status="Confirmed", is_order_pay=True, o_id=oid)
        entries = [114, -114, 114, -114, 114] if oid == 3 else [amount]
        evidence = split_evidence(dict(
            o_id=oid, shop_id=1001, type="普通订单,供销Plus", status="Sent",
            is_merge=True, is_split=True, l_id=str(oid), pay_amount=amount, paid_amount=amount,
            items=[dict(amount=amount, raw_so_id=f"source-{oid}")],
            pays=[dict(pay, pay_id=f"{oid}-{idx}", amount=value, pay_date=f"2026-12-08 09:00:0{idx}")
                  for idx, value in enumerate(entries)],
        ))
        db.add(JstOrder(order_id=oid, ordered_at=DAY8, synced_at=NOW,
                        payload=dict(evidence, shop_id="1001", status="Sent", is_split=True,
                                     amount=amount, paid_amount=amount)))
    for _ in range(2):
        for slip, oid in enumerate((1, 2, 3, 3), 1):
            await _seed(db, session, slip, o_id=oid, order_type="供销Plus", l_id=str(oid))
        daily = await service.daily_board(session, start=DAY8, end=DAY9)
        months = await _performance_totals(session, DAY8, DAY9, None)
        month = months["2026-12"]
        assert Decimal(daily["supply"]["total_goods_amount"]) == Decimal("188.50")
        assert month["amount"] == Decimal("188.50")
        assert month["count"] == 3

        from types import SimpleNamespace
        from app.modules.oa.sales_facts import sales_facts

        facts = await sales_facts(session, user=SimpleNamespace(data_scope="all"),
                                  period_start=DAY8.date(), period_end=DAY9.date())
        assert facts["status"] == "complete" and facts["count"] == 3
        assert Decimal(facts["value"]) == Decimal("188.50")


@pytest.mark.anyio
async def test_sales_facts_scope_zero_end_and_unverified(board):
    from types import SimpleNamespace
    from app.modules.oa.sales_facts import sales_facts

    db, session = board
    async def read(owner):
        return await sales_facts(session, user=SimpleNamespace(data_scope="self", id=owner),
                                 period_start=DAY8.date(), period_end=DAY9.date())

    await _seed(db, session, 10, owner=8, pay_amount="0", items=[])
    await _seed(db, session, 11, owner=9, pay_amount="100")
    await _seed(db, session, 12, owner=8, created="2026-12-09 00:00:00")
    result = await read(8)
    assert result["count"] == 1 and result["status"] == "complete"
    assert Decimal(result["value"]) == 0
    assert (await read(7))["status"] == "missing"
    await _seed(db, session, 13, owner=8, order_type="供销Plus", o_id=13)
    partial = await read(8)
    assert partial["value"] is None and partial["status"] == "partial"
    assert Decimal((await read(9))["value"]) == 100
