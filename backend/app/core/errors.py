"""统一错误码与业务异常（对齐 03-API 文档 §39）。"""

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
import logging

logger = logging.getLogger("crm.errors")


class ErrorCode:
    PARAM_ERROR = 40001
    STATUS_NOT_ALLOWED = 40002
    REQUIRED_FIELD_MISSING = 40003
    UNAUTHORIZED = 40101
    TOKEN_EXPIRED = 40102
    FORBIDDEN = 40301
    DATA_SCOPE_DENIED = 40302
    PRICE_PERMISSION_DENIED = 40303
    OA_APPROVAL_READ_AUTH_REQUIRED = 40304
    NOT_FOUND = 40401
    #: 路径对但方法不对（405）。以前这种情况会被兜底成 `NOT_FOUND`，
    #: 于是 HTTP 状态 405 与响应里的 `code` 自相矛盾（2026-10-14 审查修）。
    METHOD_NOT_ALLOWED = 40501
    DUPLICATE = 40901
    VERSION_CONFLICT = 40902
    DUPLICATE_CONVERT = 40903
    DUPLICATE_COMPANY_NAME = 40904
    PRICE_TOO_LOW = 42201
    APPROVAL_REQUIRED = 42202
    APPROVAL_PENDING = 42203
    QUOTE_VERSION_LOCKED = 42204
    # D7：低于绝对底价。与 PRICE_TOO_LOW（可审批的低价）本质区别：
    # 这个是硬拒绝，任何审批角色都不能通过，不生成审批单
    PRICE_BELOW_HARD_FLOOR = 42205
    #: 这个动作会**切换当前依据 / 覆盖金额 / 结束流程 / 登记商务事实 / 写外部系统**，
    #: 必须先经过一次明确的确认（前端弹窗里点过"确认"）才允许执行。
    #:
    #: 为什么要有这个码（审查 2026-10-10 的清单）：这些按钮以前点一下就真的执行了，
    #: 而其中「新建版本」会顺带**结束旧版待审批流程**、把报价改回草稿，且没有撤销入口。
    #: 有了这个码，前端就能把"该给用户看什么"和"点了会怎样"分开写清楚。
    CONFIRM_REQUIRED = 42206
    RATE_LIMITED = 42901
    SYSTEM_ERROR = 50001
    EXTERNAL_ERROR = 50201
    WECOM_SYNC_FAILED = 50202
    ERP_SYNC_FAILED = 50203


class AppError(Exception):
    """业务异常：抛出后由全局处理器转成统一响应结构。"""

    def __init__(self, code: int, message: str, http_status: int = status.HTTP_400_BAD_REQUEST):
        self.code = code
        self.message = message
        self.http_status = http_status
        super().__init__(message)


#: pydantic 的错误类型 → 一句**给用户看**的人话（`ctx` 里带着约束值，能填进去）。
#:
#: 为什么需要（第十二批收尾）：从前这类错误一律回「参数校验失败」，前端再把字段名
#: （英文 key）拼在后面 —— 用户看到的是「参数校验失败：quantity」。而其中两类
#: 最要命的数值问题（数字太大、小数位太多）**在加约束之前根本走不到这里**，
#: 是撞库报的 **500「服务器内部错误」**，用户完全不知道是自己填大了。
#: 加完约束之后它们变成 400，但「参数校验失败」仍等于什么都没说。
#:
#: 只登记"用户真的会碰到、且英文原文看不懂"的那些；没登记的退回 pydantic 原文
#: （英文），总比空着强。
_VALIDATION_HINTS: dict[str, str] = {
    "greater_than": "必须大于 {gt}",
    "greater_than_equal": "不能小于 {ge}",
    "less_than": "必须小于 {lt}",
    "less_than_equal": "不能大于 {le}",
    "decimal_max_digits": "这个数太大，超出系统能记的范围",
    "decimal_max_places": "小数位太多（最多保留 {decimal_places} 位小数）",
    "string_too_long": "内容太长（最多 {max_length} 个字）",
    "string_too_short": "内容太短（至少 {min_length} 个字）",
    "missing": "这一项是必填的",
    "int_parsing": "这一项要填数字",
    "decimal_parsing": "这一项要填数字",
    "float_parsing": "这一项要填数字",
    "date_parsing": "这一项要填日期",
    "datetime_parsing": "这一项要填日期时间",
    "bool_parsing": "这一项只能填「是」或「否」",
}

