"""只拦截没有范围条件的简短客户名单问法，不改写复杂业务请求。"""
import re

CLARIFICATION = '你想看哪一份名单？\n\n1. 我负责跟进的全部客户\n2. 较长时间未联系、按工作台规则需要跟进的客户'

SCOPE_CHOICES = {'1': 'directory', '第一种': 'directory', '第一个': 'directory', '2': 'stale', '第二种': 'stale', '第二个': 'stale'}

_AMBIGUOUS = re.compile(
    r'^(?:请|麻烦)?(?:帮我)?(?:查询|查看|查一下|查|看看|看一下|看|列出|找一下|找)?'
    r'(?:我(?:的)?|目前|现在)?(?:'
    r'(?:要|需要|需|该|应该)跟进的?客户(?:有哪些|都有哪些|都有谁|有谁|有多少家?|名单|列表|数量|总数)?'
    r'|(?:有)?哪些客户(?:需要|要|该|应该)跟进)$'
)


def is_ambiguous_customer_list(text: str) -> bool:
    return bool(_AMBIGUOUS.fullmatch(re.sub(r'[\s？?，,。.!！]', '', text)))


def previous_customer_scope(history: list[dict]) -> str | None:
    """只继承紧邻上一轮用户明确的范围，不从模型答案或更早话题推定。"""
    index = next((i for i in range(len(history) - 2, -1, -1) if history[i]['role'] == 'user'), None)
    previous = str(history[index].get('content') or '') if index is not None else ''
    if index is not None and index > 0 and history[index - 1].get('content') == CLARIFICATION:
        choice = re.sub(r'[\s。.!！]', '', previous)
        if choice in SCOPE_CHOICES:
            return SCOPE_CHOICES[choice]
    if '客户' not in previous or re.search(r'不要|不是|不看|别查|排除|创建|记录|怎么|如何|分别|同时|以及|同事|其他人|部门|公司', previous):
        return None
    directory = bool(re.search(r'我名下|我负责|我跟进|本人负责|我(?:的)?(?:全部|所有)|本人(?:的)?(?:全部|所有)', previous))
    stale = bool(re.search(r'冷落|太久|长期|尽快|待跟进|需要联系|需联系|没联系|未联系|没跟进|未跟进', previous))
    if directory == stale:
        return None
    return 'directory' if directory else 'stale'


def current_customer_scope_choice(history: list[dict]) -> str | None:
    if len(history) >= 2 and history[-2].get('role') == 'assistant' and history[-2].get('content') == CLARIFICATION:
        return SCOPE_CHOICES.get(str(history[-1].get('content') or '').strip())
    return None
