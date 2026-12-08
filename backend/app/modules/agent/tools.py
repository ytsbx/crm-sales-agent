"""Agent 工具集。

规则（05-TECH §19、§20）：
- 工具不直接被大模型调用数据库；大模型只能"点菜"，由 Action Gateway 执行；
- 每个工具都标了风险等级：L1 自动执行、L2 用户确认后执行、L3 转审批；
- 写动作统一走 audit，保证"AI 建议了什么、谁确认、改了什么"可追溯。
"""

import math
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Awaitable, Callable

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import write_audit
from app.core.data_scope import ensure_in_scope, scoped_owner_ids
from app.core.deps import CurrentUser, ensure_permission
from app.core.draft_visibility import draft_reader, draft_scope, private_draft
from app.core.errors import AppError, ErrorCode
from app.core.timebase import to_business
from app.modules.customer.model import Contact, Customer
from app.modules.followup.model import FollowUp
from app.modules.opportunity.model import Opportunity, OpportunityItem, OpportunityStage
from app.modules.order.model import ORDER_STATUS_LABEL, SalesOrder, SalesOrderItem
from app.modules.payment.model import PaymentRecord, ReceivablePlan
from app.modules.pricing import service as pricing_service
from app.modules.product.model import Product, Sku
from app.modules.quote.model import QUOTE_STATUS_LABEL, Quote, QuoteVersion
from app.modules.task.model import Task


@dataclass
class ToolContext:
    session: AsyncSession
    user: CurrentUser
    agent_session_id: int
    action_id: int | None = None
    request_text: str = ""


@dataclass
class ToolSpec:
    name: str
    label: str
    description: str
    parameters: dict
    risk: str
    handler: Callable[..., Awaitable[dict[str, Any]]]
    business_type: str | None = None
    #: 执行该工具所需的**模块查看/管理权限码**（与各业务模块 `router.py` 上的
    #: 原字符串逐字一致）。空元组 = 只要求 `agent:use`。
    #:
    #: 为什么必须声明，而不是只靠数据范围：数据范围回答"能看谁的数据"，
    #: 权限回答"这个模块的入口能不能进"。只有 `agent:use` 的人此前能通过
    #: Agent 读到财务汇总与成本价——因为工具层此前只做了范围过滤（§8.3）。
    permissions: tuple[str, ...] = ()
    any_permissions: tuple[str, ...] = ()
    admin_only: bool = False


TOOLS: dict[str, ToolSpec] = {}

# 工具的中文名。
# 注意：函数名必须保持 ASCII —— OpenAI / DeepSeek 的函数调用规范要求名字匹配
# ^[a-zA-Z0-9_-]{1,64}$，中文名会被接口直接拒绝。所以英文名只做技术标识，
# 凡是给用户看的地方（界面、对话、动作卡片）一律走这张对照表。
TOOL_LABELS: dict[str, str] = {
    "search_customers": "查客户",
    "list_my_followup_customers": "查我的待跟进客户",
    "get_customer_overview": "看客户全貌",
    "list_opportunities": "列商机",
    "get_opportunity_detail": "看商机详情",
    "list_my_tasks": "查我的待办",
    "list_sku_options": "查产品 SKU",
    "calculate_price": "核价",
    "get_receivables_summary": "查应收与回款",
    "create_followup": "记录跟进",
    "create_task": "创建任务",
    "update_opportunity_next_action": "更新商机下一步动作",
    "request_quote_approval": "提交报价审批",
    # 03-API §38 补齐的 8 个
    "search_leads": "查线索",
    "get_contact": "看联系人",
    "get_product": "看产品",
    "search_skus": "搜 SKU",
    "calculate_logistics": "物流试算",
    "create_quote_draft": "生成报价草稿",
    "create_quote_version": "新建报价版本",
    "get_order": "看订单",
    "explain_shipment_blocker": "查登记发货受阻原因",
    "get_approval_progress": "查审批进度",
    "compare_quote_versions": "比较报价版本",
    "explain_quote_blocker": "查报价操作受阻原因",
    "list_order_progress": "查订单进度",
    "get_sample_progress": "查打样进度",
    "find_library_materials": "找资料",
    "find_sales_cases": "找销售案例",
    "get_satisfaction_summary": "查客户评价",
}


def tool_label(name: str) -> str:
    """给用户看的工具名一律用中文；函数名只在协议层使用。"""
    return TOOL_LABELS.get(name, name)


def tool(
    name: str,
    description: str,
    parameters: dict,
    risk: str,
    business_type: str | None = None,
    permissions: tuple[str, ...] = (),
    any_permissions: tuple[str, ...] = (),
    admin_only: bool = False,
):
    def decorator(handler):
        TOOLS[name] = ToolSpec(
            name=name,
            label=tool_label(name),
            description=description,
            parameters=parameters,
            risk=risk,
            handler=handler,
            business_type=business_type,
            permissions=permissions,
            any_permissions=any_permissions,
            admin_only=admin_only,
        )
        return handler

    return decorator


def missing_permissions(spec: ToolSpec, user: CurrentUser) -> list[str]:
    """当前用户缺哪些权限码（管理员与 `require_permission` 同一口径：默认放行）。"""
    if "admin" in user.roles:
        return []
    if spec.admin_only:
        return ["管理员角色"]
    if spec.any_permissions and not any(user.has(code) for code in spec.any_permissions):
        return [" 或 ".join(spec.any_permissions)]
    return [code for code in spec.permissions if not user.has(code)]


def ensure_tool_permission(spec: ToolSpec, user: CurrentUser) -> None:
    """执行网关的权限闸门：无权就抛 403，文案带上缺的权限码。

    文案与 `core/deps.require_permission` 同风格——"无操作权限：需要
    payment:view"远比"没有权限"能定位问题：看到的人知道该给谁配哪个权限。

    **三处入口都要调它**（`runtime.run_turn_events` / `execute_action` /
    `retry_tool_call`）：只把住流式那一处，等于用"重试"或"确认卡"绕过去。
    """
    missing = missing_permissions(spec, user)
    if missing:
        raise AppError(
            ErrorCode.FORBIDDEN,
            f"无操作权限：需要 {' / '.join(missing)}（工具「{spec.label}」）",
            403,
        )


BUSINESS_QUERY_TOOLS = {"get_approval_progress", "compare_quote_versions", "explain_quote_blocker",
                       "list_order_progress", "get_sample_progress", "find_library_materials", "explain_shipment_blocker",
                       "find_sales_cases", "get_satisfaction_summary"}


def is_shipment_diagnostic(text: str) -> bool:
    return bool(
        re.search(r"登记(?:实际)?发货|录入(?:实际)?发货|发货按钮|不能发货|无法发货|发不了货|发货失败", text)
        and re.search(r"为什么|为何|怎么|咋|无法|不能|发不了|失败|受阻|报错|不让|看不到|找不到|提示", text)
        and not re.search(r"另外|顺便|同时|以及|分别|并且|然后|规则|文案|提示语|措辞|寄样|样品|排发货批次", text)
    )


def quote_diagnostic_operation(text: str) -> str | None:
    """Find a single explicit problem, leaving compound requests to the model."""
    if not re.search(r"为什么|为何|怎么(?:还|都)?(?:不|没)|无法|不能|失败|受阻|报错|不让|提示", text):
        return None
    if re.search(r"另外|顺便|同时|以及|分别|并且|然后|规则|文案|提示语|措辞", text):
        return None
    if re.search(r"提交审批|发邮件|发送邮件|邮件发送|作废(?:订单|回款|合同|退货)|(?:订单|回款|合同|退货).{0,4}作废", text):
        return None
    actions = (
        ("mark_sent", r"标记已发送|登记(?:首次|再次)?发送"),
        ("pdf", r"下载(?:正式)?(?:报价)?\s*PDF|导出(?:正式)?(?:报价)?\s*PDF"),
        ("void", r"作废"),
        ("convert", r"转(?:为|成)?(?:销售)?订单|生成(?:正式|销售)订单"),
    )
    matches = [action for action, pattern in actions if re.search(pattern, text, re.I)]
    return matches[0] if len(matches) == 1 else None


def unsupported_quote_diagnostic_reply(text: str) -> str | None:
    """能力边界在程序中执行，不能用其他动作的检查结果替代。"""
    copy_subject = r"(?:提示文案|提示文字|提示语|报错文案|失败文案|措辞)"
    if (re.search(copy_subject + r".{0,8}(?:改|调整|优化|润色|定制|写)", text)
            or re.search(r"(?:修改|调整|优化|润色|定制|编写).{0,8}" + copy_subject, text)):
        return None
    # 仅识别明确报错或“不能执行该操作”，不把“哪些条件不能漏”等规则咨询截断。
    reported_error = any(word in text for word in ("失败", "报错", "受阻")) or bool(re.search(
        r"提示.{0,12}(?:未确认|未通过|未填写|不完整|不允许|无权限|没有权限|缺少|失败|错误|异常|过期|锁定)", text))
    for words, label in ((("提交审批", "提交报价", "报批失败"), "提交审批"),
                         (("发邮件", "发送邮件", "邮件发送"), "邮件投递")):
        blocked_action = any(re.search(r"(?:不能|无法)\s*(?:再|正常|继续)?\s*" + re.escape(word), text) for word in words)
        if any(word in text for word in words) and (reported_error or blocked_action):
            return f"目前还不能只读检查「{label}」受阻的原因。已有操作的检查结果不能代替「{label}」的诊断。请提供实际报错提示，或打开对应单据查看。"
    return None

# 按业务域缩小工具集；无法识别时保留原有能力，避免因关键词未覆盖而漏答。
TOOL_GROUPS = (
    (("客户", "联系人"), {"search_customers", "get_customer_overview", "get_contact", "list_my_followup_customers", "create_followup"}),
    (("商机",), {"list_opportunities", "get_opportunity_detail", "update_opportunity_next_action"}),
    (("任务", "待办", "提醒"), {"list_my_tasks", "create_task"}),
    (("跟进",), {"list_my_followup_customers", "get_customer_overview", "create_followup", "create_task"}),
    (("线索",), {"search_leads", "create_followup"}),
    (("产品", "商品", "sku", "核价", "价格", "成本"), {"list_sku_options", "get_product", "search_skus", "calculate_price"}),
    (("物流", "运费"), {"calculate_logistics", "list_sku_options", "search_skus"}),
    (("订单", "发货", "交期"), {"get_order"}),
    (("发货",), {"explain_shipment_blocker"}),
    (("转订单", "转为订单", "转销售订单", "转成订单"), {"explain_quote_blocker"}),
    (("订单", "发货", "交期"), {"list_order_progress"}),
    (("打样", "样品", "寄样"), {"get_sample_progress"}),
    (("资料", "文档", "培训", "文件"), {"find_library_materials"}),
    (("案例", "经验"), {"find_sales_cases"}),
    (("满意度", "评价", "低分", "评分"), {"get_satisfaction_summary"}),
    (("回款", "应收", "欠款", "尾款", "逾期", "付款"), {"get_receivables_summary", "get_order"}),
    (("报价", "审批", "报批", "版本", "导出", "pdf", "作废"), {
        "get_approval_progress", "compare_quote_versions", "explain_quote_blocker",
        "create_quote_draft", "create_quote_version", "request_quote_approval",
        "list_sku_options", "calculate_price", "calculate_logistics",
    }),
)


def openai_tools(user: CurrentUser | None = None, *, query: str | None = None,
                 previous_queries: tuple[str, ...] = ()) -> list[dict]:
    selected: set[str] = set()
    if query is not None:
        # 明确的新话题只用本轮；省略对象的追问只继承最近一个可识别话题。
        for candidate in (query, *previous_queries):
            normalized = candidate.lower()
            for hints, names in TOOL_GROUPS:
                if any(hint in normalized for hint in hints):
                    selected.update(names)
            if selected:
                break
        if selected:
            # 查找业务对象是后续工具的前置步骤；不让模型猜客户、商机或线索编号。
            selected.update({"search_customers", "get_customer_overview", "list_opportunities", "get_opportunity_detail", "search_leads"})
    return [
        {
            "type": "function",
            "function": {
                "name": spec.name,
                "description": spec.description,
                "parameters": spec.parameters,
            },
        }
        for spec in TOOLS.values()
        if user is None or not missing_permissions(spec, user)
        if not selected or spec.name in selected
    ]


def validate_tool_arguments(spec: ToolSpec, raw: object) -> dict:
    """校验当前工具声明的扁平参数；模型输出不能直接作为 Python kwargs 执行。"""
    if not isinstance(raw, dict):
        raise AppError(ErrorCode.PARAM_ERROR, '工具参数必须是对象', 422)
    properties = spec.parameters.get('properties', {})
    required = set(spec.parameters.get('required', []))
    if required - raw.keys() or raw.keys() - properties.keys():
        raise AppError(ErrorCode.PARAM_ERROR, '工具参数缺少必填字段或包含未知字段，请按工具定义重新调用', 422)
    for key, value in raw.items():
        rule = properties[key]
        kind = rule.get('type')
        valid = (
            (kind == 'string' and isinstance(value, str))
            or (kind == 'integer' and type(value) is int)
            or (kind == 'number' and (type(value) is int or (type(value) is float and math.isfinite(value))))
            or (kind == 'boolean' and type(value) is bool)
        )
        if not valid or ('enum' in rule and value not in rule['enum']):
            raise AppError(ErrorCode.PARAM_ERROR, '工具参数类型或选项不正确，请按工具定义重新调用', 422)
    return raw


