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
