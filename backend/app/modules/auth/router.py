"""Auth：登录 / 登出 / 当前用户 / 我的权限（对齐 03-API §2）。"""

import hashlib
import hmac
import logging
import re
import time
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import write_audit
from app.core.config import settings
from app.modules.oa.delegated_read import pin_local_binding
from app.core.database import get_db
from app.core.deps import (
    CurrentUser, bearer_scheme, client_ip, get_current_user, get_current_user_for_logout,
)
from app.core.errors import AppError, ErrorCode
from app.core import rate_limit
from app.core.response import ok
from app.core.security import (
    decode_access_token_allow_expired,
    verify_password,
)
from app.modules.auth.schema import DingTalkExchange, LoginRequest, OaTicketExchange, WeComSsoCallback, PersonalAccountUpdate
from app.modules.auth.session import (
    REASON_LOGOUT,
    SID_CLAIM,
    issue_session_token,
    load_active_session,
    open_session,
    revoke_session,
)
from app.modules.dingtalk import service as dingtalk_service
from app.modules.dingtalk.client import DingTalkDisabled, DingTalkError
from app.modules.user import service as user_service
from app.modules.user.model import Department, User

router = APIRouter(prefix="/auth", tags=["Auth"])

logger = logging.getLogger(__name__)


def _require_legacy_login_available():
    if settings.requires_oa_login:
        raise AppError(ErrorCode.FORBIDDEN, "请使用天初 OA 统一登录", 403)