def _money(value) -> Decimal | None:
    if value is None:
        return None
    # 批8：quantize 口径（HALF_UP 两位）不变，出口保留 Decimal，不再经 float。
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _measure(value) -> Decimal | None:
    """重量/体积等非金额度量：保留 4 位小数，不用金额的 2 位。"""
    if value is None:
        return None
    return Decimal(str(value)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


async def _may_see_full_contact(ctx: ToolContext, customer: Customer) -> bool:
    """能否看到该客户联系人的**完整**联系方式。

    转调 `contact_util.can_view_full_contact`（用户 2026-10-06 确认的统一口径）：
    负责人本客户 / 主管本团队 / 管理员或全量范围 / 显式授权 `customer:contact_full`；
    其余（含公海客户的所有可见者）脱敏。

    为什么不再在这里自己判：客户详情、联系人列表、搜索、AI、导出是**五个**入口，
    各写一份"谁算自己人"的规则，迟早有一份漏掉 —— 而漏掉的那份就是泄漏面。
    """
    from app.modules.contact_util import can_view_full_contact

    return await can_view_full_contact(
        ctx.session, ctx.user, customer_id=customer.id, owner_id=None
    )


def _mask_mobile(mobile: str | None) -> str | None:
    """手机号脱敏。格式统一交给 `contact_util.mask_contact_value`，
    避免 AI 回答与页面上显示成两种样子。"""
    from app.modules.contact_util import mask_contact_value

    return mask_contact_value(mobile, "phone")


def _mask_email(email: str | None) -> str | None:
    from app.modules.contact_util import mask_contact_value

    return mask_contact_value(email, "email")


async def _scope(stmt, ctx: ToolContext, column, *, allow_unowned: bool = False):
    """与业务模块一致的数据范围过滤：Agent 不能绕过权限看数据。

    `department_and_sub` 会递归到下级部门，见 app/core/data_scope.py。

    `allow_unowned`：客户/线索的公海（无负责人）要显式放行——否则"问 Agent 找
    这个公海客户"搜不到，而业务接口按 id 又能看，用户会以为系统丢了数据。
    """
    owner_ids = await scoped_owner_ids(ctx.session, ctx.user)
    if owner_ids is None:
        return stmt
    cond = column.in_(owner_ids)
    if allow_unowned:
        cond = or_(cond, column.is_(None))
    return stmt.where(cond)


async def _ensure_in_scope(
    ctx: ToolContext,
    owner_column,
    pk_column,
    entity_id: int,
    label: str,
    *,
    allow_unowned: bool = False,
) -> None:
    """按 id 取详情的工具同样要过数据范围（与业务接口同一套纪律）。

    只给列表工具加过滤是不够的：改个 id 就能看别人的客户/订单/财务，
    等于数据范围形同虚设。越权与不存在返回同一种口径的错误，
    避免"探测 id"侧信道——不存在已在调用点先按 404 处理，走到这里
    还查不到就只剩越权一种可能。

    `allow_unowned`：客户/线索允许无负责人（公海 / 线索池），
    与业务接口同一口径——否则"问 Agent 查这个公海客户"和"自己在列表里翻"
    会得出两个答案，用户会以为系统丢了数据。**其余模块保持 False**：
    无归属的商机/订单/单据属于脏数据，不该因为"查不到负责人"就放行。
    """
    owner_ids = await scoped_owner_ids(ctx.session, ctx.user)
    if owner_ids is None:
        return
    cond = owner_column.in_(owner_ids)
    if allow_unowned:
        cond = or_(cond, owner_column.is_(None))
    stmt = select(pk_column).where(pk_column == entity_id, cond)
    hit = (await ctx.session.execute(stmt)).scalar_one_or_none()
    if hit is None:
        raise AppError(ErrorCode.DATA_SCOPE_DENIED, f"没有权限查看该{label}", 403)


# ------------------------------------------------------------------ L1 只读

@tool(
    "search_customers",
    "查客户名单、姓名或客户总数。问我负责、我名下或我跟进的所有客户时，必须用本工具并传mine=true。"
    "不按冷落或待跟进规则筛选；不要用待跟进短名单代替完整客户名单。"
    "total是当前权限和名称条件下的匹配总数，count只是本次返回条数，最多10条。",
    {
        "type": "object",
        "properties": {
            "keyword": {"type": "string", "description": "客户名称关键词，可留空"},
            "mine": {"type": "boolean", "description": "只查当前用户是有效跟进人的客户，默认 false"},
        },
    },
    "L1",
    permissions=('customer:view',),
)
async def search_customers(ctx: ToolContext, keyword: str = "", mine: bool = False) -> dict:
    from app.modules.customer.service import build_list_stmt
    from app.modules.customer.visibility import customer_scope_clause_from

    stmt = build_list_stmt(follower_id=ctx.user.id if mine else None).where(Customer.deleted_at.is_(None))
    if keyword:
        stmt = stmt.where(Customer.name.ilike(f"%{keyword}%"))

    owner_ids = await scoped_owner_ids(ctx.session, ctx.user)
    clause = customer_scope_clause_from(owner_ids)
    if clause is not None:
        stmt = stmt.where(clause)
    result = (await ctx.session.execute(
        stmt.add_columns(func.count().over()).limit(10)
    )).all()
    total = result[0][1] if result else 0
    scope = "我跟进的客户" if mine else "当前可见的客户"
    scope_note = f"{scope}{'中符合名称条件的' if keyword else '名单'}共 {total} 家，本次展示 {len(result)} 家；未按待跟进规则筛选。"
    return {
        "scope": scope,
        "query_kind": "customer_directory",
        "scope_notes": [scope_note],
        "count": len(result),
        "total": total,
        "has_more": total > len(result),
        "customers": [
            {
                "id": c.id,
                "name": c.name,
                "level": c.level,
                "region": c.region,
                "pool_status": c.pool_status,
                "last_followup_at": c.last_followup_at.isoformat() if c.last_followup_at else None,
            }
            for c, _ in result
        ],
    }


@tool(
    "list_my_followup_customers",
    "仅查按工作台冷落规则筛出的本人待跟进客户，不是本人全部客户名单。"
    "只用于哪些客户需要尽快跟进、太久没跟进或冷落名单；问我名下都有谁或总共有多少客户必须用search_customers(mine=true)。"
    "total只指符合工作台规则的待跟进数量，不是本人客户总数。",
    {"type": "object", "properties": {}},
    "L1",
    permissions=("customer:view",),
)
async def list_my_followup_customers(ctx: ToolContext) -> dict:
    from app.modules.analytics.service import stale_customers

    data = await stale_customers(ctx.session, ctx.user, page_size=10, mine=True)
    scope_note = f"按工作台的 {data['days']} 天冷落规则，本人待跟进客户共 {data['total']} 家，本次展示 {len(data['items'])} 家；这不是本人全部客户名单。"
    return {
        "query_kind": "stale_customers",
        "scope": "按工作台冷落规则筛选的本人待跟进客户",
        "scope_notes": [scope_note],
        "criteria": "仅本人有效跟进的私海客户，且仍有在途业务；同时检查最近手工跟进与业务进展，无活动记录时参考建档时间。沿用工作台规则。",
        "days": data["days"],
        "total": data["total"],
        "count": len(data["items"]),
        "has_more": data["total"] > len(data["items"]),
        "customers": [
            {"name": item["name"], "days_since": item["days_since"]}
            for item in data["items"]
        ],
    }


@tool(
    "get_customer_overview",
    "获取一个客户的完整画像：基本信息、联系人、商机、报价、订单与待回款。",
    {"type": "object", "properties": {"customer_id": {"type": "integer"}}, "required": ["customer_id"]},
    "L1",
    permissions=('customer:view',),
)
async def get_customer_overview(ctx: ToolContext, customer_id: int) -> dict:
    """客户全貌：**逐模块**授权 + 逐块取数。

    修前的三处问题（§8.3）：
    1. 只验了"客户在不在我的数据范围"，随后按 customer_id 把联系人/商机/报价/
       订单**全取**——只有 `agent:use` 的人也能从 Agent 读到财务口径；
    2. 完整手机号直接进返回值，模型和确认卡都拿得到；
    3. 待回款用 `整单金额 − 已确认回款` 的 float 累加，还包含已取消订单。

    修法：
    - **只要求 `customer:view` 作为工具门槛**（网关那一层按 `ToolSpec.permissions`
      已经把住），块级权限在函数内部再各自判定——因为一个工具对应多个模块，
      网关只能回答"能不能用这个工具"，回答不了"块能不能给"；
    - **无权块一次查询都不发**，键根本不出现，只在 `unavailable_blocks` 里留说明，
      避免"空数组"被误读成"这个客户没有商机"；
    - 联系方式按可见性脱敏（见 `_may_see_full_contact`）。

    范围口径（2026-10-07 业务拍板后**已与页面完全对齐**）：逐块判对应模块的
    查看权限，再按**每个对象自己的负责人**收数据范围（下文的 `_scope`）——
    与 `/customers/{id}/orders` 等子资源接口、以及客户全貌页
    （`customer/router.py::customer_overview`）用的是同一套判据。

    为什么此前这里**刻意**不同（记下来，免得以后又改回去）：当时的顾虑是
    "客户交接之后，单据的负责人可能还是原来那个人，机械按 owner 过滤会把接手人的
    合法历史全挡掉"。这个顾虑**是真的**，但正确的修法不是"Agent 放宽可见性"，
    而是**交接时把单据搬干净** —— 2026-10-07 已实现（`customer/documents.py`）：
    日常转移、主管分配、批量转移、撞单裁定、公海领取都会把原负责人名下的
    商机／打样／报价／订单草稿／订单以及生成的文件一并改到新负责人名下。
    搬干净之后，"按单据负责人过滤"就不再挡历史了，两条路自然同口径，
    也不需要 Agent 开特例。

    （这也回答了审查 §8.3 那句"不能机械要求全部对象旧 owner 等于接手人而把合法
    历史资料全挡住"：现在不再挡，是因为**交接把 owner 改对了**，
    而不是读侧不看 owner。）
    """
    customer = await ctx.session.get(Customer, customer_id)
    if customer is None or customer.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "客户不存在", 404)
    from app.modules.customer.visibility import assert_customer_in_scope

    await assert_customer_in_scope(ctx.session, ctx.user, customer)

    unavailable: list[str] = []

    # ---- 联系人（customer:view；工具门槛已含，这里再做字段级判断）----
    # 联系人手机号此前无条件返回。规则尚未最终拍板（24-号文档 §0.3 第 3 条），
    # 这里先落**保守侧**：只有管理员/本客户负责人/该负责人的主管看得到完整值，
    # 其余可见人员只看脱敏值。
    contacts = (
        await ctx.session.execute(
            select(Contact).where(Contact.customer_id == customer_id, Contact.deleted_at.is_(None))
        )
    ).scalars().all()
    full_contact = await _may_see_full_contact(ctx, customer)

    result: dict = {
        "customer": {
            "id": customer.id,
            "name": customer.name,
            "level": customer.level,
            "source": customer.source,
            "region": customer.region,
            "address": customer.address,
            "pool_status": customer.pool_status,
            "last_followup_at": customer.last_followup_at.isoformat()
            if customer.last_followup_at
            else None,
        },
        "contacts": [
            {
                "id": c.id,
                "name": c.name,
                "title": c.title,
                "mobile": c.mobile if full_contact else _mask_mobile(c.mobile),
                "email": c.email if full_contact else _mask_email(c.email),
                "is_primary": c.is_primary,
            }
            for c in contacts
        ],
        "contact_masked": not full_contact,
    }

    # ---- 商机（opportunity:view）----
    if ctx.user.has("opportunity:view"):
        # 与客户页的"商机"标签同一口径：先判模块权限，再按**商机自己的负责人**
        # 收数据范围（见本函数开头关于"两条路口径"的说明）。
        opp_stmt = await _scope(
            select(Opportunity, OpportunityStage.name)
            .join(OpportunityStage, OpportunityStage.id == Opportunity.stage_id)
            .where(Opportunity.customer_id == customer_id, Opportunity.deleted_at.is_(None)),
            ctx,
            Opportunity.owner_id,
        )
        opportunities = (await ctx.session.execute(opp_stmt)).all()
        result["opportunities"] = [
            {
                "id": opp.id,
                "title": opp.title,
                "stage": stage_name,
                "status": opp.status,
                "expected_amount": _money(opp.expected_amount),
                "expected_close_date": opp.expected_close_date.isoformat()
                if opp.expected_close_date
                else None,
            }
            for opp, stage_name in opportunities
        ]
    else:
        unavailable.append("商机（需要 opportunity:view）")

    # ---- 报价（quote:view）----
    if ctx.user.has("quote:view"):
        # 同商机：按报价自己的负责人收范围（与客户页的"报价"标签一致）
        quote_stmt = await _scope(
            select(Quote).where(Quote.customer_id == customer_id, Quote.deleted_at.is_(None), draft_scope(Quote, ctx.user.id)),
            ctx,
            Quote.owner_id,
        )
        quotes = (await ctx.session.execute(quote_stmt)).scalars().all()
        result["quotes"] = [
            {
                "id": q.id,
                "quote_no": q.quote_no,
                "status": QUOTE_STATUS_LABEL.get(q.status, q.status),
                "valid_until": q.valid_until.isoformat() if q.valid_until else None,
            }
            for q in quotes
        ]
    else:
        unavailable.append("报价（需要 quote:view）")

    # ---- 订单（order:view）----
    orders = []
    if ctx.user.has("order:view"):
        # 同商机/报价：按订单自己的负责人收范围（与客户页的"订单"标签一致）
        order_stmt = await _scope(
            select(SalesOrder).where(SalesOrder.customer_id == customer_id),
            ctx,
            SalesOrder.owner_id,
        )
        orders = (await ctx.session.execute(order_stmt)).scalars().all()
        result["orders"] = [
            {
                "id": o.id,
                "order_no": o.order_no,
                "status": ORDER_STATUS_LABEL.get(o.status, o.status),
                "total_amount": _money(o.total_amount),
                "delivery_date": o.delivery_date.isoformat() if o.delivery_date else None,
            }
            for o in orders
        ]
    else:
        unavailable.append("订单（需要 order:view）")

    # ---- 待回款（payment:view）----
    # 原实现无条件算，且用 float 逐单累加、把已取消订单也算进去。
    # 这里①没有 payment:view 就不算（连数字都不出现）；②**复用
    # `_receivables_by_currency`**（与应收汇总同一套 Decimal + 币种分组口径）；
    # ③订单集合走 `_active_order_ids`（排除取消单、按订单当前负责人过滤）。
    #
    # ⚠️ 这个字段仍然是**参考口径**（未取消订单的整单金额 − 已确认回款），
    # 不等于正式应收：正式应收以应收计划为准。口径混用正是 §8.4 点名的风险，
    # 所以把差别写进 `receivable_note` 一起交给模型。
    if ctx.user.has("payment:view") and ctx.user.has("order:view"):
        # 按币种分别累加"未取消订单的整单金额"与"已确认回款"，**不跨币种相加**
        order_total: dict[str, Decimal] = {}
        for order in orders:
            if order.status == "cancelled":
                continue
            code = _currency_of(order.currency)
            order_total[code] = order_total.get(code, Decimal(0)) + Decimal(
                order.total_amount or 0
            )
        by_currency, _plans = await _receivables_by_currency(
            ctx, await _active_order_ids(ctx, customer_id=customer_id)
        )
        pending = {
            code: order_total.get(code, Decimal(0))
            - Decimal(str(by_currency.get(code, {}).get("received_amount", 0)))
            for code in sorted(set(order_total) | set(by_currency))
        }
        # 单币种给标量（既有调用方读的就是这个键）；多币种只给分组列表——
        # 合计数在多币种下必然错，宁可不给。
        if len(pending) <= 1:
            only_code = next(iter(pending), "CNY")
            result["pending_receivable_amount"] = round(pending.get(only_code, Decimal(0)), 2)
            result["pending_receivable_currency"] = only_code
        else:
            result["pending_receivable_by_currency"] = [
                {
                    "currency": code,
                    "order_total_amount": round(order_total.get(code, Decimal(0)), 2),
                    "received_amount": round(
                        Decimal(str(by_currency.get(code, {}).get("received_amount", 0))), 2
                    ),
                    "pending_amount": round(pending[code], 2),
                }
                for code in sorted(pending)
            ]
        result["receivable_note"] = (
            "待回款为「未取消订单的整单金额 − 已确认回款」的参考值，不等于正式应收；"
            "正式应收以应收计划为准（可让「查应收与回款」按计划口径再看一次）"
        )
    elif ctx.user.has("payment:view"):
        unavailable.append("待回款参考金额（需要 order:view，可以使用「查应收与回款」查看正式应收）")
    else:
        unavailable.append("应收与回款（需要 payment:view）")

    if unavailable:
        result["unavailable_blocks"] = unavailable
    return result


