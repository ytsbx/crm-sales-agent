from decimal import Decimal as D

import pytest
from test_batch7_cost_lifecycle import case, build, USER
from conftest import make_user
from app.modules.quote.costing import Estimate, metadata, trial

BODY = dict(currency="CNY", process="热合", sample_round=1, suggested_price="100",
            lines=[dict(category="主料", code="M01", name="夹网布", unit="米",
                        usage="2", loss="5", price="10", source="供应商报价")])


@pytest.mark.anyio
async def test_sheet(case):
    raw, db, quote, version = case
    metadata.create_all(raw.get_bind())
    item = await build(raw, db, version, cost="complete")
    item.quantity = D(100)
    raw.flush()
    data = Estimate(**BODY)
    args = db, USER, version.id, item.id
    with pytest.raises(PermissionError):
        await trial(db, make_user(2, permissions=("quote:view",)), version.id, item.id)
    draft = await trial(*args, data, 0)
    assert draft["batch"] == "2100.00" and "needs" not in draft
    assert await trial(*args) == draft
    data.lines[0].usage = D("2.2")
    with pytest.raises(ValueError):
        await trial(*args, data, 0)
    final = await trial(*args, data, 1, True)
    assert final["changes"][0]["percent"] == "10.00"
    assert final["changes"][0]["cost"] == "2.1000"
    assert final["needs"][0]["amount"] == "231.0000"
    with pytest.raises(ValueError):
        await trial(*args, data, 2)
    version.currency = "USD"
    with pytest.raises(ValueError):
        await trial(*args)


def test_invalid():
    for patch in [dict(currency="USD"), dict(lines=BODY["lines"]*2),
                  dict(lines=[dict(BODY["lines"][0], usage="0.12345")])]:
        with pytest.raises(ValueError):
            Estimate(**(BODY | patch))


@pytest.mark.anyio
async def test_same_sku_separate_revisions(case):
    from sqlalchemy import select
    from app.modules.quote.costing import materials, sheets
    raw, db, quote, version = case
    metadata.create_all(raw.get_bind())
    one = await build(raw, db, version, cost="complete")
    two = await build(raw, db, version, cost="absent")
    two.quantity = D(25)
    raw.flush()
    args = db, USER, version.id
    assert one.sku_id == two.sku_id and one.id != two.id
    data = Estimate(**BODY)
    first = await trial(*args, one.id, data, 0, True)
    assert await trial(*args, two.id) is None
    await trial(*args, two.id, data, 0)
    data.lines[0].price = D("11")
    second = await trial(*args, two.id, data, 1)
    assert second["batch"] == "577.50"
    assert second["categories"] == {"主料": "23.1000"}
    assert await trial(*args, one.id) == first
    assert len(raw.execute(select(sheets)).all()) == 3
    assert raw.execute(select(materials.c.line).where(
        materials.c.sheet_key == second["number"], materials.c.revision == 1
    )).scalar_one()["price"] == "10"
    quote.current_version_id = 999
    with pytest.raises(ValueError):
        await trial(*args, two.id)


@pytest.mark.anyio
async def test_quote_requirements(case):
    from app.modules.quote.costing import quote_requirements
    raw, db, quote, version = case
    metadata.create_all(raw.get_bind())
    one = await build(raw, db, version, cost="complete")
    two = await build(raw, db, version, cost="absent")
    one.quantity, two.quantity = D("100"), D("25")
    raw.flush()
    args = db, USER, version.id
    await trial(*args, one.id, Estimate(**BODY), 0, True)
    partial = await quote_requirements(*args)
    assert partial["pending"] == [two.id] and not partial["needs"]
    data = Estimate(**(BODY | dict(lines=BODY["lines"] + [
        dict(BODY["lines"][0], code="P1", category="加工", unit="次"),
        dict(BODY["lines"][0], code="M2", category="配件", unit="个", loss=0),
    ])))
    await trial(*args, two.id, data, 0, True)
    result = await quote_requirements(*args)
    assert [(n["code"], n["amount"]) for n in result["needs"]] == [("M01", "262.5000"), ("M2", "50.0000")]
    assert await quote_requirements(*args) == result
    with pytest.raises(PermissionError):
        await quote_requirements(db, make_user(2), version.id)
    one.quantity = D("99")
    with pytest.raises(ValueError):
        await quote_requirements(*args)