#: 位置前缀对使用者没意义，读的时候跳过。
_LOCATION_PREFIXES = {"body", "query", "path", "header", "cookie"}


def _field_label(field: str, model: str = "") -> str:
    """给字段名配一个中文称呼。

    复用 `patch_schema.FIELD_LABELS` —— 项目里**唯一**一张字段中文名表，
    键是「类名.字段名」。

    ## 先精确、再后缀（2026-10-09 修一个 P3 文案错）

    从前只有"以 `.字段名` 结尾"这一层模糊匹配，于是**任何一个叫 `name` 的字段**
    都会命中表里第一条 `name` 登记 —— 也就是 `ProductUpdate.name` =「产品名称」。

    实测：标签名超过 64 字符时提示写成「**产品名称**内容太长」，而接口根本没有
    产品名称这个入参，看提示的人只会更糊涂。

    现在分两层：
      1. **精确**：`loc` 的第一段就是 pydantic 的模型类名（如 `TagUpdate`），
         直接拿 `TagUpdate.name` 去查 —— 这是唯一正确的答案；
      2. **后缀兜底**：类名拿不到时（`loc` 里没有类名段的旧路径）再退回原来的
         模糊匹配，保持既有行为不变。
    """
    if not field:
        return ""
    try:
        from app.core.patch_schema import FIELD_LABELS
    except Exception:  # 拿不到就退化成英文，不影响校验本身
        return field
    if model:
        exact = FIELD_LABELS.get(f"{model}.{field}")
        if exact:
            return exact
    suffix = f".{field}"
    for key, label in FIELD_LABELS.items():
        if key.endswith(suffix):
            return label
    return field


def _humanize(error: dict) -> str | None:
    """把一条 pydantic 错误翻成「哪一项 + 怎么了」；认不出就返回 None。

    不认识的类型不硬编 —— 宁可退回原文，也不要编一句可能不对的话。
    """
    # schema 主动给出的业务提示（包括 PatchModel 的非空列提示）应直接展示。
    # 不把原始入参拼进提示，且只接受验证器产生的 ValueError。
    if error.get("type") == "value_error":
        cause = (error.get("ctx") or {}).get("error")
        if isinstance(cause, ValueError):
            return str(cause) or None
    template = _VALIDATION_HINTS.get(str(error.get("type")))
    if not template:
        return None
    ctx = error.get("ctx") or {}
    try:
        reason = template.format(**ctx)
    except (KeyError, IndexError):
        reason = template
    location = [str(part) for part in error.get("loc") or ()]
    field = next(
        (part for part in reversed(location)
         if part not in _LOCATION_PREFIXES and not part.isdigit()),
        "",
    )
    # `loc` 的第一段是 pydantic 的模型类名（如 `TagUpdate`）—— 拿它做精确查表，
    # 避免"任何叫 name 的字段都显示成产品名称"（见 `_field_label` 的说明）
    model = next(
        (part for part in location if part not in _LOCATION_PREFIXES and not part.isdigit()),
        "",
    )
    label = _field_label(field, model if model != field else "")
    return f"「{label}」{reason}" if label else reason


#: 参数校验明细里**不回显原值**的字段名片段。Pydantic v2 的 `input` 会把用户
#: 刚提交的原值带回来；密码/密钥被原样塞进 400 响应，会进前端提示、浏览器控制台、
#: 截图和日志。B12-02：登录密码超长时曾把明文密码回显在错误明细里。
_SENSITIVE_INPUT_FIELDS = (
    "password", "passwd", "secret", "token", "api_key", "apikey", "private_key",
)