@tool(
    "list_opportunities",
    "分页查询商机，可按状态和名称关键词筛选。total是当前权限和筛选条件下的准确总数，count仅本页条数；默认第1页，每页5条，继续查询须递增page，不能将本页当全部。",
    {
        "type": "object",
        "properties": {
            "status": {"type": "string", "enum": ["open", "win", "loss"]},
            "keyword": {"type": "string"},
            "page": {"type": "integer", "minimum": 1, "description": "页码，从1开始；翻页时保留原状态与关键词"},
        },
    },
    "L1",
    permissions=('opportunity:view',),
)
async def list_opportunities(ctx: ToolContext, status: str = "open", keyword: str = "", page: int = 1) -> dict:
    _query_page(page)
    if status not in ("open", "win", "loss"):
        raise AppError(ErrorCode.PARAM_ERROR, "商机状态不正确", 422)
    page_size = 5
    stmt = (
        select(Opportunity, OpportunityStage.name, Customer.name)
        .join(OpportunityStage, OpportunityStage.id == Opportunity.stage_id)
        .join(Customer, Customer.id == Opportunity.customer_id)
        .where(Opportunity.deleted_at.is_(None), Opportunity.status == status)
    )
    if keyword:
        stmt = stmt.where(Opportunity.title.ilike(f"%{keyword}%"))
    stmt = await _scope(stmt, ctx, Opportunity.owner_id)
    total = int(await ctx.session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
    rows = (await ctx.session.execute(stmt.order_by(Opportunity.id.desc()).offset((page - 1) * page_size).limit(page_size))).all()
    has_more = page * page_size < total
    status_label = {"open": "进行中", "win": "已成交", "loss": "已失单"}[status]
    scope_notes = [f"当前权限和筛选条件下，{status_label}商机共 {total} 个，第{page}页展示 {len(rows)} 个；本页条数不是总数。"]
    if has_more:
        scope_notes.append(f"还有后续商机，可继续查第{page + 1}页。")
    return {
        "total": total,
        "count": len(rows),
        "page": page,
        "page_size": page_size,
        "has_more": has_more,
        "scope_notes": scope_notes,
        "opportunities": [
            {
                "id": opp.id,
                "title": opp.title,
                "customer": customer_name,
                "stage": stage_name,
                "expected_amount": _money(opp.expected_amount),
                "expected_close_date": opp.expected_close_date.isoformat()
                if opp.expected_close_date
                else None,
                "next_action": opp.next_action,
            }
            for opp, stage_name, customer_name in rows
        ],
    }


@tool(
    "get_opportunity_detail",
    "获取商机详情：客户需求明细、最近报价版本、阶段流转与最近跟进。",
    {"type": "object", "properties": {"opportunity_id": {"type": "integer"}}, "required": ["opportunity_id"]},
    "L1",
    permissions=('opportunity:view',),
)
async def get_opportunity_detail(ctx: ToolContext, opportunity_id: int) -> dict:
    opportunity = await ctx.session.get(Opportunity, opportunity_id)
    if opportunity is None or opportunity.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "商机不存在", 404)
    await _ensure_in_scope(ctx, Opportunity.owner_id, Opportunity.id, opportunity_id, "商机")
    items = (
        await ctx.session.execute(
            select(OpportunityItem, Sku.sku_code, Sku.specification)
            .join(Sku, Sku.id == OpportunityItem.sku_id)
            .where(OpportunityItem.opportunity_id == opportunity_id, OpportunityItem.archived_at.is_(None))
        )
    ).all()
    can_quote = 'admin' in ctx.user.roles or ctx.user.has('quote:view')
    can_followup = 'admin' in ctx.user.roles or ctx.user.has('followup:view')
    quotes = []
    if can_quote:
        quote_stmt = await _scope(
            select(Quote).where(Quote.opportunity_id == opportunity_id, Quote.deleted_at.is_(None), draft_scope(Quote, ctx.user.id)),
            ctx, Quote.owner_id,
        )
        quotes = (await ctx.session.execute(quote_stmt)).scalars().all()
    version_info = []
    for quote in quotes:
        versions = (
            await ctx.session.execute(
                select(QuoteVersion)
                .where(QuoteVersion.quote_id == quote.id, or_(
                    ~private_draft(QuoteVersion), draft_reader(QuoteVersion, ctx.user.id),
                ))
                .order_by(QuoteVersion.version_no.desc())
            )
        ).scalars().all()
        version_info.append(
            {
                "quote_id": quote.id,
                "quote_no": quote.quote_no,
                "status": QUOTE_STATUS_LABEL.get(quote.status, quote.status),
                "versions": [
                    {
                        "version_id": v.id,
                        "version_no": v.version_no,
                        "total_amount": _money(v.total_amount),
                        "approval_status": v.approval_status,
                    }
                    for v in versions
                ],
            }
        )
    followups = []
    if can_followup:
        # 跟进记录的负责人不是来源单据的权限边界。系统过程记录可能带报价金额，
        # 必须按统一规则检查报价/订单等来源权限；人工跟进仍按商机范围协作可见。
        from app.modules.followup.visibility import followup_visibility_filter

        followup_stmt = (
            select(FollowUp)
            .where(
                FollowUp.opportunity_id == opportunity_id,
                await followup_visibility_filter(ctx.session, ctx.user),
            )
            .order_by(FollowUp.id.desc())
            .limit(5)
        )
        followups = (await ctx.session.execute(followup_stmt)).scalars().all()
    return {
        "opportunity": {
            "id": opportunity.id,
            "title": opportunity.title,
            "status": opportunity.status,
            "expected_amount": _money(opportunity.expected_amount),
            "expected_close_date": opportunity.expected_close_date.isoformat()
            if opportunity.expected_close_date
            else None,
            "competitor": opportunity.competitor,
            "next_action": opportunity.next_action,
            "risk_level": opportunity.risk_level,
        },
        "items": [
            {
                "id": item.id,
                "sku_code": code,
                "specification": item.specification or spec,
                "quantity": item.quantity,
                "target_price": _money(item.target_price),
                "destination": item.destination,
            }
            for item, code, spec in items
        ],
        "unavailable_blocks": [label for allowed, label in ((can_quote, '报价（需要 quote:view）'), (can_followup, '跟进记录（需要 followup:view）')) if not allowed],
        "quotes": version_info,
        "recent_followups": [
            {
                "content": f.content,
                "feedback": f.customer_feedback,
                "next_action": f.next_action,
                "at": f.created_at.isoformat(),
            }
            for f in followups
        ],
    }


@tool(
    "list_my_tasks",
    "列出当前用户的待办任务。",
    {"type": "object", "properties": {}},
    "L1",
    permissions=('followup:view',),
)
async def list_my_tasks(ctx: ToolContext) -> dict:
    rows = (
        await ctx.session.execute(
            select(Task)
            .where(Task.owner_id == ctx.user.id, Task.status.in_(["pending", "doing"]))
            # 可移植的 NULLS LAST 写法（.nullslast() 是 PG 专有）
            .order_by(Task.due_at.is_(None).asc(), Task.due_at.asc())
            .limit(15)
        )
    ).scalars().all()
    now = datetime.now(UTC)
    return {
        "count": len(rows),
        "tasks": [
            {
                "id": t.id,
                "title": t.title,
                "due_at": t.due_at.isoformat() if t.due_at else None,
                "overdue": bool(
                    t.due_at and (t.due_at if t.due_at.tzinfo else t.due_at.replace(tzinfo=UTC)) < now
                ),
                "opportunity_id": t.opportunity_id,
                "customer_id": t.customer_id,
            }
            for t in rows
        ],
    }


@tool(
    "list_sku_options",
    "列出可报价的 SKU（含 id、编码、规格、起订量）。核价前先用它拿到 sku_id。",
    {"type": "object", "properties": {"keyword": {"type": "string"}}},
    "L1",
    permissions=('product:view',),
)
async def list_sku_options(ctx: ToolContext, keyword: str = "") -> dict:
    stmt = (
        select(Sku, Product.name)
        .join(Product, Product.id == Sku.product_id)
        .where(Sku.deleted_at.is_(None), Sku.status == "active")
    )
    if keyword:
        # 2026-12-08：过去只匹配 sku_code / 规格，业务问"纸箱有哪些规格"时按产品名搜会 0 条。
        # 与 search_skus 对齐，产品名也算命中。
        like = f"%{keyword.strip()}%"
        stmt = stmt.where(or_(
            Sku.sku_code.ilike(like),
            Sku.specification.ilike(like),
            Product.name.ilike(like),
        ))
    rows = (await ctx.session.execute(stmt.limit(30))).all()
    return {
        "count": len(rows),
        "skus": [
            {
                "id": sku.id,
                "product": product_name,
                "sku_code": sku.sku_code,
                "specification": sku.specification,
                "moq": sku.moq,
                "unit": sku.unit,
            }
            for sku, product_name in rows
        ],
    }


@tool(
    "calculate_price",
    "调用核价引擎：给客户与数量算成本、建议价、最低允许价、利润率，并判断是否需要审批。",
    {
        "type": "object",
        "properties": {
            "sku_id": {"type": "integer"},
            "quantity": {"type": "number"},
            "customer_id": {"type": "integer"},
            "quoted_price": {"type": "number", "description": "想报的价格，填了就判断是否需要审批"},
        },
        "required": ["sku_id", "quantity"],
    },
    "L1",
    permissions=('product:view',),
)
async def calculate_price(
    ctx: ToolContext,
    sku_id: int,
    # 入参注解保持 float：模型 JSON number 的入口契约（schema 手写 "number"）。
    # 入站精度边界见台账（与 Q4 同类）；下游 PricingRequest 会归一 Decimal 再计算。
    quantity: float,
    customer_id: int | None = None,
    quoted_price: float | None = None,
) -> dict:
    # ⚠️ **先过一遍普通接口那一份入参校验**（issue #14）。
    #
    # 从前这里把模型给的参数**直接**传给 `pricing_service.calculate_price`，
    # 于是同一个数字在两条路径上结果不同 —— 实测：
    #   数量 0  → 工具**放行**（算出 0 元的"建议价"，看着像正常结果）
    #   数量 -1 → 工具**放行**
    #   数量 1.5 / 拟报价 100.0 → `Decimal × float` 抛 **TypeError**（冒成 500）
    # 而普通接口 `/pricing/calculate` 对同样输入一律 40001「数量必须大于 0」。
    #
    # JSON Schema 与 Python 类型注解**都不能代替运行时校验**：
    # schema 里写的是 `"type": "number"`，模型完全可能给 0、负数或小数。
    # 复用 `PricingRequest` 才是"两条路径同一套边界"的唯一可靠做法 ——
    # 以后接口那边加了新约束，工具自动跟上，不会再各写一遍。
    from pydantic import ValidationError

    from app.modules.pricing.schema import PricingRequest

    try:
        payload = PricingRequest(
            sku_id=sku_id,
            quantity=quantity,
            customer_id=customer_id,
            quoted_price=quoted_price,
        )
    except ValidationError as exc:
        # Pydantic 的英文报错不能原样回给用户（Agent 会把这句话转述出去）
        bad = (exc.errors() or [{}])[0]
        field = str(bad.get("loc", ("",))[-1]) if bad.get("loc") else ""
        label = {"quantity": "数量", "quoted_price": "拟报价", "sku_id": "SKU"}.get(
            field, field or "入参"
        )
        raise AppError(
            ErrorCode.PARAM_ERROR,
            f"核价入参不合法：{label} 需要"
            + ("大于 0 的数字" if field in ("quantity", "quoted_price") else "合法的值"),
            422,
        ) from exc

    # 带客户核价时，客户必须在该用户数据范围内（A11：与普通界面同一纪律）
    if payload.customer_id is not None:
        from app.modules.customer.visibility import assert_customer_in_scope

        customer = await ctx.session.get(Customer, payload.customer_id)
        if customer is None or customer.deleted_at is not None:
            raise AppError(ErrorCode.NOT_FOUND, "客户不存在", 404)
        await assert_customer_in_scope(ctx.session, ctx.user, customer)
    result = await pricing_service.calculate_price(
        ctx.session,
        sku_id=payload.sku_id,
        quantity=payload.quantity,
        customer_id=payload.customer_id,
        quoted_price=payload.quoted_price,
        role_codes=ctx.user.roles,
    )
    data = {
        "sku": result["sku"]["sku_code"],
        "base_cost": result["cost"]["base_cost"],
        "standard_price": result["standard_price"],
        "recommended_price": result["recommended_price"],
        "recommended_range": result["recommended_range"],
        "minimum_price": result["minimum_price"],
        "quoted_price": result["quoted_price"],
        "profit": result["profit"],
        "profit_rate": result["profit_rate"],
        "authorized_min_margin": result["authorized_min_margin"],
        "approval_required": result["approval_required"],
        "below_hard_floor": result["approval_triggers"].get("below_hard_floor", False),
        "warnings": result["warnings"],
    }
    # A11：Agent 与普通界面**同一套**脱敏 —— 直接复用 pricing 模块的实现，
    # **不要在这里再维护一份清单**（2026-10-14 审查）。
    #
    # 原来这里手写了一份 `("base_cost", "minimum_price", "profit", "profit_rate")`，
    # 而 `pricing/router.py::_sanitize_pricing_result` 的清单更长：还包含
    # `standard_price` 与 `authorized_min_margin`（后者能与建议价反推成本区间），
    # 以及 `hard_floor_price` / `profit_with_refund` 等。两份清单必然漂移 ——
    # 那个函数的注释本身就警告过"写第二份迟早会漏字段"。
    from app.modules.pricing.router import _sanitize_pricing_result

    before = {k: data.get(k) for k in ("base_cost", "minimum_price", "profit", "profit_rate")}
    data = _sanitize_pricing_result(data, ctx.user)
    if not ctx.user.has("price:manage") and any(
        before.get(k) is not None for k in before
    ):
        data["warnings"] = [*data["warnings"], "成本、保护价与利润仅价格管理员可见"]
    return data


