"""退休的 AI 商机工具不能被新会话暴露，也不能执行旧确认卡。"""
import pytest
from app.modules.agent import tools
from conftest import make_user

@pytest.mark.parametrize('name', ['list_opportunities','get_opportunity_detail','update_opportunity_next_action'])
def test_retired_tool_not_advertised_even_for_admin(name):
    user=make_user(1,roles={'admin'})
    assert name not in tools.TOOLS
    exposed={x['function']['name'] for x in tools.openai_tools(user,query='帮我推进商机并报价')}
    assert name not in exposed