def test_cost_changes_cover_added_removed_and_unit_change():
    from app.modules.quote.costing import calculate
    original = Estimate(**BODY)
    newer = Estimate(**(BODY | dict(lines=[dict(BODY["lines"][0], code="M2", price="12")])))
    result = calculate(newer, D(1), original)
    assert [(v["kind"], v["cost"]) for v in result["changes"]] == [
        ("added", "25.2000"), ("removed", "-21.0000")]
    newer.lines[0].code = "M01"
    newer.lines[0].unit = "卷"
    change, = calculate(newer, D(1), original)["changes"]
    assert change["kind"] == "replaced" and "percent" not in change


@pytest.mark.anyio
async def test_independent_sample_identity(case):
    from app.modules.sample.model import SampleRequest, SampleItem
    from app.modules.quote.costing import sample_context
    raw, db, quote, version = case
    SampleItem.__table__.create(raw.get_bind(), checkfirst=True)
    raw.add_all([SampleRequest(id=3, owner_id=1, customer_id=quote.customer_id),
                 SampleRequest(id=4, owner_id=1, customer_id=quote.customer_id,
                               source_context={"type": "quote_version", "id": version.id}),
                 SampleItem(id=1, sample_request_id=3, item_name="定制样", quantity=D(1)),
                 SampleItem(id=2, sample_request_id=4, sku_id=1, quantity=D(1))])
    raw.flush()
    user = make_user(1, permissions=(*USER.permissions, "sample:view"), data_scope="all")
    with pytest.raises(PermissionError):
        await sample_context(db, USER, 3, 1)
    context = await sample_context(db, user, 3, 1, writing=True)
    assert context["sample_quantity"] == "1.000" and "quantity" not in context
    with pytest.raises(ValueError):
        await sample_context(db, user, 3, 2)
    with pytest.raises(ValueError):
        await sample_context(db, user, 4, 2)


@pytest.mark.anyio
async def test_sample_quantity_is_not_order_quantity(case):
    from app.modules.sample.model import SampleRequest, SampleItem
    from app.modules.quote.costing import sample_trial, SampleEstimate
    raw, db, quote, version = case
    metadata.create_all(raw.get_bind())
    SampleItem.__table__.create(raw.get_bind(), checkfirst=True)
    raw.add(SampleRequest(id=1, owner_id=1, customer_id=quote.customer_id))
    raw.add(SampleItem(id=1, sample_request_id=1, item_name="定制样", quantity=D(1)))
    raw.flush()
    user = make_user(1, permissions=(*USER.permissions, "sample:view"), data_scope="all")
    args = db, user, 1, 1
    single = SampleEstimate(**BODY)
    draft = await sample_trial(*args, single, 0)
    assert draft["batch"] is None and draft["single"] == "21.0000" and not draft["needs"]
    assert await sample_trial(*args) == draft
    bulk = SampleEstimate(**BODY, expected_quantity="100")
    next_draft = await sample_trial(*args, bulk, 1)
    assert next_draft["batch"] == "2100.00" and next_draft["needs"][0]["amount"] == "210.0000"
    assert await sample_trial(*args) == next_draft
    cleared = await sample_trial(*args, single, 2)
    assert cleared["batch"] is None and cleared["needs"] == []
    assert (await sample_trial(*args, bulk, 3, True))["confirmed"]
    with pytest.raises(ValueError):
        await sample_trial(*args, single, 4)
    for invalid in ("0", "-1", "0.0001", "NaN", True):
        with pytest.raises(ValueError):
            SampleEstimate(**BODY, expected_quantity=invalid)
    with pytest.raises(ValueError):
        Estimate(**BODY, expected_quantity=100)


@pytest.mark.anyio
async def test_snapshot_rate_survives_roundtrip(case):
    raw, db, quote, version = case
    metadata.create_all(raw.get_bind())
    item = await build(raw, db, version, cost="complete")
    version.invoice_tax_rate = D("13")
    raw.flush()
    args = db, USER, version.id, item.id
    saved = await trial(*args, Estimate(**BODY), 0)
    raw.commit()
    raw.expire_all()
    assert await trial(*args) == saved
    version.invoice_tax_rate = D("9")
    with pytest.raises(ValueError):
        await trial(*args)


