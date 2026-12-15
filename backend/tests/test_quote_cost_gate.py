"""正式报价必须有完整成本；仅在内存SQLite中验证。"""
import pytest
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

from pydantic import ValidationError

from app.core.errors import AppError
from app.modules.customer.model import Contact, Customer
from test_batch7_cost_lifecycle import case, build, submit, USER, REQUEST, NOW  # noqa: F401
from app.modules.quote import service as quotes, router as quote_router, lifecycle
from app.modules.quote.schema import QuoteUpdate, QuoteVersionUpdate
from app.modules.pricing import service as pricing
from app.modules.pricing.model import ProductCost
from app.modules.product import master
from app.modules.product.model import Sku


@pytest.mark.anyio
async def test_saved_product_data_is_ready_to_quote_without_master_confirmation(case, monkeypatch):
    raw, session, _, version = case
    sku = raw.get(Sku, 1)
    sku.name = "产品中心名称"
    sku.specification = "500×400"
    sku.unit = "件"
    raw.flush()
    confirmed = AsyncMock(return_value={
        "values": {"name": "旧确认名称", "specification": "400×300", "unit": "箱"},
        "version_no": 1, "unconfirmed": [],
    })
    monkeypatch.setattr(master, "resolve_confirmed_master", confirmed)

    item = await build(raw, session, version, cost="complete")
    assert (item.sku_name_snapshot, item.spec_snapshot, item.unit_snapshot) == ("产品中心名称", "500×400", "件")
    assert item.master_version_no is None
    await quotes.ensure_items_master_confirmed(session, version_id=version.id)
    confirmed.assert_not_awaited()

    sku.specification = "600×400"
    raw.flush()
    preview = await master.quote_master_refresh_preview(session, version=version, items=[item])
    assert preview["items"][0]["changes"] == [
        {"field": "specification", "label": "规格", "before": "500×400", "after": "600×400"}
    ]
    assert item.spec_snapshot == "500×400"
    price = item.quoted_price
    assert (await quotes.link_master_only(session, version=version))["linked"] == 1
    assert item.spec_snapshot == "600×400" and item.quoted_price == price

    version.sent_at = NOW
    sku.specification = "700×400"
    raw.flush()
    with pytest.raises(AppError, match="请新建版本"):
        await quotes.link_master_only(session, version=version)
    await quotes.ensure_items_master_confirmed(session, version_id=version.id)
    assert item.spec_snapshot == "600×400"


@pytest.mark.anyio
async def test_blank_unit_and_specification_allow_formal_quote(case):
    raw, session, _, version = case
    sku = raw.get(Sku, 1)
    sku.unit = "  "
    sku.specification = None
    raw.flush()
    item = await build(raw, session, version, cost="complete")
    assert not (item.unit_snapshot or "").strip()
    assert await quotes.master_confirmation_problems(session, version_id=version.id) == []
    await quotes.ensure_items_master_confirmed(session, version_id=version.id)
    assert master.missing_quote_fields({"name": " ", "unit": None}) == [master.MASTER_FIELDS["name"]]
    preview = await master.quote_master_refresh_preview(session, version=version, items=[item])
    assert preview["items"][0]["unconfirmed_labels"] == []
    assert preview["items"][0]["changes"] == []

    sku.unit = "件"
    raw.flush()
    assert (await quotes.link_master_only(session, version=version))["missing_count"] == 0
    assert item.spec_snapshot is None
    await quotes.ensure_items_master_confirmed(session, version_id=version.id)


@pytest.mark.parametrize("schema", [QuoteUpdate, QuoteVersionUpdate])
@pytest.mark.parametrize("value", [None, "", "  "])
def test_quote_edit_rejects_clearing_validity(schema, value):
    with pytest.raises(ValidationError, match="请填写报价有效期") as error:
        schema.model_validate({"valid_until": value})
    assert error.value.errors()[0]["loc"] == ("valid_until",)


@pytest.mark.anyio
@pytest.mark.parametrize("original", [None, date(2027, 1, 1)])
async def test_quote_validity_is_preserved_when_omitted_and_synced_when_edited(case, original):
    raw, session, quote, version = case
    quote.valid_until = version.valid_until_snapshot = original
    raw.commit()

    await quote_router.update_quote(quote.id, QuoteUpdate(contact_id=None), REQUEST, USER, session)
    await quote_router.update_version(version.id, QuoteVersionUpdate(remark="更新备注"), REQUEST, USER, session)
    assert quote.valid_until == version.valid_until_snapshot == original

    first_date = date(2027, 2, 1)
    await quote_router.update_quote(quote.id, QuoteUpdate(valid_until=first_date), REQUEST, USER, session)
    assert quote.valid_until == version.valid_until_snapshot == first_date

    next_date = date(2027, 3, 1)
    await quote_router.update_version(version.id, QuoteVersionUpdate(valid_until=next_date), REQUEST, USER, session)
    assert quote.valid_until == version.valid_until_snapshot == next_date


