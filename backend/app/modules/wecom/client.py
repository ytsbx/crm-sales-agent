"""企业微信 Adapter（05-TECH §14 的 WeCom Adapter）。

分层意图：**业务代码不碰企微的 HTTP 细节**。service 只调这里的方法，
拿到的永远是"已经转成 CRM 口径"的字典；换 HTTP 库、改接口版本只动这个文件。

关于"还没拿到凭据"这件事的处理原则：
- 不 mock、不返回假数据。缺凭据就抛 `WeComNotConfigured`，
  让接口层翻译成明确的业务提示（"请先在企业微信配置里填 corp id 和 secret"）。
  静默返回空列表最危险——同步任务会显示"成功 0 条"，没人知道其实是没配。
- 所有真实 HTTP 调用都按企微文档的接口写好了，凭据一填就能直接用。

接口对应关系（企微官方文档）：
  gettoken                    取 access_token
  department/list             部门列表
  user/list                   部门成员
  user/get                    成员详情
  externalcontact/list        客户联系：外部联系人列表（需客户联系 secret）
  externalcontact/get         外部联系人详情
  externalcontact/remark      设置备注（用于回写）
  externalcontact/transfer    离职继承：分配在职成员的客户
  externalcontact/groupchat/transfer  离职继承：分配群聊
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from typing import Any

import httpx

from app.core.config import settings


class WeComError(RuntimeError):
    """企微返回了业务错误（errcode != 0）。"""

    def __init__(self, errcode: int, errmsg: str, api: str) -> None:
        self.errcode = errcode
        self.errmsg = errmsg
        self.api = api
        super().__init__(f"企业微信接口 {api} 返回错误 {errcode}：{errmsg}")


class WeComResponseError(RuntimeError):
    """请求传输失败或响应无法解析；不等同于企微明确返回的业务拒绝。"""

    def __init__(self, api: str, reason: str = "响应格式异常") -> None:
        super().__init__(f"企业微信接口 {api} {reason}，请稍后重试")


class WeComNotConfigured(RuntimeError):
    """还没配凭据。接口层据此返回 50202 / 明确的业务提示。"""

    def __init__(self, missing: str) -> None:
        self.missing = missing
        super().__init__(f"企业微信还没配置：缺少 {missing}，请先在后端 .env 里补齐")


def safe_error_text(error: Exception) -> str:
    """把企微调用异常转成可安全落库/回显的短文案。

    只保留错误码和接口名；丢弃 errmsg（外部不可信文本，可能含凭据或 URL）
    和未知异常的原始字符串。运维排查靠 errcode + 服务端日志，不靠数据库里
    存一段可能带 access_token 的外部响应。
    """
    if isinstance(error, WeComNotConfigured):
        return str(error)
    if isinstance(error, WeComResponseError):
        return str(error)
    if isinstance(error, WeComError):
        return f"企业微信接口 {error.api} 返回错误码 {error.errcode}"
    if isinstance(error, httpx.HTTPStatusError):
        return f"企业微信服务返回 HTTP {error.response.status_code}，请稍后重试"
    if isinstance(error, httpx.TimeoutException):
        return "连接企业微信超时，请稍后重试"
    if isinstance(error, httpx.RequestError):
        return "连接企业微信失败，请检查网络后重试"
    return f"企业微信调用异常（{type(error).__name__}），请稍后重试"


# 企微 access_token 有效期 7200 秒，提前 5 分钟过期，避免边界上用到失效 token
_TOKEN_TTL = 7200 - 300
_token_cache: dict[str, tuple[str, float]] = {}
# 同一份企业凭据的并发请求共用一把锁，避免缓存未命中时重复向上游取 token。
_token_locks: dict[str, asyncio.Lock] = {}


class ExternalContactBatch(list[dict[str, Any]]):
    """兼容列表调用方，并携带未能完整拉取的成员错误。

    `empty_members` 是企微明确返回“没有外部联系人”的成员，不是失败；
    单独记录，避免把正常的空成员算成同步失败。
    """

    def __init__(
        self,
        rows: list[dict[str, Any]],
        errors: list[str],
        *,
        empty_members: list[str] | None = None,
    ) -> None:
        super().__init__(rows)
        self.errors = errors
        self.empty_members = empty_members or []


class WeComClient:
    """企微 API 客户端。凭据从全局配置读，不把密钥散落在调用点。"""

    def __init__(self, *, http: httpx.AsyncClient | None = None) -> None:
        self._http = http
        self._owns_http = http is None

    # ---- 基础设施 ---------------------------------------------------------

    async def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(base_url=settings.wecom_api_base, timeout=20.0)
        return self._http

    async def aclose(self) -> None:
        if self._http is not None and self._owns_http:
            await self._http.aclose()
            self._http = None

    async def _call(self, api: str, *, params: dict[str, Any] | None = None,
                    json_body: dict[str, Any] | None = None,
                    access_token: str | None = None) -> dict[str, Any]:
        query = dict(params or {})
        if access_token:
            query["access_token"] = access_token
        client = await self._client()
        try:
            response = await client.request(
                "POST" if json_body is not None else "GET",
                f"/cgi-bin/{api}",
                params=query,
                json=json_body,
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as error:
            raise WeComResponseError(api, f"返回 HTTP {error.response.status_code}") from None
        except httpx.TimeoutException:
            raise WeComResponseError(api, "连接超时") from None
        except httpx.RequestError:
            raise WeComResponseError(api, "连接失败") from None
        try:
            payload = response.json()
        except ValueError as error:
            raise WeComResponseError(api) from error
        if not isinstance(payload, dict):
            raise WeComResponseError(api)
        code = payload.get("errcode", 0)
        if type(code) is not int and not isinstance(code, str):
            raise WeComResponseError(api)
        try:
            errcode = int(code)
        except ValueError as error:
            raise WeComResponseError(api) from error
        if errcode != 0:
            raise WeComError(errcode, payload.get("errmsg", ""), api)
        return payload

    # ---- 凭据 -------------------------------------------------------------

    def contact_ready(self) -> bool:
        return settings.wecom_contact_ready

    def external_ready(self) -> bool:
        return settings.wecom_external_ready

    async def access_token(self, *, external: bool = False) -> str:
        """取 access_token 并进程内缓存。

        `external=True` 用客户联系 secret（外部联系人接口必须用这一把，
        用通讯录 secret 调会返回 60011 无权限）。
        """
        if not settings.wecom_corp_id:
            raise WeComNotConfigured("WECOM_CORP_ID")
        corp_id = settings.wecom_corp_id
        secret = (
            settings.wecom_external_contact_secret if external else settings.wecom_contact_secret
        )
        field = (
            "WECOM_EXTERNAL_CONTACT_SECRET" if external else "WECOM_CONTACT_SECRET"
        )
        if not secret:
            raise WeComNotConfigured(field)

        # 缓存身份同时包含 corp、用途和 secret 摘要。运行中轮换密钥后使用新缓存项，
        # 不会继续返回旧 secret 取得的 token；摘要避免在缓存键里保存密钥原文。
        secret_fingerprint = hashlib.sha256(secret.encode("utf-8")).hexdigest()
        cache_key = (
            f"{corp_id}:{'ext' if external else 'contact'}:"
            f"{secret_fingerprint}"
        )
        cached = _token_cache.get(cache_key)
        if cached and cached[1] > time.time():
            return cached[0]

        # 字典读取和 setdefault 之间没有 await，同一事件循环内只会有一把有效锁。
        # 不同 corp / 用途 / 密钥互不阻塞；锁内再次读缓存，让等待者复用首个结果。
        lock = _token_locks.setdefault(cache_key, asyncio.Lock())
        async with lock:
            cached = _token_cache.get(cache_key)
            if cached and cached[1] > time.time():
                return cached[0]
            payload = await self._call(
                "gettoken",
                params={"corpid": corp_id, "corpsecret": secret},
            )
            token = payload.get("access_token")
            if not isinstance(token, str) or not token.strip():
                raise WeComResponseError("gettoken")
            _token_cache[cache_key] = (token, time.time() + _TOKEN_TTL)
            return token

    # ---- 通讯录（PRD §8.1）------------------------------------------------

    async def list_departments(self) -> list[dict[str, Any]]:
        """拉全部部门。企微这个接口一次性返回整棵部门树，不分页。"""
        token = await self.access_token()
        payload = await self._call("department/list", access_token=token)
        rows = payload.get("department")
        if not isinstance(rows, list) or any(
            not isinstance(row, dict)
            or type(row.get("id")) not in (int, str)
            or not str(row["id"]).isdecimal()
            for row in rows
        ):
            raise WeComResponseError("department/list")
        return rows

    async def list_department_users(
        self, department_id: int, *, fetch_child: bool = False
    ) -> list[dict[str, Any]]:
        """拉一个部门下的成员（detailed 模式带上姓名/手机/邮箱）。"""
        token = await self.access_token()
        payload = await self._call(
            "user/list",
            params={
                "department_id": department_id,
                "fetch_child": 1 if fetch_child else 0,
            },
            access_token=token,
        )
        rows = payload.get("userlist")
        if not isinstance(rows, list) or any(
            not isinstance(row, dict)
            or not isinstance(row.get("userid"), str)
            or not row["userid"].strip()
            for row in rows
        ):
            raise WeComResponseError("user/list")
        return rows

    # ---- 外部联系人（PRD §8.2）-------------------------------------------

    async def list_external_contacts(
        self, *, userid: str, cursor: str = ""
    ) -> dict[str, Any]:
        """拉某个跟进成员名下的客户列表。

        externalcontact/list **必须带 userid**（查询参数，不是路径段）——
        企微没有"不传成员拉全企业客户"的用法，漏传会报 40058。
        """
        token = await self.access_token(external=True)
        params: dict[str, Any] = {"userid": userid}
        if cursor:
            params["cursor"] = cursor
        payload = await self._call(
            "externalcontact/list",
            params=params,
            access_token=token,
        )

        # 保留已有两种返回形态与优先级；缺清单不等于明确返回空页。
        rows = payload.get("external_contact_list")
        ids = payload.get("external_userid")
        if rows:
            if not isinstance(rows, list):
                raise WeComResponseError("externalcontact/list")
            for row in rows:
                contact = row.get("external_contact") if isinstance(row, dict) else None
                userid = contact.get("external_userid") if isinstance(contact, dict) else None
                if not isinstance(userid, str) or not userid.strip():
                    raise WeComResponseError("externalcontact/list")
        elif ids:
            if not isinstance(ids, list) or any(
                not isinstance(userid, str) or not userid.strip() for userid in ids
            ):
                raise WeComResponseError("externalcontact/list")
        elif rows != [] and ids != []:
            raise WeComResponseError("externalcontact/list")
        return payload

    async def get_external_contact(self, external_userid: str) -> dict[str, Any]:
        token = await self.access_token(external=True)
        payload = await self._call(
            "externalcontact/get",
            params={"external_userid": external_userid},
            access_token=token,
        )
        detail = payload.get("external_contact")
        # 缺失详情不是空联系人；身份错位也不能覆盖当前请求对象。
        if not isinstance(detail, dict) or detail.get("external_userid") != external_userid:
            raise WeComResponseError("externalcontact/get")
        return detail

    async def get_follow_users(self, external_userid: str) -> list[dict[str, Any]]:
        """客户详情里的跟进人；get_follow_user_list 只返回企业成员 ID。

        必须完整取完分页再返回。任一页失败或游标异常均抛错，避免服务层把
        未取到的后续页当成已删除的跟进关系。
        """
        token = await self.access_token(external=True)
        results: dict[str, dict[str, Any]] = {}
        cursor = ""
        seen_cursors: set[str] = set()
        for _ in range(max(1, settings.wecom_sync_max_pages)):
            params = {"external_userid": external_userid}
            if cursor:
                params["cursor"] = cursor
            payload = await self._call(
                "externalcontact/get", params=params, access_token=token,
            )
            rows = payload.get("follow_user")
            if not isinstance(rows, list) or any(
                not isinstance(row, dict) or not row.get("userid") for row in rows
            ):
                raise WeComError(-1, "客户跟进人响应格式异常，本次不更新关系", "externalcontact/get")
            for row in rows:
                results[str(row["userid"])] = row
            cursor = str(payload.get("next_cursor") or "")
            if not cursor:
                return list(results.values())
            if cursor in seen_cursors:
                raise WeComError(-1, "客户跟进人分页游标重复，本次不更新关系", "externalcontact/get")
            seen_cursors.add(cursor)
        raise WeComError(-1, "客户跟进人分页超过安全上限，本次不更新关系", "externalcontact/get")

    async def get_follow_user_ids(self) -> list[str]:
        """有客户联系权限的内部跟进成员清单（不含任何客户数据）。"""
        token = await self.access_token(external=True)
        payload = await self._call(
            "externalcontact/get_follow_user_list",
            access_token=token,
        )
        rows = payload.get("follow_user")
        if not isinstance(rows, list) or any(
            not isinstance(userid, str) or not userid.strip() for userid in rows
        ):
            raise WeComResponseError("externalcontact/get_follow_user_list")
        return rows

    async def list_all_external_contacts(self) -> list[dict[str, Any]]:
        """按跟进成员翻页拉全量外部联系人，每条带详情（详情接口才给 name/avatar）。

        externalcontact/list **必须传 userid**（跟哪个成员拉客户）——企微没有
        "企业全量、不传成员" 的用法，直接调会报 40058 missing field userid。
        所以先取跟进成员清单，再逐成员翻页；同一客户被多个成员跟进时会出现
        多次，按 external_userid 去重（service 侧 upsert 本身也幂等）。
        """
        results: list[dict[str, Any]] = []
        seen: set[str] = set()
        member_errors: list[str] = []
        empty_members: list[str] = []
        last_error: WeComError | None = None
        for userid in await self.get_follow_user_ids():
            cursor = ""
            try:
                for _ in range(max(1, settings.wecom_sync_max_pages)):
                    payload = await self.list_external_contacts(userid=userid, cursor=cursor)
                    # 企微这个接口有两种返回形态：带 cursor 翻页时是 external_contact_list
                    # （每项含 external_contact + follow_info）；不带 cursor 时是老版
                    # external_userid 纯 ID 列表——两种都要接住，否则静默 0 条
                    rows = payload.get("external_contact_list") or []
                    if rows:
                        for row in rows:
                            contact = row.get("external_contact", {}) or {}
                            external_userid = str(contact.get("external_userid") or "")
                            if not external_userid or external_userid in seen:
                                continue
                            # list 接口只给 external_userid 和少量字段，详情要单独拉
                            detail = await self.get_external_contact(external_userid)
                            merged = {**contact, **detail}
                            merged.setdefault("follow_user", row.get("follow_info") or {})
                            results.append(merged)
                            seen.add(external_userid)
                    else:
                        for raw_id in payload.get("external_userid") or []:
                            external_userid = str(raw_id or "")
                            if not external_userid or external_userid in seen:
                                continue
                            detail = await self.get_external_contact(external_userid)
                            merged = {**detail, "external_userid": external_userid}
                            results.append(merged)
                            seen.add(external_userid)
                    cursor = str(payload.get("next_cursor") or "")
                    if not cursor:
                        break
                else:
                    raise WeComError(-1, "客户列表分页超过安全上限", "externalcontact/list")
            except WeComError as error:
                # externalcontact/list 的 84061 不是“没权限”，而是这个成员名下
                # 没有外部联系人。企微对空列表返回错误码而不是空数组；把它当失败
                # 会让每个没有客户的同事都变成一条失败记录（生产曾一次报 82 条）。
                if error.errcode == 84061 and error.api == "externalcontact/list":
                    empty_members.append(userid)
                    continue
                # 其他错误（60020 IP 白名单、60011 权限、限流等）仍如实记录，
                # 跳过该成员继续同步其他人，不让一个人把整轮同步炸掉。
                member_errors.append(f"{userid}: {error.errcode}"[:120])
                last_error = error
        if not results and member_errors:
            # 一个成员都没拉到时把失败原因抛出去，让同步任务如实记录"为什么是 0"
            raise last_error  # type: ignore[misc]
        return ExternalContactBatch(
            results,
            member_errors,
            empty_members=empty_members,
        )

    # ---- 离职继承（PRD §8.4）---------------------------------------------

    async def transfer_customer(
        self, *, external_userid: str, handover_userid: str, takeover_userid: str
    ) -> dict[str, Any]:
        """把某个客户的跟进关系从离职成员转给接手成员。

        注意：企微这条接口只交接**客户关系**；CRM 侧的负责人、商机、
        任务由 service 自己按业务规则转移（PRD §8.4 要求保留创建人、
        历史跟进、历史报价与日志，所以不能整行改负责人了事）。
        """
        token = await self.access_token(external=True)
        return await self._call(
            "externalcontact/transfer",
            json_body={
                "external_userid": external_userid,
                "handover_userid": handover_userid,
                "takeover_userid": takeover_userid,
            },
            access_token=token,
        )

    # ---- 事件回调（API §10 POST /webhooks/wecom/events）-------------------

    def callback_ready(self) -> bool:
        return all(value.strip() for value in (
            settings.wecom_callback_token, settings.wecom_callback_aes_key, settings.wecom_corp_id,
        ))

    async def send_text_card(
        self, *, to_user: str, title: str, description: str, url: str | None = None
    ) -> dict[str, Any]:
        """发应用消息（通知的企微渠道，PRD §25）。

        有跳转链接用 textcard（卡片可点击跳转）；没有链接时改发 text——
        textcard 的 url 是必填项，空串会被企微以 41010 拒绝。
        """
        if not settings.wecom_agent_id:
            raise WeComNotConfigured("WECOM_AGENT_ID")
        token = await self.access_token()
        if url:
            body: dict[str, Any] = {
                "touser": to_user,
                "msgtype": "textcard",
                "agentid": int(settings.wecom_agent_id),
                "textcard": {
                    "title": title,
                    "description": description,
                    "url": url,
                },
            }
        else:
            body = {
                "touser": to_user,
                "msgtype": "text",
                "agentid": int(settings.wecom_agent_id),
                "text": {"content": f"{title}\n{description}"},
            }
        return await self._call("message/send", json_body=body, access_token=token)


_client: WeComClient | None = None


def get_client() -> WeComClient:
    """进程内单例：access_token 缓存靠它复用，别每次请求都新建。"""
    global _client
    if _client is None:
        _client = WeComClient()
    return _client


async def reset_client() -> None:
    """应用退出时关闭单例连接池，避免热重载/测试生命周期泄漏连接。"""
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None
