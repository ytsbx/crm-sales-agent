"""Verified CRM usage paths that depend on the current account's permissions."""

import re
import unicodedata

from app.core.deps import CurrentUser
from app.modules.agent.usage_catalog import ACTIONS, MODULES, MODULE_BY_NAME


def _can(user: CurrentUser, *permissions: str) -> bool:
    return "admin" in user.roles or all(user.has(code) for code in permissions)


def _library(user: CurrentUser) -> str:
    if not _can(user, "order:view"):
        return "CRM 有资料库。当前账号缺少「查看订单」权限，无法查看或下载资料，请联系管理员。"
    if not _can(user, "order:manage", "file:manage"):
        return ("打开[资料库](/library)，按标题查看和下载培训资料。上传需要「订单管理」和「文件管理」权限，"
                "请有权限的同事上传产品手册、报价流程或培训课件。")
    return ("打开[资料库](/library) → 填写「资料名称」→「选择文件」→「上传资料」。"
            "可以把产品手册、报价流程和培训课件放在这里。有资料查看权限的同事可以按标题查找并下载。")


def _training(user: CurrentUser) -> str:
    library = _library(user)
    if _can(user, "task:view", "task:manage"):
        return (
            f"{library}\n\n需要跟进完成情况时，可在[销售任务](/tasks)布置练习，"
            "例如看产品规格、做核价试算。"
        )
    return library


def _product_learning(user: CurrentUser) -> str:
    if not _can(user, "product:view"):
        return f"当前账号缺少「查看产品」权限，请联系管理员。\n\n{_library(user)}"
    return ("从[产品中心](/products)按分类或名称找产品，打开详情的「规格 SKU」，"
            "先看规格、单位、起订量和包装。熟悉后，可以到[价格中心](/prices)用「核价试算」练习。"
            f"\n\n{_library(user)}")


def _can_setup_targets(user: CurrentUser) -> bool:
    return "admin" in user.roles or ("sales_manager" in user.roles and _can(user, "task:manage"))


def _sales_targets(user: CurrentUser, *, setup: bool) -> str:
    path = "[销售任务 → 月度目标](/tasks?view=goals)"
    if not _can(user, "customer:view", "task:view"):
        return "月度目标在「销售任务」，需要同时具备查看客户和查看任务的权限。"
    if setup and _can_setup_targets(user):
        return (f"打开{path} →「设置月度目标」，选择月份和考核对象（全公司、部门或个人），"
                "填写聚水潭线下业务金额目标，再点「保存目标」。本月个人目标会备好周计划草稿，主管确认后才派发。")
    if not setup:
        return (
            f"打开{path}，按月查看聚水潭线下业务目标和实际完成情况。按出库单建单日归期，待出库计入、作废取消剔除，供销单列，已确认退货及仅退款扣回原销售月。"
            "点「查看明细」核对数据，缺日期、金额或归属时先看待补齐提示。"
            + ("要设置考核值，点「设置月度目标」。" if _can_setup_targets(user) else
               "设置目标由管理员或有任务管理权限的销售主管操作。")
        )
    return f"打开{path}可查看目标。设置目标需要管理员或具备任务管理权限的销售主管，请联系主管。"


def _sales_target_purpose(user: CurrentUser) -> str:
    return (
        "销售目标用来给全公司、部门或个人设置月度考核，并跟踪实际完成情况，"
        "金额按聚水潭有效出库单建单日的线下业务金额计；新老客目标待历史核全后再启用达成率。\n\n"
        + _sales_targets(user, setup=False)
    )


def _weekly_plan(user: CurrentUser) -> str:
    if not _can(user, "customer:view", "task:view"):
        return "周计划在「销售任务」，需要同时具备查看客户和查看任务的权限。"
    path = "[销售任务 → 周计划](/tasks?view=weeks)"
    if not _can(user, "task:manage"):
        return f"打开{path}查看。周目标可以单独填写，制定计划需要任务管理权限。"
    return (f"打开{path}，选择周和员工，点「制定周计划」。周目标可单独填写，无需先设月度目标。"
            "添加任务后点「提交主管确认」，主管确认后才派发到任务列表。已设置个人月目标时，每周一自动生成草稿。")