@pytest.mark.anyio
async def test_editing_quote_contact_requires_the_same_customer(case):
    raw, session, quote, _ = case
    raw.add(Customer(id=2, name="另一客户"))
    raw.add_all([
        Contact(id=1, customer_id=quote.customer_id, name="本客户联系人"),
        Contact(id=2, customer_id=2, name="另一客户联系人"),
    ])
    quote.contact_id = 1
    raw.commit()

    for contact_id, status in ((2, 422), (999, 404)):
        with pytest.raises(AppError) as error:
            await quote_router.update_quote(quote.id, QuoteUpdate(contact_id=contact_id), REQUEST, USER, session)
        assert error.value.http_status == status
        assert quote.contact_id == 1

    await quote_router.update_quote(quote.id, QuoteUpdate(contact_id=None), REQUEST, USER, session)
    assert quote.contact_id is None
    await quote_router.update_quote(quote.id, QuoteUpdate(contact_id=1), REQUEST, USER, session)
    assert quote.contact_id == 1


@pytest.mark.anyio
@pytest.mark.parametrize("cost", ["absent", "partial"])
async def test_formal_submit_rejects_missing_or_partial_cost(case, cost):
    raw, session, quote, version = case
    await build(raw, session, version, cost=cost)
    with pytest.raises(AppError, match="成本"):
        await submit(session, quote, version)
    assert version.approval_status == "not_submitted"
    assert quote.status == "draft"


@pytest.mark.anyio
@pytest.mark.parametrize("amount", ["0", "10"])
async def test_explicit_complete_cost_including_zero_can_submit(case, amount):
    raw, session, quote, version = case
    await build(raw, session, version, cost="complete", amount=amount)
    await submit(session, quote, version)
    assert version.approval_status == "approved"


@pytest.mark.anyio
@pytest.mark.parametrize("entry", ["pdf", "pdf_alias", "send", "email", "order", "excel", "archive", "file"])
async def test_formal_exits_cannot_bypass_missing_cost(case, monkeypatch, entry):
    raw, session, quote, version = case
    await build(raw, session, version, cost="absent")
    version.approval_status = "approved"  # 历史已免审的版本也不能绕过新规则。
    quote.status = "approved"
    from app.modules.bizdoc import service as docs
    from app.modules.bizdoc.model import BizDoc
    doc = SimpleNamespace(doc_type="quote_sheet", quote_id=quote.id,
                          source_version=version.version_no)
    from app.modules.quote.schema import SendRequest
    payload = SendRequest(channel="邮件", receiver="test@example.invalid")
    with pytest.raises(AppError, match="成本"):
        if entry == "pdf":
            await quote_router.download_pdf(version.id, USER, session)
        elif entry == "pdf_alias":
            await quote_router.generate_pdf_alias(version.id, USER, session)
        elif entry == "send":
            from app.modules.notification.model import BusinessEvent
            BusinessEvent.__table__.create(raw.get_bind(), checkfirst=True)
            await lifecycle.mark_version_sent(session, quote=quote, version=version,
                                             operator_id=USER.id, payload=payload)
        elif entry == "email":
            await quote_router.send_email(version.id, payload, REQUEST, USER, session)
        elif entry == "order":
            from app.modules.order import service as orders
            from app.modules.order.model import SalesOrder
            SalesOrder.__table__.create(raw.get_bind(), checkfirst=True)
            await orders.create_order_from_quote(session, version=version, user_id=USER.id)
        elif entry == "excel":
            monkeypatch.setattr(docs, "build_quote_doc", AsyncMock(return_value={"owner_id": USER.id}))
            template = AsyncMock()
            monkeypatch.setattr(docs, "current_template", template)
            try:
                await docs.generate_quote_doc(session, quote_version_id=version.id, user=USER)
            finally:
                template.assert_not_awaited()  # 拦截发生在渲染/写文件之前。
        elif entry == "archive":
            await docs.ensure_quote_doc_cost_complete(session, doc)
        else:
            BizDoc.__table__.create(raw.get_bind(), checkfirst=True)
            raw.add(BizDoc(doc_no="OLD", title="历史报价", created_by=USER.id, created_at=NOW,
                           doc_type="quote_sheet", file_id=99,
                           quote_id=quote.id, source_version=version.version_no,
                           template_id=1, input_snapshot={}, content_sha256="x" * 64))
            raw.flush()
            await docs.ensure_quote_file_cost_complete(session, 99)
    assert version.sent_at is None
    assert quote.status == "approved"