async def _active_order_ids(
    ctx: ToolContext, *, customer_id: int | None = None, order_id: int | None = None
) -> list[int]:
    """当前用户责任范围内、**未取消**的订单 id。

    口径与 `payment/service.visible_order_ids_stmt`（应收与回款的唯一范围来源）
    和 `analytics.receivable_stats`（排除取消单）保持一致：
    "计划与实收同范围、取消单不计"。三个取数入口（应收汇总、客户全貌待回款、
    订单详情财务块）共用它，避免又写出第四套范围判断。
    """
    from app.modules.payment import service as payment_service

    stmt = select(SalesOrder.id).where(SalesOrder.status != "cancelled")
    if customer_id is not None:
        stmt = stmt.where(SalesOrder.customer_id == customer_id)
    if order_id is not None:
        stmt = stmt.where(SalesOrder.id == order_id)
    visible = await payment_service.visible_order_ids_stmt(ctx.session, ctx.user)
    if visible is not None:
        stmt = stmt.where(SalesOrder.id.in_(visible))
    return list((await ctx.session.execute(stmt)).scalars().all())


def _currency_of(value: str | None) -> str:
    """币种归一：空值按人民币兜底（库里历史行的默认值就是 CNY）。"""
    return (value or "CNY").upper()


async def _receivable_scope_stmt(ctx: ToolContext, order_id: int | None = None):
    """应收范围过滤——**复用 payment 模块已有的责任范围子查询**。

    `payment/service.visible_order_ids_stmt` 就是"当前用户可见订单"的唯一实现
    （列表、详情、回款确认都用它），这里直接调用而不是再写一遍
    `SalesOrder.owner_id.in_(scoped_owner_ids)`：口径只有一份，才不会出现
    "应收页看不到、AI 却报得出来"这种两套真相。

    顺带修掉原先的 `SalesOrder.id.in_(owner_ids)`——它把**员工编号**当成了
    **订单编号**（§8.4：员工 10 自己的订单 700 应收 100 被漏掉，别人 id=10 的
    订单 500 被算进来）。
    """
    from app.modules.payment import service as payment_service

    stmt = select(ReceivablePlan).join(SalesOrder, SalesOrder.id == ReceivablePlan.order_id)
    # 已取消订单不产生正式应收（与 analytics.receivable_stats / payment_stats
    # 的既有规则一致：`SalesOrder.status != "cancelled"`）
    stmt = stmt.where(SalesOrder.status != "cancelled")
    visible = await payment_service.visible_order_ids_stmt(ctx.session, ctx.user)
    if visible is not None:
        stmt = stmt.where(ReceivablePlan.order_id.in_(visible))
    if order_id is not None:
        stmt = stmt.where(ReceivablePlan.order_id == order_id)
    return stmt


async def _receivables_by_currency(
    ctx: ToolContext, order_ids: list[int]
) -> tuple[dict[str, dict], list[ReceivablePlan]]:
    """按订单集合汇总应收与已确认回款，**按币种分组**。

    口径与 `analytics.service.receivable_stats` 完全一致（那页是责任口径：
    计划与实收都按订单当前负责人），差别只有两点，都是为了 AI 场景更安全：

    1. **按币种分组**：计划/回款的 `currency` 各自分组。直接把 USD 与 CNY
       相加会得出"200 元"这种没有币种的假数字，所以这里不提供跨币种合计；
    2. **Decimal 计算**：不经过 float，避免累加误差。
    """
    groups: dict[str, dict] = {}
    if not order_ids:
        return groups, []

    plans = (
        await ctx.session.execute(
            select(ReceivablePlan).where(
                ReceivablePlan.order_id.in_(order_ids),
                ReceivablePlan.status != "cancelled",
            )
        )
    ).scalars().all()

    plan_amount: dict[str, Decimal] = {}
    plan_count: dict[str, int] = {}
    for plan in plans:
        code = _currency_of(plan.currency)
        plan_amount[code] = plan_amount.get(code, Decimal(0)) + Decimal(plan.amount or 0)
        plan_count[code] = plan_count.get(code, 0) + 1

    received_rows = (
        await ctx.session.execute(
            select(
                PaymentRecord.currency,
                func.coalesce(func.sum(PaymentRecord.received_amount), 0),
            )
            .where(
                PaymentRecord.status == "confirmed",
                PaymentRecord.order_id.in_(order_ids),
            )
            .group_by(PaymentRecord.currency)
        )
    ).all()
    received_amount: dict[str, Decimal] = {}
    for code, total in received_rows:
        key = _currency_of(code)
        received_amount[key] = received_amount.get(key, Decimal(0)) + Decimal(total or 0)

    from app.modules.payment import service as payment_service
    effective = payment_service.effective_allocations()
    allocated_rows = (await ctx.session.execute(select(effective.c.currency, func.sum(effective.c.amount))
        .where(effective.c.order_id.in_(order_ids)).group_by(effective.c.currency))).all()
    allocated_by_currency = {_currency_of(code): Decimal(amount) for code, amount in allocated_rows}
    for code in sorted(set(plan_amount) | set(received_amount)):
        planned = plan_amount.get(code, Decimal(0))
        got = received_amount.get(code, Decimal(0))
        groups[code] = {
            "currency": code,
            "plan_count": plan_count.get(code, 0),
            "plan_amount": round(planned, 2),
            "received_amount": round(got, 2),
            "allocated_amount": round(allocated_by_currency.get(code, Decimal(0)), 2),
            "unallocated_amount": round(max(got - allocated_by_currency.get(code, Decimal(0)), Decimal(0)), 2),
            "unreceived_amount": round(planned - got, 2),
        }
    return groups, list(plans)


@tool(
    "get_receivables_summary",
    "汇总应收与回款情况：应收合计、已收、未收、逾期节点（按币种分组）。",
    {"type": "object", "properties": {"order_id": {"type": "integer"}}},
    "L1",
    permissions=('payment:view',),
)
async def get_receivables_summary(ctx: ToolContext, order_id: int | None = None) -> dict:
    """应收与回款汇总（责任口径：按订单**当前负责人**）。

    修前的两个错（§8.4）：
    1. `SalesOrder.id.in_(owner_ids)` 把员工编号当订单编号——既漏掉自己的应收，
       又读到"订单 id 恰好等于某员工编号"的别人的金额；
    2. 计划额与实收额之间没有币种分组，100 USD 与 100 CNY 会被相加成"200"。

    修法：范围走 `payment.visible_order_ids_stmt`（唯一口径）、排除取消订单、
    Decimal 计算、按币种分组。指定 `order_id` 时**先校验订单在不在责任范围内**，
    范围外返回受控的"无权/不可见"响应（不泄漏该订单是否存在之外的信息）。
    """
    from app.modules.payment import service as payment_service

    if order_id is not None:
        order = await ctx.session.get(SalesOrder, order_id)
        if order is None:
            raise AppError(ErrorCode.NOT_FOUND, "订单不存在", 404)
        # `allow_unowned=False`：无负责人的订单属于脏数据，不放行
        # （与 `payment.assert_order_visible` / `insights.receivable_risk` 同口径）
        await ensure_in_scope(
            ctx.session, ctx.user, owner_id=order.owner_id, label="订单"
        )
        if order.status == "cancelled":
            # 取消单没有正式应收。明确说出来，而不是回一堆 0 让人以为"收齐了"。
            return {
                "scope": {"order_id": order_id},
                "order_status": "cancelled",
                "order_status_label": ORDER_STATUS_LABEL.get(order.status, order.status),
                "groups": [],
                "overdue": [],
                "notice": "该订单已取消，按现有规则不产生正式应收",
            }
        order_ids = [order_id]
    else:
        visible = await payment_service.visible_order_ids_stmt(ctx.session, ctx.user)
        if visible is None:
            order_ids = list(
                (
                    await ctx.session.execute(
                        select(SalesOrder.id).where(SalesOrder.status != "cancelled")
                    )
                ).scalars().all()
            )
        else:
            order_ids = list(
                (
                    await ctx.session.execute(
                        select(SalesOrder.id).where(
                            SalesOrder.status != "cancelled",
                            SalesOrder.id.in_(visible),
                        )
                    )
                ).scalars().all()
            )

    groups, plans = await _receivables_by_currency(ctx, order_ids)

    # 逐节点未收金额：已确认回款要按**节点的**币种抵消，不能跨币种相减
    received_by_plan = await payment_service.confirmed_amounts(ctx.session, [p.id for p in plans])
    # 逾期列表走**全项目唯一判据**（payment 侧 is_plan_overdue）：
    # 旧实现按 `plan.status == "overdue"` 筛，而状态列可能因"时间自己走过、
    # 没人写库"而不准（收过部分款+过期的那类尤其容易漏）。
    # 2026-10-13 主人拍板：到期未收齐即逾期。
    from app.modules.payment.service import is_plan_overdue
    from app.core.timebase import today_business

    _today = today_business()
    overdue = [
        {
            "order_id": plan.order_id,
            "plan_name": plan.plan_name,
            "due_date": plan.due_date.isoformat() if plan.due_date else None,
            "currency": _currency_of(plan.currency),
            "remaining_amount": round(
                Decimal(plan.amount or 0) - received_by_plan.get(plan.id, Decimal(0)), 2
            ),
        }
        for plan in plans
        if is_plan_overdue(
            status=plan.status,
            balance=Decimal(plan.amount or 0) - received_by_plan.get(plan.id, Decimal(0)),
            due_date=plan.due_date,
            today=_today,
        )
    ]

    # 单币种时补一组顶层标量，方便模型直接引用与既有调用方复用；
    # 多币种时**故意不给**顶层合计——给了必然被误当成"总金额"相加。
    result: dict = {
        "scope": {"order_id": order_id},
        "currency_count": len(groups),
        "by_currency": list(groups.values()),
        "overdue": overdue,
        "overdue_count": len(overdue),
    }
    if len(groups) == 1:
        only = next(iter(groups.values()))
        result.update(
            {
                "currency": only["currency"],
                "plan_count": only["plan_count"],
                "plan_amount": only["plan_amount"],
                "received_amount": only["received_amount"],
                "allocated_amount": only["allocated_amount"],
                "unallocated_amount": only["unallocated_amount"],
                "unreceived_amount": only["unreceived_amount"],
            }
        )
    elif not groups:
        result.update(
            {
                "currency": None,
                "plan_count": 0,
                "plan_amount": 0.0,
                "received_amount": 0.0,
                "unreceived_amount": 0.0,
            }
        )
    else:
        result["notice"] = "存在多个币种的应收，已按币种分组；不同币种不做合计"
    return result


# ------------------------------------------------------------------ L2 确认后执行

@tool(
    "create_followup",
    "记录一条跟进（已经发生的销售行为）。需要用户确认后才会写入。",
    {
        "type": "object",
        "properties": {
            "content": {"type": "string", "description": "跟进内容"},
            "customer_id": {"type": "integer"},
            "opportunity_id": {"type": "integer"},
            "followup_type": {"type": "string", "description": "电话 / 微信 / 拜访 / 邮件"},
            "customer_feedback": {"type": "string"},
            "next_action": {"type": "string", "description": "下一动作；普通跟进必填"},
            "task_due_at": {"type": "string", "description": "下次跟进时间，含时区的 ISO 8601；普通跟进必填"},
            "exemption_reason": {"type": "string", "enum": ["customer_declined", "business_closed", "waiting_external"], "description": "免填原因：客户明确拒绝、业务关闭、等待外部固定节点。选择后不填下一动作和时间"},
        },
        "required": ["content"],
    },
    "L2",
    "customer",
    ("followup:create",),
)
async def create_followup(ctx: ToolContext, **kwargs) -> dict:
    from pydantic import ValidationError
    from app.modules.followup.schema import FollowUpCreate
    from app.modules.followup.mutations import create_manual_followup

    try:
        payload = FollowUpCreate(**{**kwargs, "request_key": f"agent:{ctx.action_id}" if ctx.action_id else None})
    except ValidationError as exc:
        raise AppError(ErrorCode.PARAM_ERROR, "请补齐下一动作和含时区的下次时间，或选择免填原因", 422) from exc
    followup, replayed = await create_manual_followup(ctx.session, ctx.user, payload, source="AGENT")
    # 与 AgentAction 执行状态一起提交，避免工具先提交导致确认重试重复写入。
    return {"followup_id": followup.id, "task_id": followup.next_task_id,
            "replayed": replayed, "message": "跟进已记录"}


