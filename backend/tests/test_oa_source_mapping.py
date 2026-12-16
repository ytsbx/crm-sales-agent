from decimal import Decimal

import pytest

from app.modules.oa.handoff_models import Portion
from app.modules.oa.result_archive import archive, history
from app.modules.oa.source_mapping import (
    MissingEvidence, VerifiedAllocation, order_fulfillment, quote_comparison, shipment_facts,
)
from app.modules.order.jst_order_read import parse_page
from app.modules.order.jst_order_store import import_orders
from app.modules.quote.model import Quote, QuoteItem, QuoteVersion
from conftest import make_user
from app.modules.shipment.jst_outbound_read import parse_page as outbound_page
from app.modules.shipment.service import upsert_shipment
from test_shipment_board import board, row as outbound, NOW


@pytest.mark.anyio
async def test_order_import_to_fulfillment(board):
    db, session = board
    user = make_user(permissions=("order:view",), data_scope="all")
    raw = dict(o_id=900, shop_id=1, shop_name="线下批发", status="Sent",
               order_date="2026-12-06 10:00:00", items=[
        dict(oi_id=1, sku_id="X", qty=5, unit="个"),
        dict(oi_id=2, sku_id="X", qty=1, unit="个")])
    records = parse_page(dict(code=0, page_index=1, has_next=False, orders=[raw]), 1)["items"]
    await import_orders(session, records, captured_at=NOW, offline_shop_ids=set())
    for slip, oid, qty in [(10, 1, 2), (11, 1, 3), (12, 2, 1)]:
        source = outbound(slip, o_id=900, items=[
            dict(oi_id=oid, ioi_id=slip*10, sku_id="X", qty=qty, unit="个", sale_amount=100)])
        trimmed = outbound_page(dict(page_index=1, has_next=False, datas=[source]), 1)["records"][0]
        assert trimmed["items"][0]["unit"] == "个"
        await upsert_shipment(session, trimmed, now=NOW)
        db.commit()
        assert (await upsert_shipment(session, trimmed, now=NOW))[1] == "duplicate"
    facts = await shipment_facts(session, user=user, order_id=900)
    assert set(facts[1]["batches"]) == {100, 110}
    assert set(facts[2]["batches"]) == {120}

    def proof(oid, quantity, details):
        return VerifiedAllocation(900, oid, oid+50, Portion(portion_ref=f"P{oid}", source="external",
            scope_ref="warehouse", allocated=quantity, shipped=quantity, signed="0",
            replacement_signed="0", waived="0", confirmed=True, evidence_refs=["WMS-1"]), details)
    args = dict(user=user, order_id=900, commercial_status="shipped", revision=1, as_of=NOW,
                allocations=[proof(1, "5", (100, 110)), proof(2, "1", (120,))])
    with pytest.raises(MissingEvidence):
        await order_fulfillment(session, finance_cleared=None, **args)
    row = await order_fulfillment(session, finance_cleared=False, **args)
    assert [(r.shipped, r.signed) for r in row.lines] == [("5", "0"), ("1", "0")]
    history.create(db.get_bind())
    assert await archive(session, "demo", row) == row
    args["allocations"][0] = proof(1, "5", (100, 100))
    with pytest.raises(MissingEvidence):
        await order_fulfillment(session, finance_cleared=False, **args)


@pytest.mark.anyio
async def test_quote_cost_snapshots(board):
    db, session = board
    for model in (Quote, QuoteVersion, QuoteItem):
        model.__table__.create(db.get_bind(), checkfirst=True)
    db.add(Quote(id=1, quote_no="Q1", current_version_id=2, owner_id=101, customer_id=1))
    for version in (1, 2):
        db.add(QuoteVersion(id=version, quote_id=1, version_no=version, created_at=NOW))
        db.add(QuoteItem(id=version, quote_version_id=version, sku_id=1, sku_code_snapshot="ABC", spec_snapshot="10cm",
            unit_snapshot="件", cost_present_snapshot=True, cost_complete_snapshot=True,
            cost_snapshot=Decimal("10.5") + version, logistics_cost_snapshot=20))
    db.commit()
    args = dict(quote_id=1, base_version=1, current_version=2, as_of=NOW, revision=1)
    with pytest.raises(PermissionError):
        await quote_comparison(session, user=make_user(permissions=("quote:view",)), **args)
    user = make_user(permissions=("quote:view", "price:manage"), data_scope="all")
    result = await quote_comparison(session, user=user, **args)
    assert not result.comparable and "工艺" in result.reason
    result = await quote_comparison(session, user=user, process_refs={1: "process-A", 2: "process-A"}, **args)
    assert result.comparable
    assert result.base.unit_cost == "11.5000" and result.current.unit_cost == "12.5000"
    assert result.current.tax_mode == "TAX_EXCLUSIVE"
    history.create(db.get_bind())
    assert await archive(session, "demo", result) == result
    await check_cost_access(db, session, result)
    db.get(QuoteItem, 1).cost_complete_snapshot = False
    db.commit()
    with pytest.raises(MissingEvidence):
        await quote_comparison(session, user=user, **args)