@pytest.mark.anyio
@pytest.mark.parametrize("present,complete", [(False, True), (None, None), (True, False)])
async def test_ambiguous_and_inconsistent_historical_snapshots_rejected(case, present, complete):
    raw, session, quote, version = case
    item = await build(raw, session, version, cost="complete")
    item.cost_present_snapshot, item.cost_complete_snapshot = present, complete
    with pytest.raises(AppError, match="成本"):
        await quotes.ensure_items_cost_complete(session, version_id=version.id)


@pytest.mark.anyio
async def test_refresh_cost_preserves_price_quantity_master_and_history(case):
    raw, session, quote, version = case
    item = await build(raw, session, version, cost="absent")
    frozen = (item.quoted_price, item.quantity, item.spec_snapshot,
              item.unit_snapshot, item.sku_name_snapshot, item.price_source)
    raw.add(ProductCost(sku_id=1, effective_from=date(2020, 1, 1), purchase_cost=Decimal(23),
                        production_cost=Decimal(0), package_cost=Decimal(0), processing_cost=Decimal(0)))
    raw.flush()
    assert item.cost_present_snapshot is False  # 保存成本不会自动覆盖已有报价快照。
    result = await quotes.refresh_cost_snapshots(session, version=version, user=USER)
    assert result["refreshed"] == 1
    assert item.cost_snapshot == Decimal(23) and item.cost_complete_snapshot is True
    assert frozen == (item.quoted_price, item.quantity, item.spec_snapshot,
                      item.unit_snapshot, item.sku_name_snapshot, item.price_source)
    await quotes.ensure_items_cost_complete(session, version_id=version.id)
    version.approval_status = "approved"
    with pytest.raises(AppError):
        await quotes.refresh_cost_snapshots(session, version=version, user=USER)
    assert item.cost_snapshot == Decimal(23)


@pytest.mark.anyio
@pytest.mark.parametrize("state", ["missing", "complete", "incomplete", "expired", "future", "stopped", "conflict"])
async def test_product_cost_status_uses_effective_records_without_amounts(case, state):
    raw, session, _, _ = case
    from app.core.timebase import today_business
    today = today_business()
    if state != "missing":
        record = ProductCost(sku_id=1, effective_from=today,
                             purchase_cost=Decimal(0), production_cost=Decimal(0),
                             package_cost=Decimal(0), processing_cost=Decimal(0))
        if state == "incomplete":
            record.factory_cost = None
            record.cost_complete = False
        if state == "expired":
            record.effective_from = today - timedelta(days=2)
            record.effective_to = today - timedelta(days=1)
        if state == "future": record.effective_from = today + timedelta(days=1)
        if state == "stopped": record.stopped_at = NOW
        raw.add(record)
        if state == "conflict": raw.add(ProductCost(sku_id=1, effective_from=today))
        raw.flush()
    statuses = await pricing.sku_cost_statuses(session, [1])
    expected = "missing" if state in ("expired", "future", "stopped") else state
    assert statuses[1]["state"] == expected
    assert set(statuses[1]) == {"state", "label"}  # 无价格权限也绝不泄露金额。


@pytest.mark.anyio
async def test_detail_cost_problems_no_cost_amounts(case):
    raw, session, _, version = case
    item = await build(raw, session, version, cost="partial")
    problem = quotes.item_cost_problems([item])[0]
    assert set(problem) == {"item_id", "sku_id", "label", "reason"}
    assert problem["reason"] == "成本未填完整"


@pytest.mark.parametrize("total", [Decimal('99999999999999.99'), None])
def test_quote_version_exposes_exact_total_without_float_rounding(total):
    from app.modules.quote.model import QuoteVersion
    version = QuoteVersion(id=1, quote_id=1, version_no=1,
                           total_amount=total, currency='CNY')
    result = quotes.serialize_version(version)
    assert result['total_amount_exact'] == (str(total) if total is not None else None)


def test_quote_item_and_charge_expose_exact_amounts_without_float_rounding():
    from app.modules.quote.model import QuoteItem, QuoteCharge
    item = QuoteItem(id=1, quote_version_id=1, quantity=Decimal('100'),
                     quoted_price=Decimal('999999999999.9999'))
    charge = QuoteCharge(id=1, quote_version_id=1, amount=Decimal('0.01'))
    item_result = quotes.serialize_item(item)
    charge_result = quotes.serialize_charge(charge)
    assert item_result['quoted_price_exact'] == '999999999999.9999'
    assert item_result['amount_exact'] == '99999999999999.99'
    assert charge_result['amount_exact'] == '0.01'


def test_quote_list_preserves_exact_total_and_missing_version():
    from app.modules.quote.model import Quote, QuoteVersion
    quote = Quote(id=1, quote_no='Q-EXACT', customer_id=1, status='draft')
    version = QuoteVersion(id=2, quote_id=1, total_amount=Decimal('99999999999999.99'), currency='CNY')
    assert quotes.serialize_quote(quote, version=version)['current_version_amount_exact'] == '99999999999999.99'
    assert quotes.serialize_quote(quote)['current_version_amount_exact'] is None


