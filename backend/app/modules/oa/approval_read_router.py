"""CRM routes for an employee's read-only OA approvals."""

import json
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import AwareDatetime, BaseModel, Field, JsonValue, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import CurrentUser, get_current_user
from app.core.errors import AppError, ErrorCode
from app.core.response import ok
from app.modules.auth.session import load_active_session
from app.modules.user.model import User

from . import approval_read as access, delegated_read
from app.core.config import settings
from . import approval_read_state as state_store

router = APIRouter(prefix="/oa/approval-read", tags=["OA approval read"])


class FormField(BaseModel):
    id: str
    label: str
    type: str
    required: bool


class ApprovalForm(BaseModel):
    id: UUID
    code: str
    name: str
    version: int
    fields: list[FormField]


class FormDirectory(BaseModel):
    results: list[ApprovalForm]


class Node(BaseModel):
    stage: str
    name: str


class Progress(BaseModel):
    id: UUID
    title: str
    template_id: UUID
    template_code: str
    template_version: int
    status: str
    stage: str
    revision: int
    submitted_at: AwareDatetime
    updated_at: AwareDatetime
    pending_nodes: list[Node]


class Page(BaseModel):
    count: int = Field(ge=0)
    next: str | None
    previous: str | None
    results: list[Progress]


class Decision(BaseModel):
    status: str
    actor_name: str | None = None
    decided_at: AwareDatetime | None = None
    opinion: str | None = None
    rejection_reason: str | None = None


class Detail(Progress):
    round: int | None = None
    approval_decision: Decision | None = None
    fields: dict[str, JsonValue]
    approval_opinion: str | None = None


class Comment(BaseModel):
    id: UUID
    author: UUID
    author_name: str
    text: str
    created_at: AwareDatetime
    is_selected_responder: bool | None = None


class CommentPage(BaseModel):
    next: str | None
    results: list[Comment]


def query_keys(request: Request, allowed: tuple[str, ...] = ()):
    keys = request.query_params
    if set(keys) - set(allowed) or len(keys.multi_items()) != len(keys):
        raise AppError(ErrorCode.PARAM_ERROR, "审批读取参数无效", 400)


async def live_flow(session: AsyncSession, flow: access.Flow):
    user_id = await session.scalar(select(User.id).where(User.id == flow.crm_user_id, User.status == "active"))
    if user_id is None:
        raise access.authorization_required()
    login = await load_active_session(session, flow.crm_sid, user_id, token_id=flow.crm_token_id)
    if await access.read_identity(user_id, login.oidc_identity) != flow.identity:
        raise access.authorization_required()


@router.post("/authorize")
async def authorize(
    response: Response, user: CurrentUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
    silent: bool = False,
):
    access.require_config()
    state_store.cipher()
    url, state, flow = await access.authorization_url(user, silent=silent)
    await state_store.start(session, state, flow)
    response.set_cookie(access.COOKIE, state, max_age=access.FLOW_TTL,
                        secure=True, httponly=True, samesite="lax")
    return ok({"authorization_url": url})


def callback_body(raw: bytes) -> dict:
    """解析共享回调页提交的 JSON，拒绝重复键和任何非授权回调字段。"""
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise access.authorization_required()
        return result

    try:
        data = json.loads(raw, object_pairs_hook=unique)
    except (ValueError, RecursionError):
        raise access.authorization_required() from None
    allowed = {"state", "code", "error", "error_description", "error_uri", "iss"}
    if not isinstance(data, dict) or set(data) - allowed:
        raise access.authorization_required()
    state, code = data.get("state"), data.get("code")
    if not isinstance(state, str) or not state or len(state) > 256:
        raise access.authorization_required()
    if code is not None and (not isinstance(code, str) or len(code) > 2048):
        raise access.authorization_required()
    return {key: value for key, value in data.items() if isinstance(value, str)}


async def finish_callback(session: AsyncSession, query, cookie: str | None):
    state, code = query["state"], query.get("code", "")
    flow = await state_store.consume(session, state, cookie)
    if "error" in query or not code or query.get("iss", flow.identity["issuer"]) != flow.identity["issuer"]:
        raise access.authorization_required()
    await live_flow(session, flow)
    await session.rollback()
    grant = await access.exchange(code, flow)
    await live_flow(session, flow)
    await state_store.save(session, state, grant)


