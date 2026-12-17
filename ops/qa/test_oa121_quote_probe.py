"""Run with backend tests/conftest.py on the isolated in-memory board fixture."""
import pytest
from sqlalchemy import text
from oa121_quote_probe import SQL
from app.modules.oa.source_mapping import MissingEvidence, quote_comparison
from app.modules.quote.model import Quote, QuoteVersion, QuoteItem
from app.modules.quote.service import strip_comparison_cost
from conftest import make_user
from test_shipment_board import board, NOW


@pytest.mark.anyio
@pytest.mark.parametrize('second', [None, 1, 2])
async def test_pair_scope(board, second):
    db, session = board
    for model in (Quote, QuoteVersion, QuoteItem):
        model.__table__.create(db.get_bind(), checkfirst=True)
    db.add(Quote(id=1, quote_no='QA', current_version_id=2, owner_id=101, customer_id=1))
    for v in (1, 2):
        db.add(QuoteVersion(id=v, quote_id=1, version_no=v, created_at=NOW))
        for index, sku in enumerate([1, second] if second else [1]):
            db.add(QuoteItem(id=v+10*index, quote_version_id=v, sku_id=sku, quantity=50,
                 sku_code_snapshot=f'QA{sku}', spec_snapshot='10cm', master_version_no=1,
                 unit_snapshot='件', cost_present_snapshot=True, cost_complete_snapshot=True,
                 cost_snapshot=10+v))
    db.commit()
    stats = db.execute(text(SQL)).mappings().one()
    assert stats['matching_before_process'] == int(second is None)
    assert stats['multi_same_unique_skus'] == int(second == 2)
    args = dict(quote_id=1, base_version=1, current_version=2, as_of=NOW, revision=1)
    with pytest.raises(PermissionError):
        await quote_comparison(session, user=make_user(permissions=('quote:view',)), **args)
    user = make_user(permissions=('quote:view','price:manage'), data_scope='all')
    if second:
        with pytest.raises(MissingEvidence):
            await quote_comparison(session, user=user, **args)
    else:
        result = await quote_comparison(session, user=user, **args)
        assert not result.comparable and '工艺' in result.reason
        result = await quote_comparison(session, user=user, process_refs={1:'p1',2:'p1'}, **args)
        assert result.comparable
        for field in ('unit_floor','profit_delta','margin_delta','unit_standard'):
            assert field not in result.model_dump_json()


def test_internal_diff_is_not_public():
    payload = strip_comparison_cost(dict(versions=[dict(unit_floor=9,unit_cost=8)],
        diffs=[dict(profit_delta_exact='2',margin_delta=0.1)]))
    assert payload['versions'][0] == dict(unit_floor=None,unit_cost=None)
    assert payload['diffs'][0]['profit_delta_exact'] == '2'


@pytest.mark.anyio
async def test_multiline_evidence(board):
    from app.modules.oa.source_mapping import quote_line_reviews
    db, session = board
    for model in (Quote, QuoteVersion, QuoteItem):
        model.__table__.create(db.get_bind(), checkfirst=True)
    db.add(Quote(id=1, quote_no='QA', current_version_id=2, owner_id=101, customer_id=1))
    refs = {}
    for version, skus in [(1, [1, 2, 3, 3, 4, 5]), (2, [5, 3, 2, 1, 6])]:
        db.add(QuoteVersion(id=version, quote_id=1, version_no=version, created_at=NOW))
        for index, sku in enumerate(skus):
            key = version * 10 + index
            refs[key] = 'process-1'
            db.add(QuoteItem(id=key, quote_version_id=version, sku_id=sku, quantity=50,
                sku_code_snapshot=f'QA{sku}', spec_snapshot='10cm', unit_snapshot='件',
                cost_present_snapshot=sku != 2, cost_complete_snapshot=True,
                cost_snapshot=0 if sku == 1 else version))
    db.commit()
    args = dict(quote_id=1, base_version=1, current_version=2, as_of=NOW, revision=1)
    with pytest.raises(PermissionError):
        await quote_line_reviews(session, user=make_user(permissions=('quote:view',)), **args)
    args['user'] = make_user(permissions=('quote:view','price:manage'), data_scope='all')
    rows = await quote_line_reviews(session, process_refs=refs, **args)
    assert len(rows) == 6
    assert rows[0].comparison.comparable and rows[0].current_ids == (23,)
    assert rows[1].comparison is None and '成本' in rows[1].reason
    assert rows[2].base_ids == (12, 13) and '唯一' in rows[2].reason
    assert rows[3].reason == '本版移除'
    assert rows[4].comparison.comparable and rows[4].current_ids == (20,)
    assert rows[5].reason == '本版新增'
    assert '工艺' in (await quote_line_reviews(session, **args))[0].reason
    db.get(QuoteVersion, 2).currency = 'USD'
    db.flush()
    with pytest.raises(ValueError, match='人民币'):
        await quote_line_reviews(session, **args)