@pytest.mark.anyio
async def test_comparison_preserves_exact_product_amount_without_exposing_cost():
    from app.modules.quote.model import QuoteItem, QuoteVersion
    from unittest.mock import Mock
    version = QuoteVersion(id=2, quote_id=1, version_no=1, currency='CNY',
                           total_amount=Decimal('99999999999999.99'))
    item = QuoteItem(id=1, quote_version_id=2, sku_id=1, quantity=Decimal('100'),
                     quoted_price=Decimal('999999999999.9999'),
                     cost_snapshot=Decimal('1'), package_cost_snapshot=Decimal('0'),
                     logistics_cost_snapshot=Decimal('0'), profit_snapshot=Decimal('999999999998.9999'))
    results = []
    for rows in [[version], [item], []]:
        result = Mock()
        result.scalars.return_value.all.return_value = rows
        results.append(result)
    session = SimpleNamespace(execute=AsyncMock(side_effect=results))
    data = await quotes.version_comparison(session, 1)
    assert data['versions'][0]['amount_total_exact'] == '99999999999999.99'
    redacted = quotes.strip_comparison_cost(data)
    assert redacted['versions'][0]['amount_total_exact'] == '99999999999999.99'
    assert redacted['versions'][0]['cost_total'] is None


@pytest.mark.anyio
@pytest.mark.parametrize('before_price,after_price,expected', [
    ('999999999999.9998', '999999999999.9999', '0.01'),
    ('999999999999.9999', '999999999999.9998', '-0.01'),
    ('1.0000', '1.0001', '0.01'),
    ('1.0000', '1.0000', '0.00'),
])
async def test_comparison_delta_preserves_cent_changes(before_price, after_price, expected):
    from app.modules.quote.model import QuoteItem, QuoteVersion
    from unittest.mock import Mock
    versions = [QuoteVersion(id=i, quote_id=1, version_no=i, currency='CNY',
                             charge_amount=Decimal('0.00'), discount_amount=Decimal('0.00'))
                for i in (1, 2)]
    items = [QuoteItem(id=i, quote_version_id=i, sku_id=1, quantity=Decimal('100'),
                       quoted_price=Decimal(price), cost_snapshot=Decimal('1'),
                       logistics_cost_snapshot=Decimal('0'), profit_snapshot=Decimal('0'))
             for i, price in enumerate((before_price, after_price), 1)]
    results = []
    for rows in (versions, items, []):
        result = Mock()
        result.scalars.return_value.all.return_value = rows
        results.append(result)
    session = SimpleNamespace(execute=AsyncMock(side_effect=results))
    data = await quotes.version_comparison(session, 1)
    assert Decimal(str(data['diffs'][0]['amount_delta'])) == Decimal(expected)
    assert data['diffs'][0]['amount_delta_exact'] == expected


@pytest.mark.anyio
@pytest.mark.parametrize('field,before,after', [
    ('charge_amount', '99999999999999.98', '99999999999999.99'),
    ('discount_amount', '-99999999999999.98', '-99999999999999.99'),
    ('charge_amount', '10.00', '10.01'),
    ('discount_amount', '-10.00', '-10.01'),
    ('charge_amount', '10.00', '10.00'),
    ('discount_amount', '-10.00', '-10.00'),
])
async def test_comparison_fee_changes_preserve_exact_values(field, before, after):
    from app.modules.quote.model import QuoteVersion
    from unittest.mock import Mock
    versions = [QuoteVersion(id=i, quote_id=1, version_no=i, currency='CNY',
                             charge_amount=Decimal('0.00'), discount_amount=Decimal('0.00'))
                for i in (1, 2)]
    for version, value in zip(versions, (before, after), strict=True):
        setattr(version, field, Decimal(value))
    results = []
    for rows in (versions, [], []):
        result = Mock()
        result.scalars.return_value.all.return_value = rows
        results.append(result)
    data = await quotes.version_comparison(SimpleNamespace(execute=AsyncMock(side_effect=results)), 1)
    changes = data['diffs'][0]['changes']
    if before == after:
        assert changes == []
    else:
        assert len(changes) == 1
        assert changes[0]['field'] == field
        assert changes[0]['before_exact'] == before
        assert changes[0]['after_exact'] == after
        assert changes[0]['before'] == Decimal(before)
        assert changes[0]['after'] == Decimal(after)