@router.post("/login")
async def login(
    payload: LoginRequest,
    request: Request,
    session: AsyncSession = Depends(get_db),
):
    _require_legacy_login_available()
    # 防爆破：同一（用户名+IP）在窗口内连续失败到上限直接拒绝，
    # 不再执行 bcrypt 校验（既防猜密码，也防拿登录接口耗 CPU）
    throttle_key = f"{payload.username.lower()}|{client_ip(request) or 'unknown'}"
    locked = rate_limit.remaining_lock_seconds(
        throttle_key,
        max_attempts=settings.login_max_attempts,
        window_minutes=settings.login_lockout_window_minutes,
    )
    if locked:
        raise AppError(
            ErrorCode.RATE_LIMITED,
            f"登录失败次数过多，请 {max(1, locked // 60 + 1)} 分钟后再试",
            429,
        )

    # 登录必须与「改密码 / 重置密码」互斥到**同一把账号锁**上（第十批 10.12 复审）。
    #
    # 只在改密码时"作废该账号已有会话"是挡不住的：一次登录可能**正在途中** ——
    # 密码已经校验通过、会话还没写进去。那一刻作废，扫不到这条还没诞生的会话，
    # 它随后照样落库、照样能访问接口（复审复现的正是这一条）。
    # 所以两件事要抢同一把锁：抢到的先跑完，另一个才轮到。
    #
    # ⚠️ 锁必须**在读密码之前**拿，并且 `populate_existing` 让这次读覆盖内存里的旧值：
    # 否则校验用的是加锁前读到的旧哈希，"改密码先完成"那个顺序照样让旧密码进来。
    # 这把锁一直持有到本函数末尾那次 `commit` —— 中间不提交。
    stmt = (
        select(User)
        .where(User.username == payload.username)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    user = (await session.execute(stmt)).scalar_one_or_none()
    if user is None or not verify_password(payload.password, user.password_hash):
        locked_after = rate_limit.register_failure(
            throttle_key,
            max_attempts=settings.login_max_attempts,
            window_minutes=settings.login_lockout_window_minutes,
        )
        if locked_after:
            raise AppError(
                ErrorCode.RATE_LIMITED,
                f"登录失败次数过多，账号已临时锁定，请 {max(1, locked_after // 60 + 1)} 分钟后再试",
                429,
            )
        raise AppError(ErrorCode.PARAM_ERROR, "用户名或密码错误")
    if user.status != "active":
        raise AppError(ErrorCode.FORBIDDEN, "账号已停用", 403)

    rate_limit.reset(throttle_key)

    # 每次登录开一个**服务端会话**，令牌里带上它的标识（第十批 10.12）。
    # 与审计同一次提交：不会出现"审计有登录、会话表却没有"的半成品。
    login_session = await open_session(session, user.id)
    await pin_local_binding(login_session, "password", verified=(
        not user.initial_password_pending and payload.password != dingtalk_service.SIGNUP_INITIAL_PASSWORD
    ))
    token = issue_session_token(login_session, user.name)
    await write_audit(
        session,
        operator_id=user.id,
        action="login",
        business_type="user",
        business_id=user.id,
        ip=client_ip(request),
    )
    await session.commit()

    # ⚠️ 先把要返回给前端的标量**取出来**（C5-05，2026-10-10 修）。
    #
    # 为什么必须在这里取：下面那段附加扫描失败时会 `session.rollback()`，
    # 而回滚会让 ORM 实例的**所有属性过期**。过期之后同步读 `user.name`
    # 会触发一次懒加载 —— 在同步上下文里就是
    # `MissingGreenlet: greenlet_spawn has not been called`。
    # 实测症状：月结扫描一抛异常 → 登录代码回滚 → `_user_brief(user)` 炸 → **登录返回 500**。
    # 一个"附加提醒"把"能不能登录"打挂了，与那段 try 注释里写的取舍正好相反。
    # 取值放在 commit 之后（`user.id` 在 commit 时也会过期，只是同一个 session 里
    # 属性还留着上次加载的值；显式取出来才是确定的）。
    user_brief = _user_brief(user)

    # 月结协议到期提醒（口径已确认 2026-10-05）：**扫描挂在登录上**。
    # 原本它只挂在每日自动任务里，而 `SCHEDULER_ENABLED` 按约定一直关着（多实例安全），
    # 于是这条提醒永远不触发、需求等于没做。登录时只扫**这个人自己名下**的协议，
    # 顺带建待办 + 站内通知（去重靠 source_key，同一协议同一到期周期只会建一次）。
    # 两处刻意的取舍：
    # ① 放在 commit **之后**、且整段包在 try 里 —— 提醒是附加动作，
    #    它出任何问题都不能影响"人能不能登录"；
    # ② 异常只记日志不回抛（登录已经成功提交了）。
    try:
        from app.modules.contract import service as contract_service

        if await contract_service.notify_expiring_monthly(session, owner_id=user.id):
            await session.commit()
    except Exception:
        await session.rollback()
        logger.exception("登录时的月结到期扫描失败（不影响登录）")

    # 用上面取好的标量，**不再碰 user 对象**：它可能已被回滚整片过期。
    return ok({"access_token": token, "token_type": "Bearer", "user": user_brief})


@router.post("/oa/exchange")
async def oa_exchange(
    payload: OaTicketExchange,
    request: Request,
    session: AsyncSession = Depends(get_db),
):
    """OA 软件内嵌 CRM 时，用 OA 签发的一次性票据换取 CRM 登录凭证。"""
    from app.modules.oa import client as oa_client

    if settings.requires_oa_login or settings.identity_platform_bindings_enabled:
        raise AppError(ErrorCode.UNAUTHORIZED, "请从天初 OA 统一登录重新进入 CRM", 401)
    try:
        identity = await oa_client.exchange_sso_ticket(payload.ticket)
    except oa_client.OaNotConfigured as exc:
        raise AppError(ErrorCode.EXTERNAL_ERROR, "天初 OA 对接尚未配置", 503) from exc
    except oa_client.OaUnknownOutcome as exc:
        raise AppError(ErrorCode.EXTERNAL_ERROR, "天初 OA 暂未响应，请稍后重试", 502) from exc
    except oa_client.OaError as exc:
        if exc.code in {"crm_dingtalk_binding_required", "crm_dingtalk_binding_changed", "crm_employee_unavailable"}:
            raise AppError(ErrorCode.FORBIDDEN, exc.message, 403) from exc
        raise AppError(ErrorCode.UNAUTHORIZED, "天初 OA 登录票据无效或已过期，请重新打开", 401) from exc

    profile = identity.get("profile")
    grant_id = None
    if profile:
        try:
            grant_id = UUID(str(identity["grant_id"]))
            crm_user_id = int(identity["crm_user_id"])
            dingtalk_userid = str(identity["dingtalk_user_id"])
        except (KeyError, TypeError, ValueError) as exc:
            raise AppError(ErrorCode.UNAUTHORIZED, "天初 OA 登录票据无效", 401) from exc
        await _oa_active_member(dingtalk_userid)
        users = (await session.scalars(
            select(User).where(User.dingtalk_userid == dingtalk_userid).order_by(User.id)
            .with_for_update().execution_options(populate_existing=True)
        )).all()
        if len(users) != 1 or users[0].id != crm_user_id:
            raise AppError(ErrorCode.FORBIDDEN, "CRM 钉钉账号关联已变更，请联系管理员", 403)
        user = users[0]
    else:
        oa_user_id = str(identity.get("oa_user_id") or "")
        if not oa_user_id:
            raise AppError(ErrorCode.UNAUTHORIZED, "天初 OA 登录票据无效", 401)
        user = (await session.execute(select(User).where(User.oa_user_id == oa_user_id))).scalar_one_or_none()
        if user is None:
            raise AppError(ErrorCode.FORBIDDEN, "当前天初 OA 人员还没有绑定 CRM 账号", 403)
    if user.status != "active":
        raise AppError(ErrorCode.FORBIDDEN, "账号已停用", 403)

    login_session = await open_session(session, user.id, oa_grant_id=grant_id)
    token = issue_session_token(login_session, user.name)
    await write_audit(
        session,
        operator_id=user.id,
        action="login",
        business_type="user",
        business_id=user.id,
        after={"via": "oa_sso"},
        ip=client_ip(request),
    )
    await session.commit()
    result = {"access_token": token, "token_type": "Bearer", "user": _user_brief(user)}
    if profile:
        result["oa_profile"] = profile
    return ok(result)


def _verify_oa_directory_signature(request: Request, purpose: str) -> None:
    timestamp = request.headers.get("X-CRM-Timestamp", "")
    supplied = request.headers.get("X-CRM-Signature", "")
    secret = settings.oa_integration_secret
    if (not secret or not timestamp.isascii() or not timestamp.isdigit()
            or len(timestamp) > 12 or abs(time.time() - int(timestamp)) > 90):
        raise AppError(ErrorCode.UNAUTHORIZED, "人员目录认证失败", 401)
    expected = hmac.new(secret.encode(), f"{purpose}\n{timestamp}".encode(), hashlib.sha256).hexdigest()
    if not supplied.isascii() or not hmac.compare_digest(expected, supplied):
        raise AppError(ErrorCode.UNAUTHORIZED, "人员目录认证失败", 401)


@router.get("/oa/members")
async def oa_members(request: Request, session: AsyncSession = Depends(get_db)):
    _verify_oa_directory_signature(request, "oa-crm-members-v1")
    if settings.identity_platform_bindings_enabled:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "请使用天初 OA 身份平台的 CRM 账号目录", 410)
    unique = select(User.dingtalk_userid).where(
        User.dingtalk_userid.is_not(None), User.dingtalk_userid != "",
    ).group_by(User.dingtalk_userid).having(func.count(User.id) == 1)
    users = (await session.scalars(select(User).where(
        User.status == "active", User.dingtalk_userid.in_(unique),
    ).order_by(User.id))).all()
    result = ok({"members": [
        {"crm_user_id": user.id, "dingtalk_user_id": user.dingtalk_userid,
         "name": user.name, "username": user.username}
        for user in users
    ]})
    return result