@tool(
    "create_task",
    "创建一条待办任务（未来要执行的动作）。需要用户确认后才会写入。",
    {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "due_at": {"type": "string", "description": "ISO 时间，例如 2026-09-30T10:00:00+08:00"},
            "priority": {"type": "string", "enum": ["high", "normal", "low"]},
            "customer_id": {"type": "integer"},
            "opportunity_id": {"type": "integer"},
        },
        "required": ["title"],
    },
    "L2",
    "task",
    ("task:manage",),
)
async def create_task(ctx: ToolContext, **kwargs) -> dict:
    payload = {k: v for k, v in kwargs.items() if v is not None}
    due_at = payload.get("due_at")
    parsed_due = None
    if due_at:
        try:
            parsed_due = datetime.fromisoformat(str(due_at).replace("Z", "+00:00"))
        except ValueError as exc:
            raise AppError(ErrorCode.PARAM_ERROR, f"时间格式不对：{due_at}") from exc
    # 业务关联必须走**与普通建任务同一份**校验（C5-03，2026-10-10 修）。
    #
    # 此前这里直接 `Task(...)`，完全绕过 `normalize_task_refs`。实测同一个用户
    # （张三，数据范围 self）用这个工具能建出：
    #   - 关联**不存在**的客户/商机 id（返回 200，库里留下悬空引用）
    #   - 关联**别人业务员**的客户（越权）
    #   - 客户与商机**不是同一家**
    # 而同一批输入走 `POST /tasks` 分别被拒为 404 / 403 / 403。
    # AI 不该比人少一道关：它写的是同一张表、同一批字段。
    #
    # `normalize_task_refs` 只读写 `<kind>_id` 这几个键，所以把净化后的引用合并回
    # payload 即可（其余字段保持工具自己的语义：title / due_at / priority / task_type）。
    from app.modules.task.refs import normalize_task_refs

    ref_keys = ("customer_id", "lead_id", "opportunity_id", "quote_id", "order_id", "sample_id")
    refs = {k: payload[k] for k in ref_keys if payload.get(k) is not None}
    if refs:
        normalized, _ = await normalize_task_refs(ctx.session, ctx.user, refs, strict=True)
        payload = {**payload, **{k: normalized.get(k) for k in ref_keys}}

    task = Task(
        title=payload["title"],
        task_type="agent",
        customer_id=payload.get("customer_id"),
        opportunity_id=payload.get("opportunity_id"),
        owner_id=ctx.user.id,
        priority=payload.get("priority", "normal"),
        status="pending",
        due_at=parsed_due,
        source="agent",
    )
    ctx.session.add(task)
    await ctx.session.flush()
    await write_audit(
        ctx.session,
        operator_id=ctx.user.id,
        action="create",
        business_type="task",
        business_id=task.id,
        after={"title": task.title, "due_at": due_at},
        source="AGENT",
    )
    # 只 flush 不 commit（C5-04，2026-10-10 修）。
    #
    # 原来这里 `await ctx.session.commit()` —— 它会把 Gateway 在
    # `execute_action` 里持有的**动作行锁提前释放**，而此刻动作状态还没改成
    # `executed`。受控并发交错下两个请求都读到「待确认」，各自执行一次写动作
    # （同一张确认卡建出两条任务）。工具成功后如果执行记录那一步再失败，
    # 还多一个「业务已提交、动作未完成」的窗口。
    #
    # 现在业务数据、动作状态、审计、执行记录**由 Gateway 一次提交**：
    # 要么全成、要么全不成。这也与项目既有约定一致 ——
    # `write_audit` 的文档就写着「不 commit，由调用方的事务统一提交」，
    # 这 5 个工具自己 commit 才是异类。
    await ctx.session.flush()
    return {"task_id": task.id, "message": "任务已创建"}


@tool(
    "update_opportunity_next_action",
    "更新商机的「下一步动作」。需要用户确认后才会写入。",
    {
        "type": "object",
        "properties": {
            "opportunity_id": {"type": "integer"},
            "next_action": {"type": "string"},
        },
        "required": ["opportunity_id", "next_action"],
    },
    "L2",
    "opportunity",
    ("opportunity:manage",),
)
async def update_opportunity_next_action(
    ctx: ToolContext, opportunity_id: int, next_action: str
) -> dict:
    opportunity = await ctx.session.get(Opportunity, opportunity_id)
    if opportunity is None or opportunity.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "商机不存在", 404)
    # 与同文件其它商机工具同一纪律（get_opportunity_detail 就是这么做的）：
    # 只判存在的话，改个 id 就能把别人商机的"下一步动作"改掉。
    await _ensure_in_scope(ctx, Opportunity.owner_id, Opportunity.id, opportunity_id, "商机")
    before = opportunity.next_action
    opportunity.next_action = next_action
    await write_audit(
        ctx.session,
        operator_id=ctx.user.id,
        action="update",
        business_type="opportunity",
        business_id=opportunity.id,
        before={"next_action": before},
        after={"next_action": next_action},
        source="AGENT",
    )
    # 只 flush 不 commit（C5-04，2026-10-10 修）。
    #
    # 原来这里 `await ctx.session.commit()` —— 它会把 Gateway 在
    # `execute_action` 里持有的**动作行锁提前释放**，而此刻动作状态还没改成
    # `executed`。受控并发交错下两个请求都读到「待确认」，各自执行一次写动作
    # （同一张确认卡建出两条任务）。工具成功后如果执行记录那一步再失败，
    # 还多一个「业务已提交、动作未完成」的窗口。
    #
    # 现在业务数据、动作状态、审计、执行记录**由 Gateway 一次提交**：
    # 要么全成、要么全不成。这也与项目既有约定一致 ——
    # `write_audit` 的文档就写着「不 commit，由调用方的事务统一提交」，
    # 这 5 个工具自己 commit 才是异类。
    await ctx.session.flush()
    return {"opportunity_id": opportunity.id, "next_action": next_action}


# ------------------------------------------------------------------ L3 审批后执行

@tool(
    "request_quote_approval",
    "把某个报价版本提交审批（用于低于权限的报价）。这是 L3 动作，需要用户确认后转审批流程。",
    {
        "type": "object",
        "properties": {
            "quote_version_id": {"type": "integer"},
            "reason": {"type": "string"},
        },
        "required": ["quote_version_id"],
    },
    "L3",
    "quote",
    ("quote:manage",),
)
async def request_quote_approval(
    ctx: ToolContext, quote_version_id: int, reason: str | None = None
) -> dict:
    from app.modules.quote import service as quote_service

    # 与 HTTP 入口（报价的提交审批）同一口径：下面的 submit_for_approval 不带范围参数，
    # 范围只能在这一层把——否则改个 id 就能把别人的报价版本提交审批（还会触发审批通知）。
    version = await quote_service.get_visible_version(ctx.session, ctx.user, quote_version_id)
    quote = await quote_service.get_visible_quote(ctx.session, ctx.user, version.quote_id)
    instance, required = await quote_service.submit_for_approval(
        ctx.session,
        quote=quote,
        version=version,
        applicant_id=ctx.user.id,
        user_roles=ctx.user.roles,
        reason=reason,
        can_see_floor=ctx.user.has("price:manage"),
    )
    await write_audit(
        ctx.session,
        operator_id=ctx.user.id,
        action="submit_approval",
        business_type="quote",
        business_id=quote.id,
        after={"approval_required": required, "source": "AGENT"},
        source="AGENT",
    )
    # 只 flush 不 commit（C5-04，2026-10-10 修）。
    #
    # 原来这里 `await ctx.session.commit()` —— 它会把 Gateway 在
    # `execute_action` 里持有的**动作行锁提前释放**，而此刻动作状态还没改成
    # `executed`。受控并发交错下两个请求都读到「待确认」，各自执行一次写动作
    # （同一张确认卡建出两条任务）。工具成功后如果执行记录那一步再失败，
    # 还多一个「业务已提交、动作未完成」的窗口。
    #
    # 现在业务数据、动作状态、审计、执行记录**由 Gateway 一次提交**：
    # 要么全成、要么全不成。这也与项目既有约定一致 ——
    # `write_audit` 的文档就写着「不 commit，由调用方的事务统一提交」，
    # 这 5 个工具自己 commit 才是异类。
    await ctx.session.flush()
    return {
        "approval_required": required,
        "approval_id": instance.id if instance else None,
        "message": "已提交审批" if required else "价格在权限内，报价已通过",
    }


# ==================================================================
# 03-API §38 补齐的 8 个工具
# 只读的走 L1（自动执行），会写数据的一律 L2（用户确认后执行）。
# 所有读取都走 _scope，Agent 不能绕过数据范围。
# ==================================================================


@tool(
    "search_leads",
    "按关键词搜索线索，可按状态过滤（pending 待分配 / assigned 已分配 / following 跟进中 / converted 已转客户 / invalid 无效）。",
    {
        "type": "object",
        "properties": {
            "keyword": {"type": "string"},
            "status": {"type": "string"},
        },
    },
    "L1",
    permissions=('lead:view',),
)
async def search_leads(ctx: ToolContext, keyword: str = "", status: str = "") -> dict:
    from app.modules.lead.model import Lead

    stmt = select(Lead).where(Lead.deleted_at.is_(None))
    if keyword:
        like = f"%{keyword}%"
        stmt = stmt.where(
            Lead.name.ilike(like) | Lead.company_name.ilike(like) | Lead.mobile.ilike(like)
        )
    if status:
        stmt = stmt.where(Lead.status == status)
    # 只看自己参与的线索；没有跟进人的线索仅主管可见（与线索中心一致）
    from app.modules.lead.followers import lead_scope_clause

    clause = lead_scope_clause(
        await scoped_owner_ids(ctx.session, ctx.user),
        include_unassigned=ctx.user.has("lead:assign"),
    )
    if clause is not None:
        stmt = stmt.where(clause)
    stmt = stmt.order_by(Lead.id.desc()).limit(15)

    from app.modules.lead.service import STATUS_LABEL

    rows = (await ctx.session.execute(stmt)).scalars().all()
    return {
        "count": len(rows),
        "leads": [
            {
                "id": lead.id,
                "name": lead.name,
                "company_name": lead.company_name,
                "mobile": lead.mobile,
                "status": lead.status,
                "status_label": STATUS_LABEL.get(lead.status, lead.status),
                "source": lead.source,
            }
            for lead in rows
        ],
    }


@tool(
    "get_contact",
    "查看联系人详情（职位、手机、邮箱、是否主要联系人），用于确认对接人。",
    {"type": "object", "properties": {"contact_id": {"type": "integer"}}, "required": ["contact_id"]},
    "L1",
    permissions=('customer:view',),
)
async def get_contact(ctx: ToolContext, contact_id: int) -> dict:
    contact = await ctx.session.get(Contact, contact_id)
    if contact is None or contact.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "联系人不存在", 404)
    # 联系人没有 owner，范围跟所属客户走
    if contact.customer_id is not None:
        from app.modules.customer.visibility import assert_customer_in_scope

        customer = await ctx.session.get(Customer, contact.customer_id)
        if customer is not None:
            await assert_customer_in_scope(ctx.session, ctx.user, customer)
    # ⚠️ **必须走统一脱敏口径**，不能手写字典把 `mobile/phone/email/wechat` 原样吐出去。
    #
    # `customer_service.serialize_contacts_masked` 的 docstring 点名了五个入口必须共用
    # 同一份规则：「联系人列表、详情、搜索、**AI 工具**、导出」—— 这个工具正是那个
    # "AI 工具"入口，之前漏了它，于是：
    #   · 只有 `customer:view` 的人先从列表拿到联系人 id（列表返回的是脱敏值，但带 id），
    #     再让 Agent 调 get_contact → 拿到完整手机号/微信；
    #   · 更严重的是工具结果会作为 `role=tool` 消息**原样发给外部大模型**；
    #   · `customer:contact_full` 这道显式授权因此形同虚设。
    from app.modules.customer.service import serialize_contact_masked

    return await serialize_contact_masked(ctx.session, ctx.user, contact)


@tool(
    "get_product",
    "查看产品详情及其 SKU 列表（规格、箱规、MOQ、单位）。",
    {"type": "object", "properties": {"product_id": {"type": "integer"}}, "required": ["product_id"]},
    "L1",
    permissions=('product:view',),
)
async def get_product(ctx: ToolContext, product_id: int) -> dict:
    product = await ctx.session.get(Product, product_id)
    if product is None or product.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "产品不存在", 404)
    skus = (
        await ctx.session.execute(
            select(Sku).where(Sku.product_id == product_id, Sku.deleted_at.is_(None))
        )
    ).scalars().all()
    return {
        "id": product.id,
        "name": product.name,
        "description": product.description,
        "skus": [
            {
                "id": sku.id,
                "sku_code": sku.sku_code,
                "specification": sku.specification,
                "color": sku.color,
                "material": sku.material,
                "weight": sku.weight if sku.weight is not None else None,
                "carton_qty": sku.carton_qty,
                "moq": sku.moq,
                "unit": sku.unit,
                "status": sku.status,
            }
            for sku in skus
        ],
    }


