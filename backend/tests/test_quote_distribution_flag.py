import pytest
from app.modules.quote import router
from app.modules.quote.schema import QuoteVersionUpdate, QuoteCreate
from test_batch7_cost_lifecycle import case, REQUEST, USER
from test_quote_invoice import setup


@pytest.mark.anyio
async def test_distribution_flag_only_changes_when_requested(case):
    db, session, quote, version, item = await setup(case)
    assert QuoteCreate().distribution_pricing is False
    assert not version.distribution_pricing
    for enabled in (True, False):
        result = await router.update_version(version.id, QuoteVersionUpdate(
            distribution_pricing=enabled), REQUEST, USER, session)
        assert result['data']['distribution_pricing'] is enabled
        await router.update_version(version.id, QuoteVersionUpdate(remark='说明'), REQUEST, USER, session)
        db.refresh(version)
        assert version.distribution_pricing is enabled