@router.get("/oa/identity-accounts")
async def oa_identity_accounts(request: Request, response: Response, session: AsyncSession = Depends(get_db)):
    _verify_oa_directory_signature(request, "oa-crm-identity-accounts-v1")
    # CRM is a single-enterprise instance and the service credential is scoped to that instance.
    rows = (await session.execute(
        select(User.id, User.name, User.username, Department.name.label("department"), User.status)
        .outerjoin(Department, Department.id == User.department_id)
        .order_by(User.id)
    )).all()
    accounts = [
        {
            "id": str(row.id), "name": row.name, "username": row.username, "department": row.department or "",
            "active": row.status == "active",
        }
        for row in rows
    ]
    response.headers["Cache-Control"] = "no-store"
    return ok({"accounts": accounts})


async def _oa_active_member(userid: str) -> None:
    try:
        details = await dingtalk_service.get_client().get_login_contact_user(userid)
    except DingTalkDisabled as exc:
        raise AppError(ErrorCode.EXTERNAL_ERROR, "CRM 的钉钉授权未启用，请联系管理员", 503) from exc
    except DingTalkError as exc:
        raise AppError(ErrorCode.FORBIDDEN, "无法确认 CRM 钉钉企业成员资格，请联系管理员或稍后重试", 403) from exc
    if str(details.get("userid") or "") != userid or details.get("active") is not True:
        raise AppError(ErrorCode.FORBIDDEN, "钉钉成员已停用或不属于 CRM 授权企业", 403)


@router.post("/refresh")
async def refresh(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    session: AsyncSession = Depends(get_db),
):
    """用即将过期（或刚过期）的 token 换一个新 token（03-API §2）。

    刷新须在凭据的续期宽限内，且整个会话尚未达到最长有效期。

    用户必须仍然 active：停用后即使拿着有效 token 也不能续期，
    否则"停用账号"会被一个后台页面无限续命。

    会话必须仍然有效（第十批 10.12）：**与普通鉴权用同一个判断**
    （`load_active_session`）。登出过、或改过密码的令牌，
    既不能访问接口，也不能拿来换新令牌 —— 否则"失效"只挡得住一半的路。

    续期保留同一会话，替换当前凭据。并发续期串行处理，旧凭据只能成功换一次。
    """
    if credentials is None or not credentials.credentials:
        raise AppError(ErrorCode.UNAUTHORIZED, "未登录", 401)

    payload = decode_access_token_allow_expired(
        credentials.credentials, grace_minutes=settings.refresh_grace_minutes
    )
    try:
        user_id = int(payload.get("sub", ""))
    except (TypeError, ValueError) as exc:
        raise AppError(ErrorCode.UNAUTHORIZED, "登录状态无效", 401) from exc

    user = await session.get(User, user_id)
    if user is None or user.status != "active":
        raise AppError(ErrorCode.UNAUTHORIZED, "账号不存在或已停用", 401)

    login_session = await load_active_session(
        session, payload.get(SID_CLAIM), user_id, token_id=payload.get("jti"), for_refresh=True,
    )
    token = issue_session_token(login_session, user.name)
    await write_audit(
        session,
        operator_id=user.id,
        action="refresh",
        business_type="auth",
        business_id=user.id,
        after={"username": user.username},
        ip=client_ip(request),
    )
    await session.commit()
    return ok(
        {"access_token": token, "token_type": "Bearer", "user": _user_brief(user)},
        "登录已续期",
    )