@pytest.mark.anyio
@pytest.mark.parametrize('before_profit,after_profit,expected', [
    ('999999999998.9998', '999999999998.9999', '0.01'),
    ('999999999998.9999', '999999999998.9998', '-0.01'),
    ('-999999999998.9998', '-999999999998.9999', '-0.01'),
    ('1.0000', '1.0001', '0.01'),
    ('1.0000', '1.0000', '0.00'),
])
async def test_comparison_profit_delta_preserves_cents(before_profit, after_profit, expected):
    from app.modules.quote.model import QuoteItem, QuoteVersion
    from unittest.mock import Mock
    versions = [QuoteVersion(id=i, quote_id=1, version_no=i, currency='CNY',
                             charge_amount=Decimal('0.00'), discount_amount=Decimal('0.00'))
                for i in (1, 2)]
    items = [QuoteItem(id=i, quote_version_id=i, sku_id=1, quantity=Decimal('100'),
                       quoted_price=Decimal('999999999999.9999'),
                       cost_snapshot=Decimal('1'), logistics_cost_snapshot=Decimal('0'),
                       profit_snapshot=Decimal(profit))
             for i, profit in enumerate((before_profit, after_profit), 1)]
    results = []
    for rows in (versions, items, []):
        result = Mock()
        result.scalars.return_value.all.return_value = rows
        results.append(result)
    data = await quotes.version_comparison(SimpleNamespace(execute=AsyncMock(side_effect=results)), 1)
    assert Decimal(str(data['diffs'][0]['profit_delta'])) == Decimal(expected)
    assert data['diffs'][0]['profit_delta_exact'] == expected


@pytest.mark.anyio
@pytest.mark.parametrize('kind', ['quoted_price', 'quantity', 'added', 'removed'])
async def test_comparison_item_changes_preserve_exact_values(kind):
    from app.modules.quote.model import QuoteItem, QuoteVersion
    from unittest.mock import Mock
    versions = [QuoteVersion(id=i, quote_id=1, version_no=i, currency='CNY',
                             charge_amount=Decimal('0.00'), discount_amount=Decimal('0.00'))
                for i in (1, 2)]
    values = ('9999999999999.988', '9999999999999.989') if kind == 'quantity' else (
        '999999999999.9991', '999999999999.9992')
    items = [QuoteItem(id=i, quote_version_id=i, sku_id=1,
                       quantity=Decimal(value) if kind == 'quantity' else Decimal('1'),
                       quoted_price=Decimal('0.0001') if kind == 'quantity' else Decimal(value),
                       cost_snapshot=Decimal('1'), logistics_cost_snapshot=Decimal('0'),
                       profit_snapshot=Decimal('0'))
             for i, value in enumerate(values, 1)]
    if kind == 'added':
        items = items[1:]
    elif kind == 'removed':
        items = items[:1]
    results = []
    for rows in (versions, items, []):
        result = Mock()
        result.scalars.return_value.all.return_value = rows
        results.append(result)
    data = await quotes.version_comparison(SimpleNamespace(execute=AsyncMock(side_effect=results)), 1)
    change = data['diffs'][0]['changes'][0]
    assert change['field'] == kind
    assert change['before_exact'] == (None if kind == 'added' else values[0])
    assert change['after_exact'] == (None if kind == 'removed' else values[1])
    assert change['before'] == (None if kind == 'added' else Decimal(values[0]))
    assert change['after'] == (None if kind == 'removed' else Decimal(values[1]))


@pytest.mark.parametrize('value,expected', [
    ('0', '0.000000'), ('1', '1.000000'), ('-9999', '-9999.000000'),
    ('-9999.999999', '-9999.999999'), ('9999.999999', '9999.999999'),
    ('-9999.9999994', '-9999.999999'),
])
def test_profit_rate_snapshot_storage_boundary(value, expected):
    assert quotes._stored_profit_rate(Decimal(value)) == Decimal(expected)


@pytest.mark.parametrize('value', ['-10000', '10000', '-199999', '-9999.9999996'])
def test_profit_rate_snapshot_overflow_has_actionable_error(value):
    with pytest.raises(AppError, match='亏损率超出可保存范围'):
        quotes._stored_profit_rate(Decimal(value))


@pytest.mark.anyio
async def test_sku_snapshot_rejects_unstorable_profit_rate(case):
    raw, session, quote, version = case
    await build(raw, session, version, cost='complete', amount='20')
    with pytest.raises(AppError, match='亏损率超出可保存范围'):
        await quotes.build_item_snapshot(
            session, version=version, sku_id=1, quantity=Decimal('1'), customer_id=1,
            quoted_price=Decimal('0.0001'), logistics_cost=Decimal('0'),
            opportunity_item_id=None, spec_snapshot=None, remark=None, role_codes=USER.roles)


