"""客户六阶段自动推导（customer/stage.py derive_stage）的纯函数测试。"""

import pytest

from app.modules.customer.stage import (
    REPEAT_ORDER_THRESHOLD,
    STABLE_ORDER_THRESHOLD,
    STAGE_FIRST_ORDER,
    STAGE_QUOTE,
    STAGE_REPEAT,
    STAGE_SAMPLE,
    STAGE_STABLE,
    STAGE_UNDERSTANDING,
    derive_stage,
)


class TestDeriveStage:
    def test_no_facts_is_understanding(self):
        assert derive_stage(0, 0, 0) == STAGE_UNDERSTANDING

    def test_quote_only(self):
        assert derive_stage(0, 0, 1) == STAGE_QUOTE
        assert derive_stage(0, 0, 5) == STAGE_QUOTE

    def test_sample_beats_quote(self):
        assert derive_stage(0, 1, 3) == STAGE_SAMPLE

    def test_first_order(self):
        assert derive_stage(1, 2, 3) == STAGE_FIRST_ORDER

    def test_repeat_order(self):
        assert derive_stage(2, 1, 1) == STAGE_REPEAT

    def test_stable_repurchase(self):
        assert derive_stage(3, 0, 0) == STAGE_STABLE
        assert derive_stage(10, 0, 0) == STAGE_STABLE

    def test_thresholds_are_two_and_three(self):
        assert REPEAT_ORDER_THRESHOLD == 2
        assert STABLE_ORDER_THRESHOLD == 3

    def test_order_count_overrides_everything(self):
        """有单之后打样/报价数量不再影响阶段。"""
        assert derive_stage(2, 99, 99) == STAGE_REPEAT

    @pytest.mark.parametrize(
        "order_count,expected",
        [(0, None), (1, STAGE_FIRST_ORDER), (2, STAGE_REPEAT), (3, STAGE_STABLE)],
    )
    def test_order_ladder(self, order_count, expected):
        result = derive_stage(order_count, 0, 0)
        if expected is None:
            assert result == STAGE_UNDERSTANDING
        else:
            assert result == expected


def test_independent_customer_records():
    from app.modules.customer.stage import customer_stages
    assert customer_stages(3, 1, 5) == ("quote", "sample", "first_order", "repeat", "stable")
    assert customer_stages(0, 0, 0) == ("understanding",)
    assert customer_stages(0, 1, 3) == ("quote", "sample")


@pytest.mark.anyio
async def test_stage_filters_before_paging_and_preserves_scope(monkeypatch):
    from sqlalchemy.orm import Session
    from conftest import make_engine, make_user, SyncSessionAsAsync
    from app.modules.customer import router, stage
    from app.modules.customer.model import Customer, CustomerFollower

    facts = [(0, 0, 0), (0, 0, 1), (0, 1, 0), (1, 0, 0), (2, 0, 0), (3, 0, 0)]
    calls = []
    async def counts(session, ids, user):
        calls.append(tuple(ids))
        return {cid: facts[(cid - 1) % 6] for cid in ids}
    monkeypatch.setattr(stage, 'stage_counts_map', counts)
    from app.core.base import Base
    from app.modules.settings.model import SystemSetting
    from app.modules.customer.model import Tag, customer_tags
    from app.modules.order.jst_order_store import JstOrder
    from app.modules.shipment.model import JstShipment
    engine = make_engine()
    Base.metadata.create_all(engine, tables=[
        SystemSetting.__table__, JstOrder.__table__, JstShipment.__table__, Tag.__table__, customer_tags,
    ])
    try:
        with Session(engine) as raw:
            for i in range(1, 15):
                raw.add(Customer(id=i, name=f"客户{i}" if i != 13 else "其他", level="A"))
                if i != 14:
                    raw.add(CustomerFollower(customer_id=i, user_id=1, source="manual"))
            raw.flush()
            args = dict(user=make_user(1, permissions=("customer:view",)), session=SyncSessionAsAsync(raw),
                        keyword="客户", level="A")
            dist = (await router.customers_stage_distribution(**args))["data"]
            assert len(dist) == 6
            for i, entry in enumerate(dist, 1):
                assert entry["total"] == 12
                expected = [cid for cid in range(12, 0, -1)
                            if entry["stage"] in stage.customer_stages(*facts[(cid-1) % 6])]
                assert entry["count"] == len(expected)
                for page in (1, 2):
                    calls.clear()
                    data = (await router.list_customers(**args, stage=entry["stage"], page=page, page_size=1))["data"]
                    assert len(calls) == 1
                    assert data["total"] == entry["count"]
                    assert [item["id"] for item in data["items"]] == [expected[page-1]]
                    assert data["items"][0]["recent_order_count"] == facts[(expected[page - 1] - 1) % 6][0]
            args["keyword"] = "其他"
            assert (await router.list_customers(**args, stage="quote", page=1, page_size=20))["data"]["total"] == 0
    finally:
        engine.dispose()


@pytest.mark.anyio
async def test_quote_customer_counts_visible_drafts_once():
    from sqlalchemy.orm import Session
    from conftest import make_engine, make_user, SyncSessionAsAsync
    from app.modules.customer import stage
    from app.modules.customer.model import Customer, CustomerFollower
    from app.modules.quote.model import Quote, QuoteVersion
    from app.modules.order.jst_order_store import JstOrder
    from app.modules.shipment.model import JstShipment
    from app.modules.sample.model import SampleRequest
    engine = make_engine()
    try:
        for model in (Customer, CustomerFollower, Quote, QuoteVersion, SampleRequest, JstOrder, JstShipment):
            model.__table__.create(engine, checkfirst=True)
        with Session(engine) as raw:
            raw.add_all([Customer(id=1, name="甲"), Customer(id=2, name="乙")])
            for i, owner in enumerate([1, 1, 2], 1):
                raw.add(Quote(id=i, quote_no=f"Q{i}", customer_id=owner, owner_id=owner, status="draft"))
            raw.flush()
            user = make_user(1, permissions=("customer:view", "quote:view"), data_scope="all")
            data = await stage.stage_distribution(SyncSessionAsAsync(raw), [1, 2], user)
            assert [r['count'] for r in data] == [1, 1, 0, 0, 0, 0]
            assert data[0]['total'] == 2
    finally:
        engine.dispose()