@router.post("/sso/wecom/callback")
async def wecom_sso_callback(payload: WeComSsoCallback, request: Request):
    """企微网页授权登录回调（03-API §2）：**通道关闭，一律不签发令牌**。

    ## 为什么关掉

    企微 SSO 里唯一可信的身份来源是**服务端**：后端拿一次性授权 code +
    corpsecret 调 `getuserinfo` 换 userid，或校验企业桥接的服务端签名 / 受众 /
    有效期 / 一次性断言。此前本接口信任请求体里自报的 `wecom_userid`，只拿它查一次
    本地用户就发 token、`state` 也只记进审计不校验 —— 任何知道同事企微工号的人都能
    换到该同事的 token，而且会留下一条 action='sso_login' 的**成功**审计，事后与真实
    登录无法区分。错误授权不能作为取舍接受，所以在企业凭据与服务端换取链路到位前，
    这里直接关闭这条通道（账号密码登录不受影响）。

    ## 关闭期间的行为

    明确报错，不静默失败、也不返回"登录成功但用户是空的"：拒绝理由按
    "凭据未配置 / 服务端换取能力未配置"区分，看到报错的人能直接判断缺什么、找谁配。
    接通后本接口只接受企微 OAuth 的入参（一次性 code + 一次性 state），
    且 state 必须一次性消费（防重放）后才允许签发。
    """
    if not settings.wecom_contact_ready:
        reason = "企微应用凭据未配置（缺 WECOM_CORP_ID / WECOM_CONTACT_SECRET）"
    else:
        # 凭据齐全也只够"调得动企微接口"：本服务里并没有拿 code 换 userid 的实现，
        # 也没有企业桥接的可验签密钥。此时若放行，等于又回到"自报身份即认证"。
        reason = (
            "服务端用授权 code 换取 userid（或校验企业桥接签名/受众/有效期/一次性断言）"
            "的能力未配置"
        )
    detail = (
        f"企微 SSO 未接通，本接口不签发令牌：{reason}。"
        "登录身份必须由服务端从企微取得，请求体里自报的 wecom_userid 不是凭证，一律不接受。"
        "请改用账号密码登录，或在服务端换取链路接通后重试。"
    )
    if not (payload.code and payload.state):
        # 入参形状单独提示：顺手带上 code 的调用方通常是按老前端（只报 userid）写的，
        # 让他一眼看出"不是我不认这个 code，而是整条链路还没接"。
        detail += "（本次请求未携带企微一次性 code/state）"
    logger.warning("企微 SSO 登录被拒绝（%s）：ip=%s", reason, client_ip(request))
    raise AppError(ErrorCode.EXTERNAL_ERROR, detail, 503)


# ---- 钉钉扫码登录 ---------------------------------------------------------
#
# 三条纪律（照上面 `wecom_sso_callback` 的教训，但这次是**真的接通**）：
#
# ① **身份只能服务端换**：授权码 → 用户级令牌 → unionId → userid，全程由后端完成。
#    前端给什么（包括自报的 unionid / userid）一律不认 —— 那是企微 SSO 被关死的
#    原因，不能在钉钉这边重犯。
# ② **拒绝理由分开报**："没绑定" / "不在通讯录" / "钉钉那边出错" 是三件事，
#    混成一句"登录失败"会让人无从下手。
# ③ **令牌不进 URL**：回调是浏览器重定向，所以只落一次性 ticket，前端再 POST 换走。


def _external_base(request: Request) -> str:
    """拼出「外网看到的这个站」的基址。

    nginx 会把 `Host` 与 `X-Forwarded-Proto` 传下来，所以这里得到的是
    `https://crm.mandla.cn`，而不是 `http://127.0.0.1:8010`。

    ⚠️ 它会进 redirect_uri，而**钉钉只认登记过的域名** ——
    所以即便 Host 被伪造，也换不来一个能用的回调地址。
    """
    host = request.headers.get("host") or request.url.netloc
    forwarded_proto = (request.headers.get("x-forwarded-proto") or "").split(",", 1)[0].strip().lower()
    # 只接受浏览器可用的 HTTP 方案；直接把请求头拼进重定向地址会让异常代理头
    # 生成 `javascript:` 等危险 Location。Host 的部署白名单仍由反向代理负责。
    proto = forwarded_proto if forwarded_proto in {"http", "https"} else request.url.scheme
    if proto not in {"http", "https"}:
        proto = "http"
    return f"{proto}://{host}"


def _dingtalk_redirect_uri(request: Request) -> str:
    return f"{_external_base(request)}{settings.api_prefix}/auth/dingtalk/callback"