@pytest.mark.anyio
@pytest.mark.parametrize('price,rejected', [('0.0001', True), ('0.0020', False)])
async def test_basis_refresh_checks_profit_rate_storage(monkeypatch, price, rejected):
    from app.modules.quote.model import QuoteItem, QuoteVersion
    item = QuoteItem(id=1, sku_id=None, quote_version_id=1,
                     quantity=Decimal('1'), quoted_price=Decimal(price),
                     cost_snapshot=Decimal('20'), package_cost_snapshot=Decimal('0'),
                     logistics_cost_snapshot=Decimal('0'), tax_refund_snapshot=Decimal('0'),
                     cost_present_snapshot=True, cost_complete_snapshot=True)
    version = QuoteVersion(id=1, quote_id=1, currency='CNY')
    monkeypatch.setattr(pricing, 'resolve_min_margin', AsyncMock(return_value=(Decimal('0'), True)))
    if rejected:
        with pytest.raises(AppError, match='亏损率超出可保存范围'):
            await quotes.apply_current_basis_to_item(SimpleNamespace(), item, version, user=USER)
    else:
        await quotes.apply_current_basis_to_item(SimpleNamespace(), item, version, user=USER)
        assert item.profit_rate_snapshot == Decimal('-9999.000000')


@pytest.mark.anyio
@pytest.mark.parametrize('discount', [False, True])
async def test_quote_fee_aggregate_overflow_is_rejected_before_storage(case, discount):
    from app.modules.quote.model import QuoteCharge
    raw, session, quote, version = case
    for is_discount in (discount, not discount, discount):
        raw.add(QuoteCharge(quote_version_id=version.id, charge_type='other',
                            amount=Decimal('-60000000000000') if is_discount else Decimal('60000000000000'),
                            is_discount=is_discount))
    raw.flush()
    with pytest.raises(AppError, match='超出可保存范围'):
        await quotes.recalc_version(session, version)


@pytest.mark.anyio
async def test_quote_fee_offset_with_storable_aggregates_remains_valid(case):
    from app.modules.quote.model import QuoteCharge
    raw, session, quote, version = case
    for is_discount in (False, True):
        raw.add(QuoteCharge(quote_version_id=version.id, charge_type='other',
                            amount=Decimal('-60000000000000') if is_discount else Decimal('60000000000000'),
                            is_discount=is_discount))
    raw.flush()
    await quotes.recalc_version(session, version)
    assert version.total_amount == Decimal('0.00')
    assert version.charge_amount == Decimal('60000000000000.00')
    assert version.discount_amount == Decimal('-60000000000000.00')


@pytest.mark.parametrize('value,rejected', [
    ('999999999999.99', False), ('999999999999.9999', False),
    ('1000000000000.00', True), ('999999999999.99996', True),
])
def test_quote_floor_storage_range(value, rejected):
    if rejected:
        with pytest.raises(AppError, match='底价超出可保存范围'):
            quotes._assert_floor_in_range(Decimal(value))
    else:
        quotes._assert_floor_in_range(Decimal(value))


@pytest.mark.anyio
async def test_basis_refresh_rejects_floor_rounding_overflow(monkeypatch):
    from app.modules.quote.model import QuoteItem, QuoteVersion
    item = QuoteItem(id=1, sku_id=None, quote_version_id=1,
                     quantity=Decimal('1'), quoted_price=Decimal('999999999999.9999'),
                     cost_snapshot=Decimal('999999999999.9999'), package_cost_snapshot=Decimal('0'),
                     logistics_cost_snapshot=Decimal('0'), tax_refund_snapshot=Decimal('0'),
                     cost_present_snapshot=True, cost_complete_snapshot=True)
    version = QuoteVersion(id=1, quote_id=1, currency='CNY')
    monkeypatch.setattr(pricing, 'resolve_min_margin', AsyncMock(return_value=(Decimal('0'), True)))
    with pytest.raises(AppError, match='底价超出可保存范围'):
        await quotes.apply_current_basis_to_item(SimpleNamespace(), item, version, user=USER)


@pytest.mark.anyio
async def test_sku_snapshot_rejects_computed_floor_overflow(case, monkeypatch):
    raw, session, quote, version = case
    original = pricing.calculate_price
    async def calculate_with_high_floor(*args, **kwargs):
        result = await original(*args, **kwargs)
        result['minimum_price_cny'] = 1000000000000.00
        kwargs['snapshot_out']['minimum_price_cny'] = Decimal('1000000000000.00')
        return result
    monkeypatch.setattr(pricing, 'calculate_price', calculate_with_high_floor)
    with pytest.raises(AppError, match='底价超出可保存范围'):
        await quotes.build_item_snapshot(
            session, version=version, sku_id=1, quantity=Decimal('1'), customer_id=1,
            quoted_price=Decimal('100'), logistics_cost=Decimal('0'),
            opportunity_item_id=None, spec_snapshot=None, remark=None, role_codes=USER.roles)