def _sales_target_tasks(user: CurrentUser) -> str:
    return (
        f"{_sales_targets(user, setup=False)}\n\n"
        "月度目标用于看考核完成情况；周目标可单独填写。完成任务不会直接增加业绩。\n\n"
        + _weekly_plan(user) + "\n\n"
        + _module_guide(
            user, "销售任务",
            "点「新建任务」，填写具体行动和截止时间，再点「创建」。例如「周五前跟进待回款订单」。",
            ("task:manage",),
        )
    )


def _module_access(user: CurrentUser, permissions: tuple[str, ...]) -> bool:
    return not permissions or any(_can(user, code) for code in permissions)


def _module_guide(user: CurrentUser, name: str, action: str = "", required: tuple[str | tuple[str, ...], ...] = ()) -> str:
    path, permissions, description = MODULE_BY_NAME[name]
    if not _module_access(user, permissions):
        if name == "系统设置":
            return "个人账号资料和密码在[我的](/settings?tab=profile)；管理配置需要系统设置管理权限。"
        return f"CRM 有「{name}」。当前账号缺少该模块的查看权限，请联系管理员。"
    if name == "企业微信" and "预览生成线索" in action:
        from app.core.config import settings
        if settings.scheduler_enabled:
            return "打开[企业微信](/wecom)核对待处理原因。符合条件的好友会自动生成线索，无需人工确认。"
    if any(not _module_access(user, (rule,) if isinstance(rule, str) else rule) for rule in required):
        return f"可打开[{name}]({path})查看；当前账号缺少执行该操作的权限。"
    return f"打开[{name}]({path})。{action or description}"


def prompt_guidance(user: CurrentUser) -> str:
    """Keep the model's answers to paraphrases aligned with direct guidance."""
    return "\n".join((
        *(f"- {name}：{_module_guide(user, name)}" for name, *_ in MODULES),
        "以下是按当前账号核实的操作路径：",
        *(f"- {aliases[0]}：{_module_guide(user, name, action, required)}" for aliases, name, required, action in ACTIONS),
        f"- 新人学习产品：{_product_learning(user)}",
        f"- 沉淀新人培训：{_training(user)}",
        f"- 查看销售目标：{_sales_targets(user, setup=False)}",
        f"- 设置销售目标：{_sales_targets(user, setup=True)}",
        f"- 把销售目标拆成任务：{_sales_target_tasks(user)}",
    ))