@tool(
    "search_skus",
    "按关键词搜索 SKU（编码 / 规格 / 产品名），适合「客户问的是某个规格」这种场景。",
    {
        "type": "object",
        "properties": {"keyword": {"type": "string"}, "limit": {"type": "integer"}},
        "required": ["keyword"],
    },
    "L1",
    permissions=('product:view',),
)
async def search_skus(ctx: ToolContext, keyword: str, limit: int = 15) -> dict:
    like = f"%{keyword.strip()}%"
    rows = (
        await ctx.session.execute(
            select(Sku, Product.name)
            .join(Product, Product.id == Sku.product_id)
            .where(
                Sku.deleted_at.is_(None),
                Sku.status == "active",
                or_(
                    Sku.sku_code.ilike(like),
                    Sku.specification.ilike(like),
                    Sku.name.ilike(like),
                    Product.name.ilike(like),
                ),
            )
            .limit(max(1, min(limit, 50)))
        )
    ).all()
    return {
        "keyword": keyword,
        "count": len(rows),
        "skus": [
            {
                "id": sku.id,
                "product": product_name,
                "sku_code": sku.sku_code,
                "specification": sku.specification,
                "moq": sku.moq,
                "unit": sku.unit,
            }
            for sku, product_name in rows
        ],
    }


@tool(
    "calculate_logistics",
    "物流试算：给 SKU 与数量算计费重、运费与时效，可指定起运地、目的地、运输方式。",
    {
        "type": "object",
        "properties": {
            "sku_id": {"type": "integer"},
            "quantity": {"type": "number"},
            "origin": {"type": "string"},
            "destination": {"type": "string"},
            "shipping_method": {"type": "string"},
        },
        "required": ["sku_id", "quantity"],
    },
    "L1",
    permissions=('product:view',),
)
async def calculate_logistics(
    ctx: ToolContext,
    sku_id: int,
    # 入参注解保持 float：模型 JSON number 入口契约，下游 schema 归一 Decimal。
    quantity: float,
    origin: str | None = None,
    destination: str | None = None,
    shipping_method: str | None = None,
) -> dict:
    from pydantic import ValidationError

    from app.modules.pricing import logistics as logistics_service
    from app.modules.pricing.logistics_schema import LogisticsCalculateRequest

    try:
        payload = LogisticsCalculateRequest(sku_id=sku_id, quantity=quantity)
    except ValidationError as exc:
        field = exc.errors()[0]["loc"][0]
        message = "数量必须是有效数字" if field == "quantity" else "SKU 编号必须是整数"
        raise AppError(ErrorCode.PARAM_ERROR, message, 422) from exc

    prepared = await logistics_service.prepare(
        ctx.session,
        sku_id=payload.sku_id,
        quantity=payload.quantity,
        origin=origin,
        destination=destination,
        shipping_method=shipping_method,
    )
    options = prepared["options"]
    return {
        "sku": prepared["sku"]["sku_code"],
        "quantity": prepared["quantity"],
        "measures": {
            "actual_weight": _measure(prepared["measures"]["actual_weight"]),
            "volume": _measure(prepared["measures"]["volume"]),
            "chargeable_weight": _measure(prepared["measures"]["chargeable_weight"]),
            "chargeable_basis": prepared["measures"]["chargeable_basis"],
        },
        "options": options[:5],
        "warnings": prepared["warnings"],
    }


@tool(
    "get_order",
    "查看订单详情：金额、履约状态、明细、应收与已回款情况。",
    {"type": "object", "properties": {"order_id": {"type": "integer"}}, "required": ["order_id"]},
    "L1",
    permissions=('order:view',),
)
async def get_order(ctx: ToolContext, order_id: int) -> dict:
    from app.modules.order import service as order_service
    from app.modules.payment import service as payment_service

    order = await ctx.session.get(SalesOrder, order_id)
    if order is None:
        raise AppError(ErrorCode.NOT_FOUND, "订单不存在", 404)
    await _ensure_in_scope(ctx, SalesOrder.owner_id, SalesOrder.id, order_id, "订单")

    items = (
        await ctx.session.execute(
            select(SalesOrderItem).where(SalesOrderItem.order_id == order_id)
        )
    ).scalars().all()
    # 应收/回款块要 `payment:view`：`order:view` 回答的是"能不能看这张单"，
    # 回答不了"能不能看这家公司的钱"。财务块的取数也要一起省掉——
    # 无权还去查一遍，等于把"有没有这笔钱"通过耗时/日志漏出去（§8.3 同一纪律）。
    finance_ok = ctx.user.has("payment:view")
    plans = []
    if finance_ok:
        plans = (
            await ctx.session.execute(
                select(ReceivablePlan).where(
                    ReceivablePlan.order_id == order_id,
                    ReceivablePlan.status != "cancelled",
                )
            )
        ).scalars().all()
    scope = await order_service.order_context(ctx.session, [order])
    result = {
        "id": order.id,
        "order_no": order.order_no,
        "customer_name": scope["customers"].get(order.customer_id),
        "total_amount": _money(order.total_amount),
        "currency": _currency_of(order.currency),
        "status": order.status,
        "status_label": ORDER_STATUS_LABEL.get(order.status, order.status),
        "delivery_date": order.delivery_date.isoformat() if order.delivery_date else None,
        "items": [
            {
                # 订单明细用的是 sku_snapshot（快照字符串），不是 quote_items 的 sku_code_snapshot
                "sku": item.sku_snapshot,
                "specification": item.specification,
                "quantity": item.quantity,
                "unit_price": _money(item.unit_price),
                "amount": _money(item.amount),
            }
            for item in items
        ],
    }
    if finance_ok:
        result["receivables"] = [
            {
                "plan_name": plan.plan_name,
                "due_date": plan.due_date.isoformat() if plan.due_date else None,
                "amount": _money(plan.amount),
                "currency": _currency_of(plan.currency),
                "status": plan.status,
            }
            for plan in plans
        ]
        result["received_amount"] = _money(scope["received"].get(order.id, 0))
        result["received_currency"] = _currency_of(order.currency)
        result["finance"] = await payment_service.order_finance_summary(ctx.session, order.id)
    else:
        result["unavailable_blocks"] = ["应收与回款（需要 payment:view）"]
    return result


@tool(
    "create_quote_draft",
    "从商机生成报价草稿（按核价建议价自动带入明细）。生成的是**草稿**，不会自动发送或提交审批。需要用户确认后才会写入。opportunity_id 必填（D8 口径：报价必须挂商机）：用户没指明商机时，先向用户确认用哪个商机，不要猜测商机 id。",
    {
        "type": "object",
        "properties": {
            "opportunity_id": {"type": "integer"},
            "currency": {"type": "string", "description": "默认 CNY（内贸）"},
        },
        "required": ["opportunity_id"],
    },
    "L2",
    "quote",
    ("quote:manage",),
)
async def create_quote_draft(
    ctx: ToolContext, opportunity_id: int, currency: str = "CNY"
) -> dict:
    from app.modules.quote import service as quote_service

    opportunity = await ctx.session.get(Opportunity, opportunity_id)
    if opportunity is None or opportunity.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "商机不存在", 404)

    quote = await quote_service.create_quote(
        ctx.session,
        user=ctx.user,
        opportunity=opportunity,
        currency=currency or "CNY",
    )
    # 只把标量写进审计与返回值。`_quote` / `_version` 是 ORM 对象，
    # 混进来会让 JSON 列写入直接报 "not JSON serializable"。
    payload = {
        key: value for key, value in quote.items() if not key.startswith("_")
    }
    await write_audit(
        ctx.session,
        operator_id=ctx.user.id,
        action="create",
        business_type="quote",
        business_id=payload["quote_id"],
        after={**payload, "source": "AGENT"},
        source="AGENT",
    )
    # 只 flush 不 commit（C5-04，2026-10-10 修）。
    #
    # 原来这里 `await ctx.session.commit()` —— 它会把 Gateway 在
    # `execute_action` 里持有的**动作行锁提前释放**，而此刻动作状态还没改成
    # `executed`。受控并发交错下两个请求都读到「待确认」，各自执行一次写动作
    # （同一张确认卡建出两条任务）。工具成功后如果执行记录那一步再失败，
    # 还多一个「业务已提交、动作未完成」的窗口。
    #
    # 现在业务数据、动作状态、审计、执行记录**由 Gateway 一次提交**：
    # 要么全成、要么全不成。这也与项目既有约定一致 ——
    # `write_audit` 的文档就写着「不 commit，由调用方的事务统一提交」，
    # 这 5 个工具自己 commit 才是异类。
    await ctx.session.flush()
    payload["message"] = "报价草稿已生成（未发送、未提交审批）"
    return payload


@tool(
    "create_quote_version",
    "在已有报价单上新建一个版本（复制上一版明细，用于改价后再谈）。旧版本不会被覆盖。需要用户确认后才会写入。",
    {"type": "object", "properties": {"quote_id": {"type": "integer"}}, "required": ["quote_id"]},
    "L2",
    "quote",
    ("quote:manage",),
)
async def create_quote_version(ctx: ToolContext, quote_id: int) -> dict:
    from app.modules.quote import service as quote_service

    quote = await quote_service.get_quote_or_404(ctx.session, quote_id)
    version = await quote_service.create_version(ctx.session, quote=quote, user=ctx.user)
    await write_audit(
        ctx.session,
        operator_id=ctx.user.id,
        action="create_version",
        business_type="quote",
        business_id=quote_id,
        after={"version_id": version.id, "version_no": version.version_no, "source": "AGENT"},
        source="AGENT",
    )
    # 只 flush 不 commit（C5-04，2026-10-10 修）。
    #
    # 原来这里 `await ctx.session.commit()` —— 它会把 Gateway 在
    # `execute_action` 里持有的**动作行锁提前释放**，而此刻动作状态还没改成
    # `executed`。受控并发交错下两个请求都读到「待确认」，各自执行一次写动作
    # （同一张确认卡建出两条任务）。工具成功后如果执行记录那一步再失败，
    # 还多一个「业务已提交、动作未完成」的窗口。
    #
    # 现在业务数据、动作状态、审计、执行记录**由 Gateway 一次提交**：
    # 要么全成、要么全不成。这也与项目既有约定一致 ——
    # `write_audit` 的文档就写着「不 commit，由调用方的事务统一提交」，
    # 这 5 个工具自己 commit 才是异类。
    await ctx.session.flush()
    return {
        "quote_id": quote_id,
        "version_id": version.id,
        "version_no": version.version_no,
        "total_amount": _money(version.total_amount),
        "message": f"已新建 V{version.version_no}，明细复制自上一版",
    }


async def _query_quote(ctx: ToolContext, quote_id: int | None, quote_no: str | None) -> Quote:
    from app.modules.quote import service

    ensure_permission(ctx.user, "quote:view")
    if (quote_id is None) == (quote_no is None):
        raise AppError(ErrorCode.PARAM_ERROR, "请提供报价编号或报价单号中的一项", 422)
    if quote_no is not None:
        stmt = select(Quote.id).where(Quote.quote_no == quote_no.strip(), Quote.deleted_at.is_(None))
        owners = await scoped_owner_ids(ctx.session, ctx.user)
        stmt = stmt.where(draft_scope(Quote, ctx.user.id, Quote.owner_id.in_(owners) if owners is not None else None))
        quote_id = (await ctx.session.execute(stmt)).scalar_one_or_none()
        if quote_id is None:
            raise AppError(ErrorCode.NOT_FOUND, "没有找到可查看的报价单，请核对完整单号", 404)
    return await service.get_visible_quote(ctx.session, ctx.user, quote_id)


def _comparison_display(value, field: str) -> str:
    """只格式化展示；单价保留有效小数、至少两位，快照与计算值不变。"""
    if value is None:
        return "无"
    if field in ("quoted_price", "added", "removed", "quantity"):
        whole, _, fraction = format(Decimal(str(value)), ",f").partition(".")
        fraction = fraction.rstrip("0")
        if field != "quantity":
            fraction = fraction.ljust(2, "0")
        return whole + ("." + fraction if fraction else "")
    if field in ("total_amount", "charge_amount", "discount_amount", "logistics_amount", "other_charge_amount"):
        return format(_money(value), ",.2f")
    return str(value)


def _business_link(title: str, path: str) -> str:
    label = re.sub(r"([\\\[\]])", r"\\\1", " ".join(title.split()))
    return f"[{label}]({path})"


