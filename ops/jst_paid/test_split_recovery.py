import asyncio

import pytest

from split_recovery import recover


def order(oid, status, split, *, ref="platform-1", receipt="same", shop="4"):
    return dict(order_id=str(oid), status=status, is_split=split,
                shop_id=shop, online_order_no=ref, source_payment_id=receipt,
                amount="100", order_type="普通订单,供销Plus")


def test_web_reference_recovers_only_a_unique_payment_matched_parent():
    requested = []

    async def reader(params):
        refs = params["so_ids"]
        requested.append(refs)
        return dict(items=[order(10, "Split", False), order(11, "Sent", True),
                           order(12, "Sent", True, receipt="different")]
                    if refs == ["platform-1"] else [], has_next=False)

    def browser(ids):
        assert ids == [11, 12]
        return {11: "platform-1", 12: "platform-1"}

    found, hints = asyncio.run(recover({11: ("4", "short-ref"), 12: ("4", None)},
                                       reader=reader, browser=browser, check=lambda **_: None))
    assert requested == [["short-ref"], ["platform-1"]]
    assert set(hints) == {11, 12}
    assert set(found) == {11}
    assert found[11][0]["original_order_id"] == 10


@pytest.mark.parametrize("parents", [[], [10, 20]])
def test_browser_hint_does_not_create_an_unverified_relationship(parents):
    async def reader(params):
        return dict(items=[order(11, "Sent", True),
                           *(order(oid, "Split", False) for oid in parents)], has_next=False)

    found, hints = asyncio.run(recover({11: ("4", None)}, reader=reader,
                                       browser=lambda _: {11: "platform-1"}, check=lambda **_: None))
    assert hints == {11: "platform-1"}
    assert not found


def test_incomplete_query_does_not_link_even_if_first_page_contains_parent():
    async def reader(params):
        return dict(items=[order(10 + params["page_index"], "Split", False)], has_next=True)

    with pytest.raises(ValueError, match="分页未查完"):
        asyncio.run(recover({99: ("4", "platform-1")}, reader=reader,
                            browser=lambda _: pytest.fail("invalid API page cannot lead to web import"),
                            check=lambda **_: None))


def test_payment_log_never_bypasses_ambiguous_api_group():
    async def reader(params):
        return dict(items=[order(10, "Split", False), order(20, "Split", False)], has_next=False)

    blocked = set()
    asyncio.run(recover({11: ("4", None)}, reader=reader, blocked=blocked,
                        browser=lambda _: {11: "platform-1"}, check=lambda **_: None))
    assert 11 in blocked


def test_partial_web_scope_stops_before_export(monkeypatch):
    import json
    import sys
    from pathlib import Path
    from types import SimpleNamespace
    import split_recovery as recovery

    def unexpected(*args):
        pytest.fail("partial web scope cannot reach export")
    monkeypatch.setitem(sys.modules, "pricing", SimpleNamespace(export=unexpected, ScopeMismatch=RuntimeError))
    monkeypatch.setattr(recovery.subprocess, "run",
                        lambda *a, **kw: SimpleNamespace(returncode=0, stdout=json.dumps(["11"])))
    with pytest.raises(ValueError, match="非合并拆单"):
        recovery.collect_payments([11, 12], {}, Path("export.cjs"), "browser",
                                  lambda **kw: None, float("inf"))