def _validation_detail_input(error: dict) -> str | None:
    """校验失败的原始输入：普通字段照旧回显（方便定位），敏感字段返回 None。"""
    location = error.get("loc") or ()
    field = str(location[-1]).lower() if location else ""
    if any(name in field for name in _SENSITIVE_INPUT_FIELDS):
        return None
    value = error.get("input")
    return None if value is None else str(value)


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def _app_error(_: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.http_status,
            content={"code": exc.code, "message": exc.message, "data": None},
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        """参数校验失败。

        **注意 `exc.errors()` 不能直接塞进 JSONResponse**：Pydantic v2 会把原始
        输入放在每个错误的 `input` 字段里，如果那个输入是 `Decimal` / `date` /
        自定义类型，`json.dumps` 会抛 `TypeError` —— 异常处理器自己抛异常，
        结果是 **500 而不是 400**。

        实测：`{"rate": 0}` 打到带 `Field(gt=0)` 的接口会 500。
        任何带数值约束的入参（负数量、0 价格、超范围比率…）校验失败都会中招。

        所以这里统一把错误明细转成"一定能序列化"的结构：
        input 用 str() 呈现，够定位问题，也不会再炸。

        `message` 另外做一件事：**认得出的错误类型翻成一句人话**（见
        `_VALIDATION_HINTS`），例如数量填了 1e17 会得到
        「「数量」这个数太大，超出系统能记的范围」，而不是笼统的「参数校验失败」。
        认不出的类型保持原样，前端会把字段名拼在后面 —— 旧行为不变。
        """
        details = [
            {
                "type": error.get("type"),
                "loc": [str(part) for part in error.get("loc", ())],
                "msg": error.get("msg"),
                "hint": _humanize(error),
                "input": _validation_detail_input(error),
            }
            for error in exc.errors()
        ]
        first_hint = next((item["hint"] for item in details if item["hint"]), None)
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={
                "code": ErrorCode.PARAM_ERROR,
                "message": first_hint or "参数校验失败",
                "data": details,
            },
        )

    @app.exception_handler(Exception)
    async def _unhandled_error(request: Request, exc: Exception) -> JSONResponse:
        """未捕获异常的兜底：统一信封 + 完整堆栈进日志。

        此前模型调用失败这类裸异常会走 Starlette 默认 500 纯文本，
        前端只能显示"网络异常"，排查没有 code 可查。
        """
        logger.exception("未处理异常：%s %s", request.method, request.url.path)
        return JSONResponse(
            status_code=500,
            content={
                "code": ErrorCode.SYSTEM_ERROR,
                "message": "服务器内部错误，请稍后重试或联系管理员",
                "data": None,
            },
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        # ⚠️ 必须**逐个状态码**映射（2026-10-14 审查修）。原来是
        # `401 → UNAUTHORIZED，否则 → NOT_FOUND` 的两分支 + 403/5xx 两个特例 ——
        # 于是 405（方法不允许）、429（限流）这些都会被贴上 `40401 资源不存在`：
        # **HTTP 状态说 405、响应体里的 code 说"不存在"**，前端按 code 分支就会走错路
        # （比如把"这个接口不支持 POST"当成"数据被删了"）。
        # 实测（真实 app）：`PUT /api/v1/customers` → 405 + `code: 40401`。
        code = {
            401: ErrorCode.UNAUTHORIZED,
            403: ErrorCode.FORBIDDEN,
            404: ErrorCode.NOT_FOUND,
            405: ErrorCode.METHOD_NOT_ALLOWED,
            429: ErrorCode.RATE_LIMITED,
        }.get(exc.status_code)
        if code is None:
            code = ErrorCode.SYSTEM_ERROR if exc.status_code >= 500 else ErrorCode.PARAM_ERROR
        # 404/405 是路由级的，Starlette 给的 detail 是英文（"Not Found" /
        # "Method Not Allowed"）—— 直接透出去会让用户看到英文。业务侧自己的
        # AppError 不受影响（它走另一个 handler，message 一直是中文）。
        message = str(exc.detail)
        if exc.status_code == 404 and message.strip().lower() == "not found":
            message = "接口或数据不存在"
        elif exc.status_code == 405 and message.strip().lower() == "method not allowed":
            message = "这个地址不支持该请求方法"
        return JSONResponse(
            status_code=exc.status_code,
            content={"code": code, "message": message, "data": None},
        )
