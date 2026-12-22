from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

from app.modules.analytics.distribution_prices import price_index, check_prices

now = datetime(2026, 12, 1, tzinfo=UTC)


def line(code='A', freight='0', day=0):
    version = SimpleNamespace(id=day, accepted_at=now + timedelta(days=day),
                              valid_until_snapshot=None, logistics_amount=Decimal(freight))
    return version, 'Q1', SimpleNamespace(sku_code_snapshot=code, quantity=100, quoted_price=Decimal('49.00'))


def check(rows, values):
    pairs = [({'id': str(i), 'freight': '42'}, {'code': 'A', 'qty': '1', 'price': v})
             for i, v in enumerate(values)]
    times = {r['id']: now for r, _ in pairs}
    return check_prices(pairs, set(times), times, price_index(rows))


def test_reuse_inclusive_price_without_order_freight_or_quantity_match():
    result = check([line(), line(day=1, freight='100')], ['49', '48', '50'])
    assert result['checked'] == 3 and result['mismatches'] == 2
    assert result['example']['expected'] == '49.00'


def test_no_quote_no_alert():
    assert check([line('B')], ['49']) == dict(checked=0, unavailable=0, mismatches=0, example=None, differences=[])


def test_shared_freight_not_guessed():
    assert check([line(freight='700')], ['49'])['unavailable'] == 1
    assert check([line(), line('B')], ['49'])['mismatches'] == 0


def test_missing_price_and_non_distribution():
    assert check([line()], [None])['unavailable'] == 1
    assert not check_prices([({'id': '1'}, {})], set(), {'1': now}, price_index([line()]))['checked']


def test_quote_lookup_in_isolated_db():
    import asyncio
    from app.modules.product import model  # noqa: F401
    from sqlalchemy.orm import Session
    from conftest import make_engine, SyncSessionAsAsync
    from app.modules.analytics.distribution_prices import customer_prices
    from app.modules.quote.model import Quote, QuoteVersion, QuoteItem

    with Session(make_engine()) as db:
        for table in (Quote, QuoteVersion, QuoteItem):
            table.__table__.create(db.get_bind(), checkfirst=True)
        db.add(Quote(id=1, quote_no='Q1', current_version_id=1, customer_id=3, owner_id=4, status='accepted'))
        db.add(QuoteVersion(id=1, quote_id=1, version_no=1, created_at=now, accepted_at=now, logistics_amount=0))
        db.add(QuoteItem(id=1, quote_version_id=1, sku_code_snapshot='A', quantity=100, quoted_price=Decimal('49.00')))
        db.flush()
        session = SyncSessionAsAsync(db)
        assert not asyncio.run(customer_prices(session, 3, [4]))
        db.get(QuoteVersion, 1).distribution_pricing = True
        db.flush()
        assert not asyncio.run(customer_prices(session, 3, [5]))
        assert not asyncio.run(customer_prices(session, 2, None))
        assert asyncio.run(customer_prices(session, 3, [4]))['A'][0][-1] == 49

def test_display_both_prices_and_signed_per_unit_difference():
    same = check([line()], ['49'])['example']
    assert same['actual'] == '49' and same['expected'] == '49.00' and Decimal(same['delta']) == 0
    rows = check([line()], ['47.50', '49', '49.30'])['differences']
    assert [(r['order'], r['number'], r['actual'], r['expected'], r['delta']) for r in rows] == [
        ('0', 'Q1', '47.50', '49.00', '-1.50'), ('2', 'Q1', '49.30', '49.00', '0.30')]


def test_each_sku_uses_its_own_price_without_regional_fees():
    a, b = line(), line('B')
    b[2].quoted_price = Decimal('36.50')
    pairs = [
        ({'id': '1', 'freight': '3'}, {'code': 'A', 'qty': '1', 'price': '49'}),
        ({'id': '2', 'freight': '5'}, {'code': 'B', 'qty': '2', 'price': '35.50'}),
    ]
    times = {'1': now, '2': now}
    result = check_prices(pairs, set(times), times, price_index([a, b]))
    assert result['checked'] == 2 and result['unavailable'] == 0
    assert result['differences'] == [dict(order='2', number='Q1', actual='35.50',
                                          expected='36.50', delta='-1.00')]
    b[2].quoted_price = None
    assert check([a, b], ['49'])['checked'] == 1


def test_explicit_order_rates_only_no_derived_kit_price():
    from app.modules.analytics.distribution_prices import distribution_rates
    quote = line()
    quote[2].quoted_price = Decimal('1.3950')
    index = price_index([quote])
    pairs = [({'id': '1'}, {'code': 'A', 'price': '1.394985'})]
    item = dict(sku='A', quantity='2000', price='1.3950', amount='2789.97')
    def run(i):
        return check_prices(pairs, {'1'}, {'1': now}, index, {'1': distribution_rates([i])})
    assert run(item)['mismatches'] == 0
    assert run(dict(item, price='1.3949'))['mismatches'] == 1
    for change in (dict(gift=True), dict(bundle='KIT'), dict(price=None)):
        assert run(dict(item, **change))['unavailable'] == 1