@pytest.mark.anyio
async def test_auto_quote_price_and_price_snapshots_keep_decimal_rule(case, monkeypatch):
    from app.modules.pricing.model import PriceRule
    raw, session, quote, version = case
    expected = Decimal('999999999999.9992')
    # SQLite Numeric 自身先经浮点存取，不能作为大额 Decimal 源值的证据。
    # 用原始 Decimal 规则替换查价结果，实际计算和快照构建照常执行。
    rule = PriceRule(sku_id=1, effective_from=date(2020, 1, 1), minimum_price=expected)
    cost = ProductCost(sku_id=1, factory_cost=Decimal('1'), sale_price=expected)
    monkeypatch.setattr(pricing, 'find_price_rule', AsyncMock(return_value=rule))
    # SQLite 的 Numeric 会先经浮点，大额 Decimal 必须直接用内存对象验证计算链
    monkeypatch.setattr(pricing, 'get_effective_cost', AsyncMock(return_value=cost))
    item = await quotes.build_item_snapshot(
        session, version=version, sku_id=1, quantity=Decimal('100'), customer_id=1,
        quoted_price=None, logistics_cost=Decimal('0'), opportunity_item_id=None,
        spec_snapshot=None, remark=None, role_codes=USER.roles)
    assert item.quoted_price == expected
    assert item.standard_price_snapshot == expected
    assert item.recommended_price_snapshot == expected
    assert item.minimum_price_snapshot == expected
    snapshots = {}
    public = await pricing.calculate_price(
        session, sku_id=1, quantity=Decimal('100'), customer_id=1,
        role_codes=USER.roles, snapshot_out=snapshots)
    assert snapshots['recommended_price'] == expected
    assert snapshots['minimum_price_cny'] == expected
    assert isinstance(public['recommended_price'], Decimal)
    assert 'snapshot_out' not in public and 'snapshot_values' not in public


@pytest.mark.anyio
@pytest.mark.parametrize("source, margin, expected_price, target_price", [
    ("computed", None, '180.1234', '180.1234'),
    ("guidance", None, '150', '180.1234'),
    ("agreement", None, '160', '180.1234'),
    ("computed", Decimal("0.20"), None, None),
    ("incomplete", None, None, None),
])
async def test_absolute_profit_target_fills_only_missing_applicable_price(
    case, source, margin, expected_price, target_price,
):
    from app.modules.pricing.model import CustomerPriceRule, PriceRule

    raw, session, _, _ = case
    raw.add(ProductCost(
        sku_id=1, effective_from=date(2020, 1, 1),
        factory_cost=None if source == "incomplete" else Decimal("100.1234"),
        sale_price=Decimal(150) if source in {"guidance", "agreement"} else None,
    ))
    if source in {"guidance", "agreement"}:
        raw.add(PriceRule(sku_id=1, minimum_price=Decimal(150)))
    if source == "agreement":
        raw.add(CustomerPriceRule(customer_id=1, sku_id=1, agreed_price=Decimal(160)))
    raw.flush()
    result = await pricing.calculate_price(
        session, sku_id=1, customer_id=1, quantity=Decimal(1), logistics_cost=Decimal(0),
        target_profit_amount=Decimal(80), target_margin=margin,
    )
    assert result["recommended_price"] == (Decimal(expected_price) if expected_price is not None else None)
    assert result["inputs"]["target_profit_price"] == (Decimal(target_price) if target_price is not None else None)
    assert result["inputs"]["profit_target_met"] is (
        expected_price == target_price if target_price is not None else None
    )


@pytest.mark.anyio
async def test_simulation_without_price_permission_does_not_turn_cost_into_a_candidate(case):
    from app.modules.pricing import router
    from app.modules.pricing.schema import PricingSimulation
    from tests.conftest import make_user

    raw, session, _, _ = case
    raw.add(ProductCost(
        sku_id=1, effective_from=date(2020, 1, 1), purchase_cost=Decimal(100),
        production_cost=Decimal(0), package_cost=Decimal(0), processing_cost=Decimal(0),
    ))
    raw.flush()
    actor = make_user(1, permissions=("product:view",), data_scope="all")
    payload = PricingSimulation(base={"sku_id": 1, "quantity": 1, "logistics_cost": 0, "target_profit_amount": 80})
    result = (await router.simulate_pricing(payload, actor, session))["data"]
    assert result["recommended_price"] is None
    assert result["scenarios"] == []


@pytest.mark.anyio
@pytest.mark.parametrize('changes,expected_source', [
    ({'quoted_price': Decimal('101')}, None),
    ({'quoted_price': Decimal('100'), 'quantity': Decimal('2')}, 'general'),
    ({'remark': '只改备注'}, 'general'),
])
async def test_edit_price_marks_manual_only_on_actual_price_change(case, changes, expected_source):
    from app.modules.quote.schema import QuoteItemUpdate
    raw, session, quote, version = case
    item = await build(raw, session, version, cost='complete')
    item.price_source = 'general'
    raw.commit()
    await quote_router.update_item(item.id, QuoteItemUpdate(**changes), REQUEST, USER, session)
    assert item.price_source == expected_source