#: 回调失败时回给前端的说明。`resolve_login_user` 给的是 `LOGIN_REASON_LABEL`
#: 里的键，这里只补"流程本身"的三种情况 —— 两边合成一张表，前端不用再维护一份。
_CALLBACK_FLOW_ERROR: dict[str, str] = {
    "state": "这次登录凭据已失效（页面停留过久或重复提交），请重新扫码",
    "disabled_gate": "钉钉扫码登录的闸关着，暂不可用，请联系管理员",
    "external": "和钉钉通讯时出错了，请稍后重试或改用账号密码登录",
    "oa_required": "请使用天初 OA 统一登录",
}


@router.get("/dingtalk/authorize")
async def dingtalk_authorize(request: Request, response: Response):
    """扫码登录第一步：拿到钉钉授权地址（前端负责跳过去）。

    **这里不签发任何东西**，只生成一个一次性 state 并回一个 URL。
    未就绪时**当场报错**，而不是给个跳过去必然失败的地址 ——
    "扫完码才说不行"最费人时间。

    state 必须绑定"发起登录的这台浏览器"（B11-01）：这里下发一个 HttpOnly
    cookie，回调时两值必须对得上。只校验 state 存在过，挡不住攻击者拿自己的
    合法 state 诱导受害者回调、把受害者登进攻击者账号。
    """
    _require_legacy_login_available()
    if not settings.dingtalk_login_ready:
        reason = (
            "登录闸关着（DINGTALK_LOGIN_OFF=1）"
            if (settings.dingtalk_app_key and settings.dingtalk_app_secret)
            else "钉钉应用凭据未配置（缺 DINGTALK_APP_KEY / DINGTALK_APP_SECRET）"
        )
        raise AppError(
            ErrorCode.EXTERNAL_ERROR,
            f"钉钉扫码登录暂不可用：{reason}。请改用账号密码登录，或联系管理员开通。",
            503,
        )
    browser_token = dingtalk_service.ensure_login_browser_token(
        request.cookies.get(dingtalk_service.LOGIN_STATE_COOKIE_NAME)
    )
    state = dingtalk_service.issue_login_state(browser_token)
    url = dingtalk_service.get_client().build_login_url(
        redirect_uri=_dingtalk_redirect_uri(request), state=state
    )
    # HttpOnly：JS 读不到；SameSite=Lax：钉钉回调是跨站顶层跳转，Strict 会丢 cookie；
    # Path 只覆盖登录路由，别的接口收不到这个绑定值。HTTPS 下加 Secure。
    secure_cookie = _external_base(request).startswith("https://")
    response.set_cookie(
        key=dingtalk_service.LOGIN_STATE_COOKIE_NAME,
        value=browser_token,
        max_age=dingtalk_service.LOGIN_STATE_TTL_SECONDS,
        path=dingtalk_service.LOGIN_STATE_COOKIE_PATH,
        httponly=True,
        samesite="lax",
        secure=secure_cookie,
    )
    # state 和浏览器绑定值是这次登录的临时凭据，不能被代理或浏览器缓存复用。
    response.headers["Cache-Control"] = "no-store"
    return ok({"authorize_url": url})


_OA_BIND_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}\Z")
_OA_BIND_PREFIX = "oa-bind."