@tool(
    "get_approval_progress",
    "只读查询审批进度。提供审批编号查详情；或提供报价编号/完整单号查当前版本审批。查清单必须明确pending_for_me：待我处理为true，本人提交为false；方向不明确先问用户，不能默认选一方。不能推测未记录的具体处理人或审批耗时原因。",
    {"type": "object", "properties": {
        "approval_id": {"type": "integer"}, "quote_id": {"type": "integer"},
        "quote_no": {"type": "string"},
        "status": {"type": "string", "enum": ["pending", "approved", "rejected", "withdrawn", "all"]},
        "pending_for_me": {"type": "boolean", "description": "查待我处理的审批时为true；否则列本人提交的审批"},
        "page": {"type": "integer"},
    }},
    "L1",
    any_permissions=("quote:view", "sample:view", "sample:manage"),
)
async def get_approval_progress(ctx: ToolContext, approval_id: int | None = None,
                                quote_id: int | None = None, quote_no: str | None = None,
                                status: str = "pending", page: int = 1, pending_for_me: bool | None = None) -> dict:
    from app.modules.approval import router as approvals
    from app.modules.approval.model import ApprovalInstance
    from app.modules.quote import service

    ensure_tool_permission(TOOLS["get_approval_progress"], ctx.user)
    if approval_id is not None and (quote_id is not None or quote_no is not None):
        raise AppError(ErrorCode.PARAM_ERROR, "请只选择审批编号或报价单作为查询对象", 422)
    if page < 1 or status not in ("pending", "approved", "rejected", "withdrawn", "all"):
        raise AppError(ErrorCode.PARAM_ERROR, "分页或审批状态不正确", 422)
    if quote_id is not None or quote_no is not None:
        quote = await _query_quote(ctx, quote_id, quote_no)
        if not quote.current_version_id:
            return {"reply": f"报价 {quote.quote_no} 还没有当前版本。\n\n[打开报价单](/quotes/{quote.id})"}
        version = await service.get_visible_version(ctx.session, ctx.user, quote.current_version_id)
        instance = await service.latest_approval(ctx.session, version.id)
        if instance is None:
            labels = {"not_submitted": "尚未提交审批", "approved": "已通过审批", "rejected": "审批被拒绝", "pending": "审批中"}
            return {"reply": f"报价 {quote.quote_no} V{version.version_no}：{labels.get(version.approval_status, '状态待确认')}；没有单独的审批流程记录。\n\n[打开报价单](/quotes/{quote.id}?version={version.id})"}
        approval_id = instance.id
    if approval_id is None:
        if pending_for_me is None:
            return {"needs_clarification": True, "reply": "你要查「待我处理」还是「本人提交」的审批？"}
        if pending_for_me and status != "pending":
            raise AppError(ErrorCode.PARAM_ERROR, "待我处理仅支持待审批状态", 422)
        data = (await approvals.list_approvals(
            status=None if status == "all" else status, mine=not pending_for_me, pending_for_me=pending_for_me,
            page=page, page_size=5, user=ctx.user, session=ctx.session, business_type=None,
        ))["data"]
        rows = data["items"]
        scope_notes = [f"{'待我处理' if pending_for_me else '本人提交'}的审批共 {data['total']} 条，第{page}页展示 {len(rows)} 条。"]
        lines = list(scope_notes)
        for row in rows:
            label = row.get("quote_no") or row.get("sample_no") or f"审批 {row['id']}"
            lines.append(f"- {label}：{row['status_label']}（审批编号 {row['id']}）")
        if page * 5 < data["total"]:
            lines.append("还有后续记录，可继续查下一页。")
        lines.append("\n[打开审批中心](/approvals)")
        return {"total": data["total"], "page": page, "scope_notes": scope_notes, "reply": "\n".join(lines)}
    instance = await ctx.session.get(ApprovalInstance, approval_id)
    if instance is None:
        raise AppError(ErrorCode.NOT_FOUND, "审批单不存在", 404)
    if "admin" not in ctx.user.roles:
        allowed = (ctx.user.has("quote:view") if instance.business_type == "quote_version"
                   else ctx.user.has("sample:view") or ctx.user.has("sample:manage"))
        if not allowed:
            raise AppError(ErrorCode.FORBIDDEN, "没有查看这类审批的权限", 403)
    data = (await approvals.get_approval(approval_id, user=ctx.user, session=ctx.session))["data"]
    summary = data.get("summary") or {}
    title = data.get("quote_no") or data.get("sample_no") or f"审批 {approval_id}"
    lines = [f"{title}：{data['status_label']}。"]
    if data["status"] == "pending":
        assignee = summary.get("current_assignee_name")
        node = summary.get("node_label") or data.get("current_node")
        lines.append(f"当前处理人：{assignee}。" if assignee else f"当前节点：{node or '未记录'}；未记录具体处理人。")
        lines.append("系统未记录等待原因，不能据此判断为什么还未审批。")
    records = data.get("records") or []
    for record in records[-3:]:
        action = {"approve": "通过", "reject": "拒绝", "transfer": "转交", "withdraw": "撤回", "submit": "提交"}.get(record["action"], "处理")
        lines.append(f"- {record.get('approver_name') or '未记录姓名'}：{action}；{record.get('comment') or '无备注'}")
    if len(records) > 3:
        lines.append("仅列最近3条处理记录，完整记录请打开单据查看。")
    path = f"/quotes/{data['quote_id']}?version={data['version_id']}" if data.get("quote_id") else "/approvals"
    lines.append(f"\n[打开单据]({path})")
    return {"approval_id": approval_id, "status": data["status"], "reply": "\n".join(lines)}


@tool(
    "compare_quote_versions",
    "只读比较同一报价的两个版本，金额和差异由程序计算。提供报价编号或完整单号；版本号需同时提供，未提供时比较最近两个可见版本。差异分页返回，不得将本页当全部。",
    {"type": "object", "properties": {
        "quote_id": {"type": "integer"}, "quote_no": {"type": "string"},
        "from_version": {"type": "integer"}, "to_version": {"type": "integer"},
        "page": {"type": "integer"},
    }}, "L1", permissions=("quote:view",),
)
async def compare_quote_versions(ctx: ToolContext, quote_id: int | None = None,
                                 quote_no: str | None = None, from_version: int | None = None,
                                 to_version: int | None = None, page: int = 1) -> dict:
    from app.modules.quote import service

    quote = await _query_quote(ctx, quote_id, quote_no)
    if page < 1 or ((from_version is None) != (to_version is None)):
        raise AppError(ErrorCode.PARAM_ERROR, "请同时指定两个版本号，页码须为正数", 422)
    if from_version is not None and not (0 < from_version < to_version):
        raise AppError(ErrorCode.PARAM_ERROR, "版本号须为正数，旧版本号须小于新版本号", 422)
    numbers = (from_version, to_version) if from_version is not None else None
    data = await service.version_comparison(ctx.session, quote.id, viewer_id=ctx.user.id,
        fallback_creator=quote.created_by or quote.owner_id, version_numbers=numbers, latest_pair=numbers is None)
    if not ctx.user.has("price:manage"):
        service.strip_comparison_cost(data)
    if len(data["versions"]) != 2:
        detail = "未找到两个指定的可见版本" if numbers else "当前可见版本不足两个"
        return {"reply": f"报价 {quote.quote_no} {detail}，暂时无法比较。\n\n[打开报价单](/quotes/{quote.id})"}
    before, after = data["versions"]
    diff = data["diffs"][0]
    split_fees = all(row.get(key) is not None for row in (before, after)
                     for key in ("charge_amount", "logistics_amount", "other_charge_amount"))
    split_fees = split_fees and all(row["charge_amount"] == row["logistics_amount"] + row["other_charge_amount"]
                                   for row in (before, after))
    changes = [change for change in diff["changes"] if change["field"] != "charge_amount" or not split_fees]
    labels = {"added": "新增明细（单价）", "removed": "删除明细（单价）", "quantity": "数量", "quoted_price": "单价", "discount_amount": "整单优惠", "charge_amount": "附加费用合计"}
    for field, label in (("logistics_amount", "运费"), ("other_charge_amount", "其他费用合计"),
                         ("trade_terms", "贸易条款"), ("payment_terms", "付款条款"),
                         ("delivery_terms", "交付条款"), ("valid_until", "有效期")):
        if field in ("logistics_amount", "other_charge_amount") and not split_fees:
            continue
        if before[field] != after[field]:
            changes.append({"field": field, "before": before[field], "after": after[field]})
            labels[field] = label
    scope_notes = [f"{quote.quote_no} V{before['version_no']} → V{after['version_no']}：共 {len(changes)} 项变化，第{page}页展示 {len(changes[(page-1)*5:page*5])} 项。",
                   "备注、附件及各项费用的文字描述未纳入比较。"]
    if not split_fees:
        scope_notes.append("费用拆分未完整留存或与合计不一致，本次只比较附加费用合计，不推断运费和其他费用变化。")
    lines = [f"{quote.quote_no} V{before['version_no']} → V{after['version_no']}：总额 ¥{_comparison_display(before['total_amount'], 'total_amount')} → ¥{_comparison_display(after['total_amount'], 'total_amount')}。", scope_notes[0]]
    for change in changes[(page-1)*5:page*5]:
        old = change.get("before_exact", change.get("before"))
        new = change.get("after_exact", change.get("after"))
        lines.append(f"- {change.get('sku_name') or '整单'}：{labels.get(change['field'], '其他变化')}，{_comparison_display(old, change['field'])} → {_comparison_display(new, change['field'])}")
    lines.extend(scope_notes[1:])
    if page * 5 < len(changes):
        lines.append("还有差异，可继续查下一页。")
    lines.append(f"\n[打开报价单](/quotes/{quote.id})")
    return {"quote_id": quote.id, "total_changes": len(changes), "page": page, "scope_notes": scope_notes, "reply": "\n".join(lines)}


@tool(
    "explain_quote_blocker",
    "只读检查报价为何不能标记已发送、导出正式PDF、作废或转订单，复用实际操作校验。仅支持 mark_sent、pdf、void、convert；不支持提交审批或邮件投递诊断。",
    {"type": "object", "properties": {
        "quote_id": {"type": "integer"}, "quote_no": {"type": "string"},
        "version_no": {"type": "integer"},
        "operation": {"type": "string", "enum": ["mark_sent", "pdf", "void", "convert"]},
    }, "required": ["operation"]}, "L1", permissions=("quote:view",),
)
async def explain_quote_blocker(ctx: ToolContext, operation: str, quote_id: int | None = None,
                                quote_no: str | None = None, version_no: int | None = None) -> dict:
    from app.modules.quote import lifecycle, service

    unsupported = unsupported_quote_diagnostic_reply(ctx.request_text)
    if unsupported:
        return {"unsupported": True, "reply": unsupported}
    requested_operation = quote_diagnostic_operation(ctx.request_text)
    if requested_operation and requested_operation != operation:
        return {"unsupported": True, "reply": "本次检查与用户所问操作不同，不能据此判断。"}
    quote = await _query_quote(ctx, quote_id, quote_no)
    if operation == "void":
        reason = None
        try:
            ensure_permission(ctx.user, "quote:manage")
            await service.ensure_quote_voidable(ctx.session, quote)
        except AppError as exc:
            reason = exc.message
        detail = reason or "可以在报价详情点「作废报价」，填写原因后确认。实际操作时系统会重新校验。"
        return {"quote_id": quote.id, "operation": operation, "reason": reason,
                "reply": f"{quote.quote_no}：{detail}\n\n[打开报价单](/quotes/{quote.id})"}
    if operation not in ("mark_sent", "pdf", "convert"):
        raise AppError(ErrorCode.PARAM_ERROR, "目前只支持检查标记已发送、正式PDF导出、作废报价和转订单", 422)
    version_id = quote.current_version_id
    if version_no is not None:
        version_id = (await ctx.session.execute(select(QuoteVersion.id).where(
            QuoteVersion.quote_id == quote.id, QuoteVersion.version_no == version_no,
        ))).scalar_one_or_none()
    if version_id is None:
        raise AppError(ErrorCode.NOT_FOUND, "报价版本不存在", 404)
    version = await service.get_visible_version(ctx.session, ctx.user, version_id)
    reason = None
    if operation == "mark_sent" and "admin" not in ctx.user.roles and not ctx.user.has("quote:manage"):
        reason = "当前账号没有管理报价的权限，无法标记已发送。"
    elif operation == "mark_sent" and version.sent_at is not None:
        return {"quote_id": quote.id, "version_id": version.id, "operation": operation,
                "status": "already_sent", "reason": None,
                "reply": f"{quote.quote_no} V{version.version_no} 已登记发送；普通重试不会重复登记，这不是操作失败。若是实际再次发送，请在单据中确认新的发送操作。\n\n[打开报价单](/quotes/{quote.id}?version={version.id})"}
    else:
        try:
            if operation == "mark_sent":
                await lifecycle.ensure_version_sendable(ctx.session, quote=quote, version=version)
            elif operation == "convert":
                from app.modules.order.service import check_quote_conversion

                ensure_permission(ctx.user, "order:manage")
                await check_quote_conversion(ctx.session, quote=quote, version=version, user=ctx.user)
            else:
                await service.ensure_version_pdf_exportable(ctx.session, version)
        except AppError as exc:
            reason = exc.message
    success = (
        "报价的转单前置检查通过。可在当前版本点「转销售订单」填写资料；提交时会再次校验。"
        if operation == "convert"
        else "当前业务前置检查未发现阻碍。实际操作仍会重新校验；文件生成、网络等运行故障不在本次检查范围。"
    )
    reply = f"{quote.quote_no} V{version.version_no}：{reason or success}"
    if reason:
        reply += "\n这是当前首先遇到的提示，处理后可能还需满足后续条件。"
    reply += f"\n\n[打开报价单](/quotes/{quote.id}?version={version.id})"
    return {"quote_id": quote.id, "version_id": version.id, "operation": operation, "reason": reason, "reply": reply}


@tool(
    "explain_shipment_blocker",
    "只读检查指定订单的登记发货入口和批次状态，不登记发货，也不验证尚未填写的日期、实际发货数量或运费。",
    {"type": "object", "properties": {
        "order_id": {"type": "integer"},
        "order_no": {"type": "string"},
        "batch_no": {"type": "integer"},
    }},
    "L1", permissions=("order:view",),
)
async def explain_shipment_blocker(
    ctx: ToolContext, order_id: int | None = None, order_no: str | None = None,
    batch_no: int | None = None,
) -> dict:
    from app.modules.order.model import OrderShipmentBatch
    from app.modules.order import service as orders

    ensure_tool_permission(TOOLS["explain_shipment_blocker"], ctx.user)
    if (order_id is None) == (order_no is None):
        raise AppError(ErrorCode.PARAM_ERROR, "请提供一笔订单的完整单号", 422)
    if order_no is not None:
        order_id = (await ctx.session.execute(
            select(SalesOrder.id).where(SalesOrder.order_no == order_no.strip())
        )).scalar_one_or_none()
    order = await orders.get_visible_order(ctx.session, ctx.user, order_id) if order_id is not None else None
    if order is None:
        raise AppError(ErrorCode.NOT_FOUND, "没有找到可查看的订单，请核对完整单号", 404)

    if "admin" not in ctx.user.roles and not ctx.user.has("order:manage"):
        reason = "当前账号没有「订单管理」权限，无法登记发货。"
    elif order.status == "cancelled":
        reason = "订单已取消，不能登记发货。"
    elif batch_no is not None:
        batch = (await ctx.session.execute(select(OrderShipmentBatch).where(
            OrderShipmentBatch.order_id == order.id, OrderShipmentBatch.batch_no == batch_no,
        ))).scalar_one_or_none()
        if batch is None:
            reason = f"该订单没有第 {batch_no} 批，请在「发货批次」核对批次号。"
        else:
            try:
                orders.ensure_shipment_batch_pending(batch)
            except AppError as exc:
                reason = exc.message
            else:
                reason = f"第 {batch_no} 批仍待发，实际发出后可以点「登记发货」。提交时系统会校验填写的日期、数量和运费。"
    else:
        shipment = await orders.order_shipments(ctx.session, order)
        planned = [row["batch_no"] for row in shipment["batches"] if row["status"] == "planned"]
        if planned:
            numbers = "、".join(str(number) for number in planned[:5])
            tail = "等" if len(planned) > 5 else ""
            reason = f"第 {numbers} 批{tail}待发。在「发货批次」打开实际发出的批次，再点「登记发货」。"
        elif shipment["summary"]["all_shipped"]:
            reason = "订单明细已全部发完，当前没有待发批次。"
        else:
            reason = "当前没有待发批次。还有货要发时，请在「发货批次」先点「排发货批次」。"
    return {"order_id": order.id, "reply": f"{order.order_no}：{reason}\n\n[打开订单](/orders/{order.id})"}