def _normalize_question(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


# Roles order the starting points; the permission check determines what is shown.
_STARTING_MODULES = {
    "admin": ("系统设置", "数据分析", "企业微信"),
    "sales_manager": ("审批中心", "客户中心", "销售任务"),
    "salesperson": ("线索中心", "客户中心", "报价中心"),
    "finance": ("回款中心", "订单中心", "审批中心"),
    "product_reviewer": ("新品洞察", "产品中心", "定制需求"),
}


def _starting_points(user: CurrentUser) -> str:
    ordered = dict.fromkeys(
        name
        for role, names in _STARTING_MODULES.items()
        if role in user.roles
        for name in names
    )
    available = [name for name in ordered if _module_access(user, MODULE_BY_NAME[name][1])]
    if not available:
        available = [
            name for name, _, permissions, _ in MODULES
            if permissions and name != "AI 助手" and _module_access(user, permissions)
        ][:3]
    if not available:
        return "从[工作台](/workbench)看待办，在[我的](/settings?tab=profile)核对当前账号权限。"
    return "\n\n".join(f"- {_module_guide(user, name)}" for name in available)


def _overview(user: CurrentUser) -> str:
    available = [
        f"[{name}]({path})"
        for name, path, permissions, _ in MODULES
        if _module_access(user, permissions)
    ]
    if not _can(user, "settings:manage"):
        available.append("[我的](/settings?tab=profile)")
    return (
        "按当前账号，可以先从这些页面入手：\n\n" + _starting_points(user) + "\n\n"
        "你可以直接问某一步，例如「怎么新建报价」「哪里登记回款」或「销售目标怎么用」。"
        "如果某笔单据办不了，可以给我完整单号，或在详情页打开助手。\n\n"
        "当前账号有权限进入的模块包括 " + "、".join(available) + "。"
    )


# Match the whole question so a question about a specific record, or a request
# that contains another action, does not get replaced by a module description.
_PURPOSE_QUESTION = re.compile(
    r"(?:请问)?(?P<module>.+?)(?:这(?:个|块)(?:模块|功能|页面)|模块|功能|页面)?"
    r"(?:(?:主要)?(?:是)?(?:用来)?(?:做什么|干什么|干嘛)(?:的)?"
    r"|(?:都)?(?:有|能做|可以做)(?:些什么|什么)(?:功能|作用|用处)?|有什么用|是干啥的|是什么)"
    r"(?:呢|呀|啊)?[?。!]?"
)


def _purpose_usage_reply(text: str, user: CurrentUser) -> str | None:
    matched = _PURPOSE_QUESTION.fullmatch(text)
    if not matched:
        return None
    name = matched["module"]
    if name in ("销售目标", "月度销售目标", "月度目标"):
        return _sales_target_purpose(user)
    module = next((label for label in MODULE_BY_NAME if _normalize_question(label).casefold() == name.casefold()), None)
    return _module_guide(user, module) if module else None


def usage_followup_kind(text: str) -> str | None:
    """Recognize short how-to follow-ups without capturing requests to perform work."""
    question = _normalize_question(text).strip("?。！!")
    if re.fullmatch(r"(?:那|然后|接下来|下一步)?(?:怎么|如何|咋)(?:新建|创建|建立|建|拆|分配)(?:销售)?(?:任务|待办)(?:呢|啊)?", question):
        return "tasks"
    if re.fullmatch(
        r"(?:那|然后|接下来)?(?:(?:我(?:这里|这边)?)(?:为什么|怎么|咋)?|(?:为什么|怎么|咋)(?:我(?:这里|这边)?)?)?"
        r"(?:看不到|找不到|没看到|没有|不显示|没)(?:这个|那个|该|设置月度目标|新建任务)?(?:按钮|入口)?(?:呢|啊)?",
        question,
    ) and re.search(r"按钮|入口|设置月度目标|新建任务", question):
        return "missing_entry"
    if re.fullmatch(r"(?:那|然后)?(?:到哪|在哪|在哪里|从哪)(?:儿)?(?:设置|改|点|填|打开)(?:呢|啊)?", question):
        return "where"
    return None


def followup_usage_reply(text: str, user: CurrentUser, previous_questions: list[str]) -> str | None:
    kind = usage_followup_kind(text)
    if not kind or not previous_questions:
        return None
    previous = previous_questions[0]
    last_kind = usage_followup_kind(previous)
    if last_kind and len(previous_questions) > 1:
        previous = previous_questions[1]
    previous_guide = quick_usage_reply(previous, user)
    if not previous_guide:
        return None
    previous = _normalize_question(previous)
    if not re.search(r"销售目标|月度目标", previous):
        if kind == "tasks" or last_kind == "tasks":
            return None
        if kind == "missing_entry":
            return f"{previous_guide}\n\n如果页面仍没有对应入口，请发当前页截图。涉及具体单据时，也可以给我单号。"
        return previous_guide

    question = _normalize_question(text)
    is_task = kind == "tasks" or last_kind == "tasks" or bool(re.search(r"任务|待办", previous))
    if "设置月度目标" in question:
        is_task = False
    elif "新建任务" in question:
        is_task = True
    if kind == "missing_entry" and not is_task and _can(user, "customer:view", "task:view") and _can_setup_targets(user):
        return (
            f"{_sales_targets(user, setup=True)}\n\n"
            "当前账号具备设置权限。如果打开这个页签后仍没有该按钮，请发页面截图，我再帮你核对。"
        )
    if is_task:
        return _sales_target_tasks(user)
    return _sales_targets(user, setup=True)


def quick_usage_reply(text: str, user: CurrentUser) -> str | None:
    """Answer verified single-intent how-to questions without a model or searches."""
    text = _normalize_question(text)
    if re.fullmatch(r"(?:请问)?(?:销售目标(?:和|跟|与|、)销售任务|销售任务(?:和|跟|与|、)销售目标)"
                    r"(?:有什么区别|的区别是什么|分别是做什么的)[?。!]?", text):
        return f"{_sales_target_purpose(user)}\n\n{_module_guide(user, '销售任务')}"
    if re.search(r"另外|顺便|同时|以及|分别|并(?:且|查|看|找|创建|记录)|帮我(?:查|找|搜|生成|提交|记录)|^(?:请)?(?:查|找|搜)", text.strip()):
        return None
    if re.fullmatch(
        r"(?:请问)?(?:(?:这个)?(?:CRM|系统|平台)(?:怎么用|怎么操作|如何使用|有什么功能|有哪些功能)"
        r"|(?:怎么用|怎么操作|如何使用)(?:这个)?(?:CRM|系统|平台))[？?。]?", text, re.I,
    ):
        return _overview(user)
    purpose = _purpose_usage_reply(text, user)
    if purpose is not None:
        return purpose
    if re.fullmatch(
        r"(?:请问)?(?:我是|我刚来|作为)?(?:新来的?|新手|新人|刚入职)?"
        r"(?:财务|销售主管|业务员|管理员|产品评审人?|产品开发|评审人|员工)?"
        r"(?:新人)?(?:要)?(?:怎么|如何|咋)(?:快速)?(?:上手|入门|使用|用|开始使用)(?:这个)?(?:CRM|系统|平台)?[?。!]?",
        text, re.I,
    ):
        return _overview(user)
    if usage_followup_kind(text) == "missing_entry":
        if "设置月度目标" in text:
            if not _can(user, "customer:view", "task:view") or not _can_setup_targets(user):
                return _sales_targets(user, setup=True)
            return (
                f"{_sales_targets(user, setup=True)}\n\n"
                "当前账号具备设置权限。如果进入该页签后仍看不到按钮，请发页面截图。"
            )
        if "新建任务" in text:
            return _module_guide(
                user, "销售任务", "「新建任务」在销售任务列表的操作区。如果仍找不到，请发页面截图。",
                ("task:manage",),
            )
    if re.search(r"周计划|周目标", text) and re.search(r"怎么|如何|在哪|需要|必须|一定|能不能|可以|先设", text):
        if not re.search(r"多少|完成了|有几|谁的|查一下|帮我", text):
            return _weekly_plan(user)
    if re.search(r"销售目标|月度目标", text):
        asks_for_steps = re.search(r"怎么|如何|咋|在哪|哪里|入口|从哪|哪个菜单", text)
        asks_for_value = re.search(r"多少|完成了|金额是|有几", text)
        if asks_for_steps and not asks_for_value:
            if re.search(r"任务|待办", text):
                return _sales_target_tasks(user)
            setup = bool(re.search(r"建|设|新增|配置|填写|修改|录入|保存", text))
            return _sales_targets(user, setup=setup)
    if re.search(r"培训|课件|操作手册", text) and re.search(r"怎么|如何|在哪|哪里|能否|能不能|是否支持", text):
        if re.search(r"放|上传|沉淀|存|整理|重复培训", text):
            return _training(user)
    if re.search(r"(?:学习|熟悉|了解).{0,6}产品|产品.{0,6}(?:怎么学|如何学|从哪学)", text):
        if re.search(r"怎么|如何|从哪|上手", text):
            return _product_learning(user)
    # Leave record-specific questions and multi-step requests to the normal tool flow.
    if re.search(r"这(?:张|笔|条|份|单|个|位)|那(?:张|笔|条|份|单|个|位)|为什么|不能|失败|报错|受阻|已有|历史版本|历史订单|已取消|已转订单|[A-Z]{1,4}\d{5,}|[；;]", text, re.I):
        return None
    if re.search(r"怎么|如何|咋|在哪|哪里|入口|从哪|在哪儿|哪个菜单|哪里点", text):
        if re.search(r"修改(?:登录名或)?密码|修改登录名|改密码", text):
            return "打开[我的](/settings?tab=profile) →「修改登录名或密码」，按弹窗填写并保存。"
        hits = [(term, name, required, action) for aliases, name, required, action in ACTIONS
                for term in aliases if term in text]
        if hits:
            longest = max(hits, key=lambda hit: len(hit[0]))
            term, name, required, action = longest
            if all(hits_action == action or (hits_name == name and alias in term)
                   for alias, hits_name, _, hits_action in hits):
                return _module_guide(user, name, action, required)
        else:
            names = [name for name, *_ in MODULES if name in text]
            if len(names) == 1 and re.fullmatch(
                r"(?:请问)?(?:怎么|如何)(?:用|使用|进入|打开).+|.+(?:怎么用|如何使用|入口在哪|在哪里|在哪|在哪打开)[？?]?",
                text.strip(),
            ):
                return _module_guide(user, names[0])
    return None