@router.get("/dingtalk/oa-authorize")
async def dingtalk_oa_authorize(request: Request, oa_bind: str = ""):
    if settings.identity_platform_bindings_enabled:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "请从天初 OA 统一登录进入 CRM", 410)
    if not _OA_BIND_TOKEN.fullmatch(oa_bind):
        return RedirectResponse(f"{settings.api_prefix}/auth/dingtalk/oa-done", status_code=303)
    from app.modules.oa import client as oa_client

    if not settings.dingtalk_login_ready:
        await oa_client.finish_dingtalk_binding(oa_bind, error="CRM 钉钉授权未启用，请联系管理员")
        return RedirectResponse(f"{settings.api_prefix}/auth/dingtalk/oa-done", status_code=303)
    browser = dingtalk_service.ensure_login_browser_token(request.cookies.get(dingtalk_service.LOGIN_STATE_COOKIE_NAME))
    nonce = dingtalk_service.issue_login_state(f"{browser}:{oa_bind}")
    state = f"{_OA_BIND_PREFIX}{oa_bind}.{nonce}"
    url = dingtalk_service.get_client().build_login_url(redirect_uri=_dingtalk_redirect_uri(request), state=state)
    response = RedirectResponse(url, status_code=303, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
    response.set_cookie(
        dingtalk_service.LOGIN_STATE_COOKIE_NAME, browser, secure=True, httponly=True, samesite="lax",
        path=dingtalk_service.LOGIN_STATE_COOKIE_PATH, max_age=dingtalk_service.LOGIN_STATE_TTL_SECONDS,
    )
    return response


@router.get("/dingtalk/oa-done")
async def dingtalk_oa_done():
    return HTMLResponse(
        '<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>OA 客户管理</title>'
        '<main><h1>请返回天初 OA</h1><p>授权或退出结果见 OA 客户管理。可关闭本页。</p></main></html>',
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


async def _oa_dingtalk_callback(state: str, browser: str | None, code: str | None, session: AsyncSession):
    from app.modules.oa import client as oa_client

    finish = RedirectResponse(f"{settings.api_prefix}/auth/dingtalk/oa-done", status_code=303,
                              headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
    if settings.requires_oa_login or settings.identity_platform_bindings_enabled:
        return finish
    attempt, separator, nonce = state.removeprefix(_OA_BIND_PREFIX).partition(".")
    if not browser or not separator or not _OA_BIND_TOKEN.fullmatch(attempt) or not (
        dingtalk_service.consume_login_state(nonce, f"{browser}:{attempt}")
    ):
        return finish
    if not code:
        result = {"error": "钉钉授权未完成，请从 OA 重新进入客户管理"}
    else:
        try:
            user, reason = await dingtalk_service.resolve_login_user(
                session, code=code, oa_binding_attempt=attempt,
            )
            if user is None:
                result = {"error": dingtalk_service.LOGIN_REASON_LABEL.get(reason, "CRM 钉钉账号不可用")}
            else:
                result = {"crm_user_id": user.id, "dingtalk_user_id": user.dingtalk_userid, "name": user.name}
                # Commit the account before OA can persist a link or exchange a login ticket.
                await session.commit()
        except (DingTalkDisabled, DingTalkError):
            result = {"error": "无法确认 CRM 钉钉企业成员资格，请联系管理员或稍后重试"}
        except oa_client.OaError as exc:
            result = {"error": exc.message[:250]}
        except SQLAlchemyError:
            await session.rollback()
            logger.exception("OA CRM 钉钉账号未能保存")
            result = {"error": "暂时无法保存 CRM 账号，请返回天初 OA 重试"}
    try:
        await oa_client.finish_dingtalk_binding(attempt, **result)
    except oa_client.OaError:
        logger.warning("OA CRM 钉钉授权结果未送达")
        return HTMLResponse("暂时无法完成授权，请返回天初 OA 重试。", status_code=503,
                            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
    return finish


@router.get("/dingtalk/callback")
async def dingtalk_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    authCode: str | None = None,
    session: AsyncSession = Depends(get_db),
):
    """扫码登录第二步：钉钉把用户送回来，这里换身份、签发令牌。

    这是**浏览器重定向**进来的（GET），所以只能 302 回前端、不能返回 JSON。
    成功时把令牌装进一次性 ticket 交给前端（60 秒内不来换即作废）。
    """
    target = f"{_external_base(request)}/login"

    def back(reason: str) -> RedirectResponse:
        text = _CALLBACK_FLOW_ERROR.get(reason) or dingtalk_service.LOGIN_REASON_LABEL.get(
            reason, "登录失败，请重试"
        )
        return RedirectResponse(f"{target}?dingtalk_error={quote(text)}", status_code=303)

    # state 一次性消费 + 浏览器绑定：没有 cookie、用过、过期、或不是发起这个
    # state 的那台浏览器，一律当成"不是我们发起的这次登录"。
    browser_token = request.cookies.get(dingtalk_service.LOGIN_STATE_COOKIE_NAME)
    if state and state.startswith(_OA_BIND_PREFIX):
        return await _oa_dingtalk_callback(state, browser_token, authCode or code, session)
    if settings.requires_oa_login:
        return back("oa_required")
    if not dingtalk_service.consume_login_state(state, browser_token):
        return back("state")

    try:
        user, reason = await dingtalk_service.resolve_login_user(session, code=code or "")
    except DingTalkDisabled:
        return back("disabled_gate")
    except DingTalkError as exc:
        logger.warning("钉钉扫码登录换取身份失败：%s", exc)
        return back("external")

    if user is None:
        return back(reason)

    # 与账号密码登录**同一套**：开服务端会话 → 令牌带 sid → 审计，落在同一次提交里。
    login_session = await open_session(session, user.id)
    await pin_local_binding(login_session, "dingtalk", verified=True)
    token = issue_session_token(login_session, user.name)
    await write_audit(
        session,
        operator_id=user.id,
        action="dingtalk_login",
        business_type="user",
        business_id=user.id,
        ip=client_ip(request),
    )
    await session.commit()
    return RedirectResponse(
        f"{target}?dingtalk_ticket={dingtalk_service.issue_login_ticket(token)}",
        status_code=303,
    )


@router.post("/dingtalk/exchange")
async def dingtalk_exchange(
    payload: DingTalkExchange,
    session: AsyncSession = Depends(get_db),
):
    """扫码登录第三步：前端拿一次性 ticket 换令牌（走请求体，不进 URL）。"""
    _require_legacy_login_available()
    token = dingtalk_service.consume_login_ticket(payload.ticket)
    if not token:
        raise AppError(ErrorCode.UNAUTHORIZED, "登录凭据已失效，请重新扫码", 401)
    claims = decode_access_token_allow_expired(token, grace_minutes=0)
    try:
        user_id = int(claims.get("sub", ""))
    except (TypeError, ValueError) as exc:
        raise AppError(ErrorCode.UNAUTHORIZED, "登录状态无效，请重新登录", 401) from exc
    user = await session.get(User, user_id)
    if user is None or user.status != "active":
        raise AppError(ErrorCode.UNAUTHORIZED, "账号不存在或已停用", 401)
    await load_active_session(session, claims.get(SID_CLAIM), user_id, token_id=claims.get("jti"))
    return ok(
        {"access_token": token, "token_type": "Bearer", "user": _user_brief(user)},
        "登录成功",
    )


@router.post("/logout")
async def logout(
    request: Request,
    user: CurrentUser = Depends(get_current_user_for_logout),
    session: AsyncSession = Depends(get_db),
):
    """登出：**作废本次登录的服务端会话**（第十批 10.12）。

    此前这里只写一条审计 —— JWT 无状态、服务端没有可吊销的东西，
    所谓"登出"其实只是前端把 token 丢掉：那份凭据在过期前（默认 12 小时）
    照样能访问接口、照样能续期。泄漏出去就是一把收不回的钥匙。

    现在把**这一行会话**改成 revoked：同一个 token 再来（普通接口或
    `/auth/refresh`）一律 401，且**重启、多进程部署后依然如此** ——
    判断只看数据库那一行。

    只作废本次登录，不碰这个人的其它会话：手机退登不该把电脑上的
    正在用的那一个也踢掉。

    审计照旧写（会话时长、`session_revoked` 是否真的改动一并记下）。

    2026-12-11 起：本地吊销优先，OA 解绑改成"尽力而为"。此前先调 OA 的
    `unlink`，OA 一挂就抛 503，后面 `revoke_session` 根本执行不到；前端又是
    不 await 的，结果界面退了、服务端会话还活着，最长能拖 7 天。现在先把
    本地 session 置为 revoked 并提交，再通知 OA；OA 失败只记警告，不回滚。
    """
    revoked = await revoke_session(session, user.sid, reason=REASON_LOGOUT)
    await write_audit(
        session,
        operator_id=user.id,
        action="logout",
        business_type="auth",
        business_id=user.id,
        after={"username": user.username, "session_revoked": revoked},
        ip=client_ip(request),
    )
    await session.commit()

    # OA 解绑是附加动作：成功了 OA 那边也作废票据；失败了本地已经退干净，
    # 不能因为 OA 不可用再把用户卡在"退不出去"的状态。
    if revoked and user.sid and user.sid.startswith("oa:"):
        from app.modules.oa import client as oa_client

        try:
            await oa_client.unlink_sso_session(user.sid.removeprefix("oa:"))
        except oa_client.OaError as exc:
            logger.warning(
                "本地会话已吊销，但通知天初 OA 解绑失败（%s）",
                exc.__class__.__name__,
            )
    return ok(None, "已登出")


def _can_view_initial_password(user: CurrentUser) -> bool:
    identity = user.oa_identity or {}
    return bool(user.initial_password_pending and identity.get("subject")
                and not identity.get("embedded") and not settings.requires_oa_login)


@router.post("/initial-password")
async def view_initial_password(
    response: Response,
    user: CurrentUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
):
    from starlette.concurrency import run_in_threadpool

    response.headers["Cache-Control"] = "private, no-store"
    if not _can_view_initial_password(user):
        raise AppError(ErrorCode.FORBIDDEN, "当前账号无法查看初始密码", 403)
    target = await session.get(User, user.id, populate_existing=True)
    initial = dingtalk_service.SIGNUP_INITIAL_PASSWORD
    if not (target and target.status == "active" and target.initial_password_pending
            and target.dingtalk_userid and await run_in_threadpool(verify_password, initial, target.password_hash)):
        raise AppError(ErrorCode.FORBIDDEN, "初始密码不可用，请联系管理员重置", 403)
    return ok({"user_id": user.id, "initial_password": initial})


@router.get("/me")
async def me(
    user: CurrentUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
):
    dept_name = None
    if user.department_id:
        dept = await session.get(Department, user.department_id)
        dept_name = dept.name if dept else None
    return ok(
        {
            "id": user.id,
            "name": user.name,
            "username": user.username,
            "initial_password_pending": user.initial_password_pending,
            "can_view_initial_password": _can_view_initial_password(user),
            "oa_embedded": (user.oa_identity or {}).get("embedded") is True,
            "identity_platform_bindings_enabled": settings.identity_platform_bindings_enabled,
            "department": dept_name,
            "roles": user.roles,
            "data_scope": user.data_scope,
            "permissions": sorted(user.permissions),
        }
    )


@router.get("/permissions")
async def my_permissions(
    user: CurrentUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
):
    """我的权限，连同每个权限的中文名一起下发。

    为什么中文名必须由服务端在这里拼好：权限目录接口（`GET /users/permissions`）
    要求「账号与权限」管理权限，普通人根本调不动 —— 而"看看我自己有哪些权限"
    不该依赖管理权限。这里只解析**这个人自己持有的**那些权限码，
    不会把整个权限目录泄露出去。

    `permissions` / `roles` 两个字段保持原样（老调用方照读不误），
    中文名是新加的 `permission_names`：加字段，不改结构。
    """
    catalog = await user_service.list_permissions(session)
    names = {p.code: p.name for p in catalog}
    owned = sorted(user.permissions)
    return ok(
        {
            "permissions": owned,
            "roles": user.roles,
            "permission_names": {code: names.get(code) or code for code in owned},
        }
    )


def _user_brief(user: User) -> dict:
    return {"id": user.id, "name": user.name, "username": user.username}


@router.patch("/account")
async def update_personal_account(
    payload: PersonalAccountUpdate,
    request: Request,
    user: CurrentUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
):
    """只修改当前登录人；不接收用户 ID、角色或数据范围。"""
    from app.core.security import hash_password
    from app.modules.user.service import lock_user_row
    from app.modules.user.usernames import lock_usernames
    from app.modules.auth.session import REASON_PASSWORD_CHANGE, revoke_user_sessions
    throttle_key = f"account-change:{user.id}|{client_ip(request) or 'unknown'}"
    if rate_limit.remaining_lock_seconds(throttle_key, max_attempts=settings.login_max_attempts,
                                         window_minutes=settings.login_lockout_window_minutes):
        raise AppError(ErrorCode.RATE_LIMITED, "当前密码错误次数过多，请稍后重试", 429)
    await lock_usernames(session)
    await lock_user_row(session, user.id)
    target = (await session.execute(select(User).where(User.id == user.id)
                    .execution_options(populate_existing=True))).scalar_one()
    if user.sid:
        await load_active_session(session, user.sid, user.id, token_id=user.token_id)
    if target.status != "active":
        raise AppError(ErrorCode.FORBIDDEN, "账号已停用", 403)
    if not verify_password(payload.current_password, target.password_hash):
        rate_limit.register_failure(throttle_key, max_attempts=settings.login_max_attempts,
                                    window_minutes=settings.login_lockout_window_minutes)
        raise AppError(ErrorCode.PARAM_ERROR, "当前密码不正确", 400)
    rate_limit.reset(throttle_key)
    clash = (await session.execute(select(User.id).where(
        func.lower(User.username) == payload.username.lower(), User.id != user.id))).first()
    if clash:
        raise AppError(ErrorCode.DUPLICATE, "登录名已被占用，请换一个", 409)
    before = {"username": target.username}
    changed = target.username != payload.username or payload.new_password is not None
    if not changed:
        return ok({"username": target.username, "require_relogin": False}, "账号没有变化")
    try:
        async with session.begin_nested():
            target.username = payload.username
            if payload.new_password is not None:
                target.password_hash = hash_password(payload.new_password)
                target.initial_password_pending = False
            await session.flush()
    except IntegrityError as exc:
        raise AppError(ErrorCode.DUPLICATE, "登录名已被占用，请换一个", 409) from exc
    await revoke_user_sessions(session, user.id, reason=REASON_PASSWORD_CHANGE)
    await write_audit(session, operator_id=user.id, action="update", business_type="user", business_id=user.id,
                      before=before, after={"username": target.username, "password_changed": payload.new_password is not None},
                      ip=client_ip(request))
    await session.commit()
    return ok({"username": target.username, "require_relogin": True}, "账号已保存，请重新登录")


@router.get("/oidc/mode")
async def oidc_mode():
    return ok({"enabled": settings.oa_oidc_enabled, "required": settings.requires_oa_login,
               "identity_platform_bindings_enabled": settings.identity_platform_bindings_enabled})


@router.get("/oidc/start")
async def oidc_start(next: str = "/workbench", embed: str = "", prompt: str = ""):
    from app.modules.oa import oidc
    return await oidc.start(next, embedded=embed == "1", prompt=prompt)


@router.post("/oidc/exchange")
async def oidc_exchange(request: Request, response: Response,
                        session: AsyncSession = Depends(get_db)):
    from app.modules.oa import oidc
    from app.modules.user.service import lock_user_row

    code, state = oidc.callback_params(await request.body())
    user_id, identity, path = await oidc.exchange(session, request, code, state)
    if not await lock_user_row(session, user_id) or await oidc.binding(session, identity) != user_id:
        raise oidc.denied()
    user = await session.get(User, user_id, populate_existing=True)
    if not user or user.status != "active":
        raise oidc.denied()
    row = await open_session(session, user.id, oa_identity=identity)
    token = issue_session_token(row, user.name)
    await write_audit(session, operator_id=user.id, action="login", business_type="user",
                      business_id=user.id, after={"via": "oa_oidc"}, ip=client_ip(request))
    await session.commit()
    response.delete_cookie(oidc.cookie_name(state), secure=True, httponly=True)
    response.headers["Cache-Control"] = "no-store"
    return ok({"access_token": token, "token_type": "Bearer", "next": path})