def _query_page(page: int) -> None:
    if type(page) is not int or page < 1:
        raise AppError(ErrorCode.PARAM_ERROR, "页码须为正整数", 422)


def _query_date(value: str, label: str) -> date:
    try:
        return date.fromisoformat(value)
    except (ValueError, TypeError):
        raise AppError(ErrorCode.PARAM_ERROR, f"{label}请使用 YYYY-MM-DD 格式", 422) from None


def _query_time(value: datetime | str) -> str:
    moment = datetime.fromisoformat(value) if isinstance(value, str) else value
    return to_business(moment).strftime("%Y-%m-%d %H:%M（北京时间）")


@tool("list_order_progress",
      "只读分页查订单清单和系统记录的状态、约定交期；可按单号/客户关键词、状态、本人负责筛选。delivery_before按约定交期筛截止日期前尚未完成或取消的订单，不等于实际逾期未发货。具体订单详情用get_order。",
      {"type": "object", "properties": {
          "keyword": {"type": "string"}, "status": {"type": "string", "enum": list(ORDER_STATUS_LABEL)},
          "mine": {"type": "boolean"}, "delivery_before": {"type": "string"}, "page": {"type": "integer"},
      }}, "L1", permissions=("order:view",))
async def list_order_progress(ctx: ToolContext, keyword: str = "", status: str = "", mine: bool = False,
                              delivery_before: str = "", page: int = 1) -> dict:
    from app.modules.order import router

    ensure_tool_permission(TOOLS["list_order_progress"], ctx.user)
    _query_page(page)
    if status and status not in ORDER_STATUS_LABEL:
        raise AppError(ErrorCode.PARAM_ERROR, "未知订单状态", 422)
    data = (await router.list_orders(keyword=keyword, status=status or None, customer_id=None,
        opportunity_id=None, page=page, page_size=5, user=ctx.user, session=ctx.session,
        delivery_before=_query_date(delivery_before, "截止日期") if delivery_before else None, mine=mine))["data"]
    scope_notes = [f"{'本人负责' if mine else '当前可见'}的匹配订单共 {data['total']} 条，第{page}页展示 {len(data['items'])} 条。"]
    if delivery_before:
        scope_notes.append(f"筛选约定交期不晚于 {delivery_before} 且未完成/取消的订单；不据此判定实际逾期或未发货。")
    lines = list(scope_notes)
    for row in data["items"]:
        lines.append(f"- [{row['order_no']}](/orders/{row['id']})：{row['status_label']}；约定交期 {row['delivery_date'] or '未填写'}。")
    if page * 5 < data["total"]:
        lines.append("还有后续记录，可继续查下一页。")
    lines.append("\n[打开订单中心](/orders)")
    return {"total": data["total"], "page": page, "scope_notes": scope_notes, "reply": "\n".join(lines)}


@tool("get_sample_progress",
      "只读查询打样清单或指定样品编号的进度、已登记快递单号。清单可按客户/产品关键词与状态分页，默认当前版本；mine=true只看本人负责。未登记信息不代表实际未发生，不查询快递实时轨迹。",
      {"type": "object", "properties": {
          "sample_id": {"type": "integer"}, "keyword": {"type": "string"},
          "status": {"type": "string"}, "mine": {"type": "boolean"}, "page": {"type": "integer"},
      }}, "L1", permissions=("sample:view",))
async def get_sample_progress(ctx: ToolContext, sample_id: int | None = None, keyword: str = "",
                              status: str = "", mine: bool = False, page: int = 1) -> dict:
    from app.modules.sample import router
    from app.modules.sample.model import SAMPLE_STATUS_LABEL

    ensure_tool_permission(TOOLS["get_sample_progress"], ctx.user)
    _query_page(page)
    if status and status not in SAMPLE_STATUS_LABEL:
        raise AppError(ErrorCode.PARAM_ERROR, "未知打样状态", 422)
    if sample_id is not None:
        if keyword or status or mine or page != 1:
            raise AppError(ErrorCode.PARAM_ERROR, "按样品编号查详情时，请勿同时传清单筛选条件", 422)
        row = (await router.get_sample(sample_id, ctx.user, ctx.session))["data"]
        lines = [f"[打样单 {row['id']}](/samples/{row['id']})：{row['status_label']}。"]
        for key, label in (("shipped_at", "寄出"), ("signed_at", "签收"), ("reject_reason", "拒绝原因")):
            if row.get(key):
                lines.append(f"{label}：{_query_time(row[key]) if key.endswith('_at') else row[key]}")
        shipments = row.get("shipments") or []
        scope_notes = [f"打样单 {sample_id} 共登记 {len(shipments)} 条寄送记录，以下最多展示5条。",
                       "以上为系统登记信息，不是快递实时轨迹。"]
        lines.append(scope_notes[0])
        for shipment in shipments[-5:]:
            lines.append(f"- {shipment.get('carrier') or '未登记承运商'}：{shipment.get('tracking_no') or '未登记单号'}")
        lines.append(scope_notes[1])
        return {"sample_id": sample_id, "scope_notes": scope_notes, "reply": "\n".join(lines)}
    data = (await router.list_samples(keyword=keyword or None, status=status or None, customer_id=None,
        opportunity_id=None, owner_id=ctx.user.id if mine else None, include_history=False,
        include_deleted=False, ship_approval_status=None, page=page, page_size=5,
        user=ctx.user, session=ctx.session))["data"]
    scope_notes = [f"{'本人负责' if mine else '当前可见'}的匹配打样单共 {data['total']} 条，第{page}页展示 {len(data['items'])} 条；仅系统已登记进度。"]
    lines = list(scope_notes)
    for row in data["items"]:
        lines.append(f"- [打样单 {row['id']}](/samples/{row['id']})：{row.get('customer_name') or '未关联客户'}，{row['status_label']}。")
    if page * 5 < data["total"]:
        lines.append("还有后续记录，可继续查下一页。")
    lines.append("\n[打开打样中心](/samples)")
    return {"total": data["total"], "page": page, "scope_notes": scope_notes, "reply": "\n".join(lines)}


@tool("find_library_materials",
      "按标题关键词分页找培训资料和文件入口，不检索附件正文，不理解图片内容。不能根据资料标题编造文件内容。",
      {"type": "object", "properties": {"keyword": {"type": "string"}, "page": {"type": "integer"}}},
      "L1", permissions=("order:view",))
async def find_library_materials(ctx: ToolContext, keyword: str = "", page: int = 1) -> dict:
    from app.modules.library import service

    ensure_tool_permission(TOOLS["find_library_materials"], ctx.user)
    _query_page(page)
    # 在数据库筛选和分页，不加载整库文件。
    rows = await service.list_materials(ctx.session, keyword=keyword, page=page, page_size=5)
    scope_notes = [f"按资料标题查找，第{page}页找到 {len(rows)} 条；不包含附件正文搜索，未统计全部匹配数量。"]
    lines = list(scope_notes)
    for row in rows:
        lines.append(f"- {_business_link(row['title'], '/library?material='+str(row['id']))}（资料编号 {row['id']}）")
    if len(rows) == 5:
        lines.append("本页已满，可继续查下一页确认是否还有资料。")
    lines.append("\n[打开资料库查看或下载](/library)")
    return {"page": page, "scope_notes": scope_notes, "reply": "\n".join(lines)}


@tool("find_sales_cases",
      "按关键词、行业或产品线分页查销售案例，或通过case_id读取有权查看的案例。复用案例原发布状态、草稿权限和分享脱敏。返回片段时不得冒充完整案例内容；不保证语义相似匹配。",
      {"type": "object", "properties": {
          "keyword": {"type": "string"}, "industry": {"type": "string"},
          "product_line": {"type": "string"}, "page": {"type": "integer"}, "case_id": {"type": "integer"},
      }}, "L1", permissions=("quote:view",))
async def find_sales_cases(ctx: ToolContext, keyword: str = "", industry: str = "",
                           product_line: str = "", page: int = 1, case_id: int | None = None) -> dict:
    from app.modules.cases import service

    ensure_tool_permission(TOOLS["find_sales_cases"], ctx.user)
    _query_page(page)
    if case_id is not None:
        if keyword or industry or product_line or page != 1:
            raise AppError(ErrorCode.PARAM_ERROR, "案例详情与清单筛选请分开查询", 422)
        case = await service.get_case_or_404(ctx.session, case_id)
        row = await service.get_case_detail(ctx.session, case=case, user=ctx.user)
        lines = [f"{row['title']}（{row['status_label']}）。"]
        for key, label in (("background", "背景"), ("goal", "目标"), ("key_actions", "关键动作"),
                           ("objection_handling", "异议处理"), ("process", "过程"), ("result", "结果"), ("lessons", "经验")):
            value = row.get(key)
            if value:
                lines.append(f"{label}：{value[:400]}{'……（片段）' if len(value) > 400 else ''}")
        lines.append(f"\n[打开案例，查看完整内容](/cases?case={case_id})")
        return {"case_id": case_id, "scope_notes": [f"案例 {case_id} 按原权限显示，各段最多400字；完整内容请查看案例库。"], "reply": "\n\n".join(lines)}
    rows, total = await service.list_cases(ctx.session, user=ctx.user, status=None,
        industry=industry or None, product_line=product_line or None, stage=None,
        keyword=keyword or None, include_history=False, page=page, page_size=5)
    scope_notes = [f"按关键词和筛选条件找到 {total} 个可见案例，第{page}页展示 {len(rows)} 个；不是语义相似度排序。"]
    lines = list(scope_notes)
    for row in rows:
        lines.append(f"- {_business_link(row['title'], '/cases?case='+str(row['id']))}：{row['status_label']}（案例编号 {row['id']}）")
    if page * 5 < total:
        lines.append("还有后续记录，可继续查下一页。")
    lines.append("\n[打开案例库](/cases)")
    return {"total": total, "page": page, "scope_notes": scope_notes, "reply": "\n".join(lines)}


@tool("get_satisfaction_summary",
      "仅管理员可查客户评价。month格式YYYY-MM，必填；程序统计整月各业务员份数、平均分与低于70分数量，再分页列出原始反馈。low_score_only只筛低于70分明细，不改变整月统计；本页反馈不得代表全部评价。",
      {"type": "object", "properties": {
          "month": {"type": "string"}, "salesperson_id": {"type": "integer"},
          "low_score_only": {"type": "boolean"}, "page": {"type": "integer"},
      }, "required": ["month"]}, "L1", admin_only=True)
async def get_satisfaction_summary(ctx: ToolContext, month: str, salesperson_id: int | None = None,
                                   low_score_only: bool = False, page: int = 1) -> dict:
    from fastapi import Response
    from app.modules.satisfaction import router

    ensure_tool_permission(TOOLS["get_satisfaction_summary"], ctx.user)
    _query_page(page)
    if len(month) != 7:
        raise AppError(ErrorCode.PARAM_ERROR, "月份请使用 YYYY-MM 格式", 422)
    start = _query_date(month + "-01", "月份")
    data = (await router.results(Response(), start, salesperson_id=salesperson_id,
        page=page, user=ctx.user, session=ctx.session, low_score_only=low_score_only, page_size=5))["data"]
    summary = [r for r in data["summary"] if salesperson_id is None or r["salesperson_id"] == salesperson_id]
    displayed_summary = summary[(page-1)*5:page*5]
    summary_scope = f"{month} 客户评价整月数据{'（业务员指标含全部评分）' if low_score_only else ''}；业务员汇总第{page}页，本页 {len(displayed_summary)} 人，共 {len(summary)} 人。"
    detail_scope = f"匹配{'低于70分' if low_score_only else ''}评价共 {data['total']} 份，明细第{page}页，本页 {len(data['items'])} 份。"
    scope_notes = [summary_scope, detail_scope, "反馈仅展示本页原文片段，不能据此归纳全部评价的主要问题。"]
    lines = [summary_scope]
    # 汇总也分页，避免业务员数量多时把模型上下文和页面撑满。
    for row in displayed_summary:
        lines.append(f"- {row['name']}：{row['count']} 份，平均 {row['average']} 分，低于70分 {row['needs_followup']} 份。")
    lines.append(detail_scope)
    for row in data["items"]:
        answers = row.get("answers") or {}
        lines.append(f"- {answers.get('customer_name') or '未填写客户名称'}：{row['score']} 分；业务员 {row['name']}；{_query_time(row['created_at'])}。")
        for key, label in (("improvement", "改进意见"), ("suggestions", "建议")):
            value = answers.get(key) or ""
            if value:
                lines.append(f"  {label}原文片段：{value[:200]}{'……' if len(value) > 200 else ''}")
    if page * 5 < max(data["total"], len(summary)):
        lines.append("还有后续统计或评价，可继续查下一页。")
    lines.append(scope_notes[-1]+"\n\n[打开客户满意度](/analytics?view=satisfaction)")
    return {"total": data["total"], "page": page, "scope_notes": scope_notes, "reply": "\n".join(lines)}