@pytest.mark.anyio
async def test_bundle_one_quantity_per_slip(board):
    from app.modules.oa.source_mapping import batch_quantity
    db, session = board
    user = make_user(permissions=("order:view",), data_scope="all")
    raw = dict(o_id=901, shop_id=1, shop_name="线下批发", status="Sent",
               order_date="2026-12-06 10:00:00", items=[
        dict(oi_id=1, sku_id="PACK", sku_type="combine", qty=3)])
    records = parse_page(dict(code=0, page_index=1, has_next=False, orders=[raw]), 1)["items"]
    await import_orders(session, records, captured_at=NOW, offline_shop_ids=set())
    for slip, count in [(10, 1), (11, 2)]:
        source = outbound(slip, o_id=901, items=[
            dict(oi_id=1, ioi_id=slip*10+i, sku_id=sku, qty=count*(i+1), unit="件",
                 combine_sku_id="PACK", combine_sku_qty=count, sale_amount=50)
            for i, sku in enumerate(("A", "B"))])
        trimmed = outbound_page(dict(page_index=1, has_next=False, datas=[source]), 1)["records"][0]
        await upsert_shipment(session, trimmed, now=NOW)
        db.commit()
    line = (await shipment_facts(session, user=user, order_id=901))[1]
    assert line["shipped"] == 3 and len(line["components"]) == 4
    assert line["unit"] is None
    assert batch_quantity(line, (100, 101)) == 1
    with pytest.raises(MissingEvidence):
        batch_quantity(line, (100,))
    line["batches"][101] = (10, 2)
    with pytest.raises(MissingEvidence):
        batch_quantity(line, (100, 101))


async def check_cost_access(db, session, result):
    from contextlib import asynccontextmanager
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from pydantic import SecretStr
    from app.modules.oa import archive_access as access
    from app.modules.user.model import Role, Permission, User, user_roles, role_permissions

    for table in (Role.__table__, Permission.__table__, user_roles, role_permissions):
        table.create(db.get_bind(), checkfirst=True)
    db.add_all([User(id=101, username="cost-reader", name="核价员", password_hash="x", status="active"),
                Role(id=10, code="price_reader", name="核价"),
                Permission(id=1, code="quote:view", name="查看报价"),
                Permission(id=2, code="price:manage", name="查看成本")])
    db.flush()
    db.execute(user_roles.insert().values(user_id=101, role_id=10))
    db.execute(role_permissions.insert(), [dict(role_id=10, permission_id=i) for i in (1, 2)])
    db.commit()

    @asynccontextmanager
    async def sessions():
        yield session

    app = FastAPI()
    app.include_router(access.router)
    grant = access.Grant(SecretStr("test"), "demo", quote_reader_id=101,
                         quotes=frozenset({("Q1", 1, 2, "display")}))
    access.install_archive_access(app, grant, sessions)
    path = "/integration/v1/quote-comparisons/Q1?base_version=1&current_version=2&purpose=display"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                           headers={"X-Request-ID": "cost", "Authorization": "Bearer test"}) as client:
        assert (await client.get(path)).json() == result.model_dump(mode="json")
        db.execute(role_permissions.delete().where(role_permissions.c.permission_id == 2))
        db.commit()
        denied = await client.get(path)
        assert denied.status_code == 403 and "unit_cost" not in denied.text