@router.get("/callback")
async def callback(
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_db),
):
    access.require_config()
    query_keys(request, ("state", "code", "error", "error_description", "error_uri", "iss"))
    query = request.query_params
    state, code = query.get("state", ""), query.get("code", "")
    if not state or len(state) > 256 or len(code) > 2048:
        raise AppError(ErrorCode.PARAM_ERROR, "授权返回参数无效", 400)
    await finish_callback(session, query, request.cookies.get(access.COOKIE))
    if "text/html" in request.headers.get("accept", ""):
        page = HTMLResponse("""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
        <title>OA 授权完成</title><body><h2>授权成功</h2><p>请返回 CRM 查看审批意见和报价评论。</p>
        <script>if ("BroadcastChannel" in window) {
          const channel = new BroadcastChannel("crm-approval-read")
          channel.postMessage("authorized")
          channel.close()
        }
        window.close()</script></body></html>""")
        page.delete_cookie(access.COOKIE, secure=True, httponly=True, samesite="lax")
        return page
    response.delete_cookie(access.COOKIE, secure=True, httponly=True, samesite="lax")
    return ok({"authorized": True}, "审批读取已授权，可以返回 CRM")


@router.post("/exchange")
async def exchange_callback(
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_db),
):
    """接收 /sso/callback 共享回调页转交的授权码，返回 JSON 供页面关闭授权标签页。"""
    access.require_config()
    query = callback_body(await request.body())
    await finish_callback(session, query, request.cookies.get(access.COOKIE))
    response.delete_cookie(access.COOKIE, secure=True, httponly=True, samesite="lax")
    return ok({"authorized": True}, "审批读取已授权，可以返回 CRM")


async def projected(session, model, user, path, params=None):
    if settings.oa_delegated_read_enabled and path.startswith("approvals/"):
        body = await delegated_read.read(session, user, path.removeprefix("approvals/"), params)
        if model is Detail:
            body["fields"] = {}
    else:
        access.require_config()
        state_store.cipher()
        grant, blob = await state_store.lookup(session, user)
        await session.rollback()
        try:
            body = await access.read(grant, path, params)
        except AppError as exc:
            if exc.http_status == 403:
                await state_store.drop(session, user.sid, blob)
            raise
    try:
        return model.model_validate(body)
    except ValidationError:
        raise access.unavailable() from None


@router.get("/forms")
async def forms(
    request: Request, user: CurrentUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
):
    query_keys(request)
    result = await projected(session, FormDirectory, user, "approval-forms/")
    return ok(result.model_dump(mode="json"))


@router.get("/approvals")
async def approvals(
    request: Request,
    user: CurrentUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
    page: Annotated[int, Query(ge=1, le=1000000)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    template_code: Annotated[str | None, Query(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")] = None,
):
    query_keys(request, ("page", "page_size", "template_code"))
    params = {"page": page, "page_size": page_size}
    if template_code is not None:
        params["template_code"] = template_code
    result = await projected(session, Page, user, "approvals/", params)
    return ok({"count": result.count, "page": page, "page_size": page_size,
               "has_next": result.next is not None, "has_previous": result.previous is not None,
               "results": [item.model_dump(mode="json") for item in result.results]})


@router.get("/approvals/{approval_id}")
async def detail(
    approval_id: UUID, request: Request, user: CurrentUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
):
    query_keys(request)
    result = await projected(session, Detail, user, f"approvals/{approval_id}/")
    if result.id != approval_id:
        raise access.unavailable()
    return ok(result.model_dump(mode="json", exclude_unset=True))


@router.get("/approvals/{approval_id}/comments")
async def comments(
    approval_id: UUID, request: Request, user: CurrentUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
    page: Annotated[int, Query(ge=1, le=1000000)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
):
    query_keys(request, ("page", "page_size"))
    result = await projected(session, CommentPage, user, f"approvals/{approval_id}/comments/",
                             {"page": page, "page_size": page_size})
    return ok({"has_next": result.next is not None,
               "results": [item.model_dump(mode="json") for item in result.results]})