@pytest.mark.anyio
@pytest.mark.parametrize("field,value", [("master_version_no", 876), ("sku_name_snapshot", "新款")])
async def test_snapshot_rejects_changed_source(case, field, value):
    raw, db, quote, version = case
    metadata.create_all(raw.get_bind())
    item = await build(raw, db, version, cost="complete")
    args = db, USER, version.id, item.id
    await trial(*args, Estimate(**BODY), 0)
    no_cost = make_user(1, permissions=("quote:view", "quote:manage"), data_scope="all")
    with pytest.raises(PermissionError):
        await trial(db, no_cost, version.id, item.id)
    setattr(item, field, value)
    with pytest.raises(ValueError):
        await trial(*args, Estimate(**BODY), 1, True)


@pytest.mark.anyio
async def test_mutated_estimate_rejected_before_saving(case):
    raw, db, quote, version = case
    metadata.create_all(raw.get_bind())
    item = await build(raw, db, version, cost="complete")
    args = db, USER, version.id, item.id
    data = Estimate(**BODY)
    data.currency = "USD"
    with pytest.raises(ValueError):
        await trial(*args, data, 0)
    data.currency = "CNY"
    data.lines[0].price = D("-1")
    with pytest.raises(ValueError):
        await trial(*args, data, 0)
    assert await trial(*args) is None


@pytest.mark.anyio
@pytest.mark.parametrize("status", ["voided", "accepted", "expired", "pending_approval"])
async def test_locked_quote_header(case, status):
    from app.core.errors import AppError
    raw, db, quote, version = case
    metadata.create_all(raw.get_bind())
    item = await build(raw, db, version, cost="complete")
    quote.status = status
    raw.commit()
    with pytest.raises(AppError) as err:
        await trial(db, USER, version.id, item.id, Estimate(**BODY), 0)
    assert err.value.http_status == 409


@pytest.mark.anyio
async def test_conflicting_insert_does_not_replace_sheet(case, monkeypatch):
    from app.core.errors import AppError
    from app.modules.quote import costing
    from unittest.mock import AsyncMock
    raw, db, quote, version = case
    metadata.create_all(raw.get_bind())
    item = await build(raw, db, version, cost="complete")
    args = db, USER, version.id, item.id
    first = await trial(*args, Estimate(**BODY), 0)
    assert not first["comparable"]
    raw.commit()
    with monkeypatch.context() as patch:
        patch.setattr(costing, "_latest", AsyncMock(return_value=None))
        with pytest.raises(AppError) as err:
            await trial(*args, Estimate(**BODY), 0)
        assert err.value.http_status == 409
    assert await trial(*args) == first
    assert (await trial(*args, Estimate(**BODY), 1))["comparable"]


def test_costing_migration_round_trip():
    import importlib.util
    from pathlib import Path
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine, inspect
    path = Path(__file__).resolve().parents[1] / "alembic/versions/0a121d16c001_costing_sheets.py"
    spec = importlib.util.spec_from_file_location("sheet_revision", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    with create_engine("sqlite:///:memory:").begin() as conn:
        mod.op = Operations(MigrationContext.configure(conn))
        mod.upgrade()
        for table in metadata.tables.values():
            assert {col["name"] for col in inspect(conn).get_columns(table.name)} == set(table.c.keys())
        mod.downgrade()
        assert not inspect(conn).get_table_names()


@pytest.mark.anyio
async def test_confirm_saved_revision_retains_last_comparison(case):
    raw, db, quote, version = case
    metadata.create_all(raw.get_bind())
    item = await build(raw, db, version, cost="complete")
    args = db, USER, version.id, item.id
    data = Estimate(**BODY)
    await trial(*args, data, 0)
    data.lines[0].usage = D('2.2')
    draft = await trial(*args, data, 1)
    confirmed = await trial(*args, data, 2, True)
    assert confirmed['changes'] == draft['changes'] and confirmed['changes']
    assert confirmed['comparison_revision'] == 1
