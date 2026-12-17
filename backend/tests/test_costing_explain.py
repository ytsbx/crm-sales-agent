import copy
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from app.modules.quote import costing_explain as mod


@pytest.fixture
def client(monkeypatch):
    import openai
    monkeypatch.setattr(mod.settings, "agent_commentary_enabled", True)
    monkeypatch.setattr(mod.settings, "deepseek_api_key", "mock")
    create = AsyncMock(return_value=NS(choices=[NS(message=NS(content="[1]"))]))
    fake = NS(chat=NS(completions=NS(create=create)), close=AsyncMock())
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kw: fake)
    return create


@pytest.mark.anyio
async def test_privacy(client):
    sheet = dict(number="secret", context={"name": "secret"}, data={"currency": "CNY"},
                 changes=[dict(name="secret", usage="0.2", cost="2.1000", unit="secret", source="secret")])
    orig = copy.deepcopy(sheet)
    assert "单件成本增加2.1000元" in await mod.explain(sheet)
    assert sheet == orig
    sent = client.call_args.kwargs
    assert "tools" not in sent and "secret" not in str(sent)
    assert json.loads(sent["messages"][1]["content"]) == [dict(row=1, usage="0.2", cost="2.1000")]
    client.return_value.choices[0].message.content = "实耗100米"
    assert await mod.explain(sheet) == mod.UNAVAILABLE
    client.side_effect = TimeoutError()
    assert await mod.explain(sheet) == mod.UNAVAILABLE


@pytest.mark.anyio
async def test_no_request(client):
    sheet = dict(data={"currency": "CNY"}, changes=[])
    assert "暂无" in await mod.explain(sheet)
    assert "无差异" in await mod.explain(dict(sheet, comparable=True))
    assert await mod.explain(dict(sheet, changes=[{"price":"secret"}])) == mod.UNAVAILABLE
    with pytest.raises(ValueError):
        await mod.explain(dict(sheet, data={"currency":"USD"}))
    client.assert_not_called()


@pytest.mark.anyio
async def test_only_local_labels_and_checked_reasons(client):
    result = await mod.explain(dict(data={"currency":"CNY"}, comparable=True, changes=[
        dict(name="夹网布", usage="0.2", unit="米", cost="2", price="0", loss="0")]))
    assert "夹网布" in result and "0.2米" in result and "核对单件定额" in result
    assert "夹网布" not in str(client.call_args)