@pytest.mark.anyio
@pytest.mark.parametrize('specific', [False, True])
async def test_lookup_keeps_decimal_unit_price_for_quote_callers(case, monkeypatch, specific):
    from app.modules.pricing.model import PriceRule, CustomerPriceRule
    from app.modules.customer.model import Customer
    raw, session, quote, version = case
    expected = Decimal('999999999999.9992')
    rule = PriceRule(sku_id=1, minimum_price=expected)
    # SQLite 的 Numeric 会先经浮点，大额 Decimal 必须直接用内存对象验证查价链
    monkeypatch.setattr(pricing, 'get_effective_cost', AsyncMock(return_value=ProductCost(
        sku_id=1, factory_cost=Decimal('1'), sale_price=expected)))
    agreed = CustomerPriceRule(customer_id=1, sku_id=1, agreed_price=expected) if specific else None
    monkeypatch.setattr(pricing, 'find_price_rule', AsyncMock(return_value=rule))
    monkeypatch.setattr(pricing, 'find_customer_price', AsyncMock(return_value=agreed))
    exact = {}
    data = await pricing.lookup_applicable_price(
        session, customer=raw.get(Customer, 1), sku_id=1, quantity=Decimal('100'), snapshot_out=exact)
    assert exact['unit_price'] == expected
    assert data['unit_price'] == expected
    assert 'snapshot_out' not in data


@pytest.mark.anyio
@pytest.mark.parametrize('status', ['pending', 'approved'])
@pytest.mark.parametrize('entry', ['price', 'cost'])
async def test_refresh_locked_version_preserves_item(case, status, entry):
    raw, session, quote, version = case
    item = await build(raw, session, version, cost='complete')
    item.price_source = 'general'
    version.approval_status = status
    raw.commit()
    before = (item.quoted_price, item.cost_snapshot, item.price_source, version.total_amount)
    with pytest.raises(AppError):
        if entry == 'price':
            await quote_router.price_refresh(version.id, REQUEST, USER, session)
        else:
            await quote_router.cost_refresh(version.id, REQUEST, USER, session)
    assert (item.quoted_price, item.cost_snapshot, item.price_source, version.total_amount) == before


@pytest.mark.anyio
async def test_accepted_historical_foreign_quote_cannot_create_order(case):
    from app.modules.order import service as orders
    from app.modules.order.model import SalesOrder

    raw, session, quote, version = case
    await build(raw, session, version, cost="complete")
    quote.status = "accepted"
    version.approval_status = "approved"
    version.accepted_at = version.sent_at = NOW
    version.currency = "USD"
    with pytest.raises(AppError, match="人民币"):
        await orders.create_order_from_quote(session, version=version, user_id=USER.id, delivery_date=NOW.date())
    assert raw.query(SalesOrder).count() == 0


@pytest.mark.anyio
@pytest.mark.parametrize(("amount", "payer", "code"), [("25.50", "客户承担", "customer"), ("0", "公司承担", "company")])
async def test_pending_quote_can_confirm_freight_without_reopening_approval(case, amount, payer, code):
    from app.modules.quote.model import QuoteCharge
    from app.modules.quote.schema import QuoteChargeInput

    raw, session, _, version = case
    raw.query(QuoteCharge).filter_by(quote_version_id=version.id).delete()
    version.approval_status = "pending"
    version.submitted_at = NOW
    raw.commit()
    raw.refresh(version)
    submitted_at = version.submitted_at

    result = await quote_router.add_charge(
        version.id, QuoteChargeInput(charge_type="logistics", amount=Decimal(amount), freight_payer=code),
        REQUEST, USER, session,
    )

    freight = raw.query(QuoteCharge).filter_by(quote_version_id=version.id).one()
    assert freight.amount == version.logistics_amount == Decimal(amount)
    assert result["data"]["freight_payer"] == payer
    assert result["data"]["freight_payer_code"] == freight.freight_payer == code
    assert quotes.quote_freight_unconfirmed_reason([freight]) is None
    assert version.approval_status == "pending"
    assert version.submitted_at == submitted_at


@pytest.mark.anyio
async def test_accepted_quote_keeps_freight_and_sent_status_frozen(case):
    _, _, _, version = case
    version.approval_status = "approved"
    version.accepted_at = version.sent_at = NOW
    freight = {"charge_type": "logistics"}
    for before, after in [(None, freight), (freight, freight), (freight, None)]:
        with pytest.raises(AppError, match="新建报价版本"):
            await quotes.ensure_charge_change_allowed(version, before=before, after=after)
        assert version.sent_at == NOW
    version.accepted_at = None
    await quotes.ensure_charge_change_allowed(version, before=freight, after=freight)
    assert version.sent_at is None
