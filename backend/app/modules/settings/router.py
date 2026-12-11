"""系统设置与业务规则接口。"""


from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import write_audit
from app.core.database import get_db
from app.core.deps import CurrentUser, client_ip, get_current_user, require_permission
from app.core.errors import AppError, ErrorCode
from app.core.response import ok, page_data
from app.core.similarity import (
    CUSTOMER_NAME_SIMILARITY_MIN,
    CUSTOMER_SCORE_FALLBACKS,
    CUSTOMER_SCORE_MAX,
    PERSONAL_NAME_MAX_POINTS,
)
from app.modules.customer.levels import LEVEL_NAMES
from app.modules.settings import service as svc
from app.modules.settings.model import (
    DictionaryItem,
    NumberingRule,
    NumberSequence,
    PublicPoolRule,
    SystemSetting,
    TaskRule,
)
from app.core.timebase import now_business
from app.modules.settings.numbering import (
    RESET_PERIODS, period_key, serialize_rule, validate_rule_length, validate_rule_period,
)
from app.modules.settings.schema import (
    CustomerLevelCreate,
    CustomerLevelUpdate,
    DictionaryItemCreate,
    DictionaryItemUpdate,
    NumberingRuleCreate,
    NumberingRuleUpdate,
    UnratedRulesInput,
    PublicPoolRuleInput,
    PublicPoolRuleUpdate,
    SettingInput,
    TaskRuleInput,
    TaskRuleUpdate,
)

router = APIRouter(tags=["Settings"])


@router.get("/meta/config")
async def public_config(
    _: CurrentUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
):
    """给所有登录用户读的少量配置。

    用途：决定界面"要不要显示外贸相关的东西"。
    trade_mode = domestic 时，报价币种、汇率、退税率一律不出现——
    能力留在后端，但国内用户看不到多余字段。
    """
    from app.core.config import settings as app_settings
    return ok(
        {
            "trade_mode": (await svc.get_setting(session, "trade_mode")).get("mode", "domestic"),
            "default_currency": (await svc.get_setting(session, "default_currency")).get(
                "code", "CNY"
            ),
            # 草稿确认是否当场推聚水潭（2026-12-11；默认关，前端据此决定要不要露店铺选择）
            "order_push_on_confirm": app_settings.jst_order_push_on_confirm,
        }
    )


def _include_customer_score_details(item: dict) -> dict:
    if item["key"] == "dedup_scoring":
        stored = item["value"] or svc.DEFAULT_SETTINGS["dedup_scoring"]
        item["customer_score_details"] = {
            "points": {
                key: stored.get(key, fallback)
                for key, fallback in CUSTOMER_SCORE_FALLBACKS.items()
            },
            "name_similarity_min": CUSTOMER_NAME_SIMILARITY_MIN,
            "personal_name_max_points": PERSONAL_NAME_MAX_POINTS,
            "max_score": CUSTOMER_SCORE_MAX,
        }
    return item


def serialize_setting(row: SystemSetting) -> dict:
    return _include_customer_score_details({
        "id": row.id,
        "key": row.key,
        "value": row.value,
        "description": row.description,
        "updated_at": row.updated_at,
        #: 这条是**代码里的开发默认值**，系统里还没改过（返修单第六批追加口径 1：
        #: 页面要标明"开发默认值"，不能让人以为已经是确认过的正式规则）
        "is_default": False,
    })


def serialize_pool_rule(row: PublicPoolRule) -> dict:
    return {
        "id": row.id,
        "level": row.level,
        "days": row.days,
        "enabled": row.enabled,
        "remark": row.remark,
    }


def serialize_task_rule(row: TaskRule) -> dict:
    return {
        "id": row.id,
        "code": row.code,
        "name": row.name,
        "trigger_type": row.trigger_type,
        "trigger_config": row.trigger_config,
        "action_config": row.action_config,
        "status": row.status,
    }


@router.get("/settings")
async def list_settings(
    _: CurrentUser = Depends(require_permission("settings:manage")),
    session: AsyncSession = Depends(get_db),
):
    rows = (
        await session.execute(
            select(SystemSetting)
            .where(SystemSetting.key != svc.LEGACY_POOL_RESTORE_SETTING)
            .order_by(SystemSetting.key.asc())
        )
    ).scalars().all()
    items = [serialize_setting(row) for row in rows]
    # 代码默认值里配了、但库里还没落行的项一并返回（`is_default=True`）。
    # 不补这一步，"回收预告期 7 天"这类**开箱默认值**在界面上根本不会出现，
    # 管理员看得见却改不了来源，也就无从判断当前到底按哪套在跑。
    known = {row.key for row in rows}
    for key, value in svc.DEFAULT_SETTINGS.items():
        if key in known:
            continue
        items.append(
            _include_customer_score_details({
                "id": None,
                "key": key,
                "value": value,
                "description": "开发默认值（系统里还没改过）",
                "updated_at": None,
                "is_default": True,
            })
        )
    items.sort(key=lambda item: item["key"])
    return ok(items)


@router.patch("/settings")
async def upsert_setting(
    payload: SettingInput,
    request: Request,
    user: CurrentUser = Depends(require_permission("settings:manage")),
    session: AsyncSession = Depends(get_db),
):
    """保存一条系统配置。

    - **校验取值**（追加口径 1 + 返修单 R14）：天数类必须是**严格整数**
      —— 小数（1.9）与布尔（true）一律 422，不再被 `int()` 悄悄截成整数；
      权限类必须真实存在；
    - **审计记下修改前后值**（追加口径 1 要求"保存修改人、修改时间及修改前后值"）：
      此前只记 after，"这个参数被谁从多少改到了多少"查不出来；
    - **改天数会连带重算还没结案的候选**（主人 2026-10-06 定的口径）：
      改「预告期 / 暂缓期」时，把所有 `pending` / `deferred` 的候选按新天数
      重算到期时间（已结案的不动）。原设计是"只影响新候选"，本次按要求
      改成一起重算，免得库里同时跑着两套天数。重算了几条一并记进审计。
    """
    merge_fields = payload.key in ("hard_floor", "export", "dedup_scoring", "notification_retry")
    # B23-05：所有 key 都对配置行加锁，串行化"读-改-写"，防并发丢更新（含 approval_levels）。
    stmt = select(SystemSetting).where(SystemSetting.key == payload.key).with_for_update()
    row = (await session.execute(stmt)).scalar_one_or_none()
    before_value = row.value if row is not None else None
    await svc.validate_setting_value(session, payload.key, payload.value)

    # 天数类：把值**归一化成整数再落库**（返修单 R14）。
    # 校验放行 "13" 这种数字串，但直接存会把字符串写进 JSONB —— 于是
    # "保存值 / 展示值 / 执行值"三者形态不一致（执行时 int("13") 没问题，
    # 但下次读出来是字符串，别处一比较就出岔子）。这里统一成整数走到底。
    # ⚠️ 规则表的键是 `(key, field)` 而不是 `key`（2026-10-14 修）：
    # 一个 key 可以有多个数值字段（`export` 三个），而前端只提交被改的那一个。
    # 判定"这个 key 有没有数值字段"必须按 key 扫一遍，不能 `key in 表`。
    stored_value = payload.value
    if merge_fields:
        stored_value = {
            **svc.DEFAULT_SETTINGS[payload.key],
            **(before_value or {}),
            **(payload.value or {}),
        }
        if payload.key == "hard_floor":
            await svc.validate_setting_value(session, payload.key, stored_value)
    days: int | None = None
    for (key, field), (low, high, label) in svc.SETTING_NUMBER_RULES.items():
        if key != payload.key:
            continue
        raw = (payload.value or {}).get(field)
        if raw is None:
            # 本次没传这个字段（前端只提交被改的那个）→ 保持原值，不归一化
            continue
        number = svc._strict_int(raw, label, low, high, allow_zero=key == "logistics_volumetric_ratio")
        if field == "days":
            # 「预告期 / 暂缓期」这类**单个 days 字段**的天数配置：
            # 落库归一化成整数，并把新天数交给下面的候选重算
            days = number
        stored_value = {**(stored_value or {}), field: number}

    if row is None:
        row = SystemSetting(key=payload.key, description=payload.description)
        session.add(row)
    row.value = stored_value
    if payload.description:
        row.description = payload.description
    row.updated_by = user.id
    await session.flush()

    # 改「预告期 / 暂缓期」→ 连带重算还在等的候选（返修单追加口径 1，主人 2026-10-06）
    recomputed = 0
    if days is not None:
        recomputed = await svc.recompute_open_candidates(
            session, key=payload.key, days=days
        )

    await write_audit(
        session,
        operator_id=user.id,
        action="update",
        business_type="setting",
        business_id=row.id,
        before={"key": payload.key, "value": before_value},
        after={"key": payload.key, "value": stored_value, "recomputed_candidates": recomputed},
        ip=client_ip(request),
    )
    await session.commit()
    message = "已保存"
    if recomputed:
        message = f"已保存；同步重算了 {recomputed} 条还没结案的候选到期时间"
    return ok(serialize_setting(row), message)


@router.get("/public-pool/rules")
async def list_pool_rules(
    _: CurrentUser = Depends(require_permission("customer:view", "settings:manage")),
    session: AsyncSession = Depends(get_db),
):
    rows = (
        await session.execute(select(PublicPoolRule).order_by(PublicPoolRule.level.asc()))
    ).scalars().all()
    return ok([serialize_pool_rule(row) for row in rows])


async def _reject_pool_rule_conflict(session: AsyncSession, *, level: str, rule_id: int | None = None) -> None:
    query = select(PublicPoolRule).where(PublicPoolRule.level == level, PublicPoolRule.enabled.is_(True))
    if rule_id is not None:
        query = query.where(PublicPoolRule.id != rule_id)
    conflict = (await session.execute(query.order_by(PublicPoolRule.id).limit(1))).scalars().first()
    if conflict is not None:
        raise AppError(ErrorCode.DUPLICATE,
                       f"该客户等级已有启用的 {conflict.days} 天回收规则（编号 {conflict.id}），请修改现有规则或先停用它。", 409)


@router.post("/public-pool/rules")
async def create_pool_rule(
    payload: PublicPoolRuleInput,
    request: Request,
    user: CurrentUser = Depends(require_permission("settings:manage")),
    session: AsyncSession = Depends(get_db),
):
    await svc.lock_task_scan(session)
    if payload.enabled:
        await _reject_pool_rule_conflict(session, level=payload.level)
    row = PublicPoolRule(**payload.model_dump())
    session.add(row)
    await session.flush()
    await write_audit(
        session,
        operator_id=user.id,
        action="create",
        business_type="public_pool_rule",
        business_id=row.id,
        after=serialize_pool_rule(row),
        ip=client_ip(request),
    )
    await session.commit()
    return ok(serialize_pool_rule(row), "规则已创建")


@router.patch("/public-pool/rules/{rule_id}")
async def update_pool_rule(
    rule_id: int,
    payload: PublicPoolRuleUpdate,
    request: Request,
    user: CurrentUser = Depends(require_permission("settings:manage")),
    session: AsyncSession = Depends(get_db),
):
    await svc.lock_task_scan(session)
    row = await session.get(PublicPoolRule, rule_id)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "规则不存在", 404)
    before = serialize_pool_rule(row)
    changes = payload.model_dump(exclude_unset=True)
    if changes.get("enabled", row.enabled):
        await _reject_pool_rule_conflict(session, level=changes.get("level", row.level), rule_id=row.id)
    for field, value in changes.items():
        setattr(row, field, value)
    await session.flush()
    await write_audit(
        session,
        operator_id=user.id,
        action="update",
        business_type="public_pool_rule",
        business_id=row.id,
        before=before,
        after=serialize_pool_rule(row),
        ip=client_ip(request),
    )
    await session.commit()
    return ok(serialize_pool_rule(row), "已保存")


@router.post("/public-pool/run-recycle")
async def run_recycle(
    user: CurrentUser = Depends(require_permission("settings:manage")),
    session: AsyncSession = Depends(get_db),
):
    """立即执行一次**公海回收扫描**（生成预告，不直接回收）。

    ⚠️ 行为与改前不同（返工单 6.3）：老实现扫到就直接清空负责人、当场进公海，
    不可逆。现在只**提名**，等主管在 `GET /public-pool/recycle-candidates` 里复核，
    批准时才执行（且执行前会再检查一遍有没有新的履约事项）。
    正式环境由定时任务调用。审计写在 service 内部（它自己 commit）。
    """
    result = await svc.run_public_pool_recycle(session, user.id)
    return ok(
        result,
        f"本轮提名 {result['nominated_count']} 个待复核客户"
        f"（另有 {result['protected_count']} 个在履约中、已豁免）",
    )


@router.get("/public-pool/recycle-candidates")
async def list_recycle_candidates(
    status: str | None = "pending",
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    user: CurrentUser = Depends(require_permission("customer:pool_review")),
    session: AsyncSession = Depends(get_db),
):
    """回收候选（预告）列表。主管在这里逐条或批量复核。

    需要 `customer:pool_review` —— **独立的业务权限**，不再复用 `settings:manage`
    （第六批审查第 7 条：默认销售主管没有系统设置权限，"主管逐条或批量批准"
    实际上打不通；而给主管开整个系统设置权限又会顺带放开全公司数据）。
    列表同时**按客户数据范围过滤**，只给得到自己管理范围内的候选。
    """
    items, total = await svc.list_candidates(
        session, user=user, status=status, page=page, page_size=page_size
    )
    return ok(page_data(items, total, page, page_size))


class CandidateDecision(BaseModel):
    """复核决定：approve 执行回收 / reject 驳回 / defer 暂缓。"""

    decision: str
    #: 驳回、暂缓、例外执行都要写理由（例外执行时**必填**，见 service）
    note: str | None = Field(default=None, max_length=255)
    #: **提前回收**（返修单第六批第 8 条）：预告期 / 暂缓等待期还没满就要求回收。
    #: 单独一个开关，不能把普通批准当成提前执行 —— 必须填原因，会单独记审计。
    early: bool = False


class BatchCandidateDecision(CandidateDecision):
    """批量复核的请求体：**候选 id 与决定放在同一个 body 里**。

    返修单第六批第 10 条：改之前前端把 id 数组塞进请求体、把决定挂到地址栏，
    而后端正好相反（id 走查询参数、决定走请求体），两边谁也调不通。
    统一成"全部走请求体"一个形状：参数在哪一栏不用猜，`note` 也才有地方放。
    """

    candidate_ids: list[int] = Field(min_length=1, max_length=200)


@router.post("/public-pool/recycle-candidates/{candidate_id}/decide")
async def decide_recycle_candidate(
    candidate_id: int,
    payload: CandidateDecision,
    request: Request,
    user: CurrentUser = Depends(require_permission("customer:pool_review")),
    session: AsyncSession = Depends(get_db),
):
    """复核一条回收候选。

    **批准执行前会重新检查**：预告发出之后客户如果又有了新跟进、新报价、
    新订单、新回款，会被拦下（要破例必须填原因，会记进审计）。

    单条操作也要**校验数据范围**（第六批审查第 7 条）：列表过滤只解决"看不见"，
    直接拿 id 调接口仍然要拦在本团队范围内。
    """
    from app.modules.settings.model import PublicPoolRecycleCandidate

    row = await session.get(PublicPoolRecycleCandidate, candidate_id)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "该回收候选不存在", 404)
    await svc.assert_candidate_in_scope(session, user, row)
    result = await svc.decide_candidate(
        session,
        candidate=row,
        decision=payload.decision,
        operator_id=user.id,
        note=payload.note,
        source="WEB",
        allow_early=payload.early,
    )
    return ok(result, f"已{result['status_label']}")


@router.post("/public-pool/recycle-candidates/batch-decide")
async def batch_decide_recycle_candidates(
    payload: BatchCandidateDecision,
    request: Request,
    user: CurrentUser = Depends(require_permission("customer:pool_review")),
    session: AsyncSession = Depends(get_db),
):
    """批量复核（返工单 6.3 第 3 条）。

    请求体一次带齐 `candidate_ids` + `decision`（+ `note`/`early`）——
    之前 id 走查询参数、决定走请求体，跟前端的传法正好反着，从来没能调通
    （返修单第六批第 10 条）。

    **逐条处理、逐条报结果**：某一条因为"还没到可回收时间""预告后又有了新履约事项"
    被拦下时，不影响其余的 —— 而且失败的那条**不会被执行**，会原样留在待复核里。

    每条都**校验数据范围**（第六批审查第 7 条）：越界的那条单独记为失败，
    其余照常处理，不会因为一条越界把整批拖停。
    """
    from app.modules.settings.model import PublicPoolRecycleCandidate

    candidate_ids = payload.candidate_ids
    if not candidate_ids:
        raise AppError(ErrorCode.REQUIRED_FIELD_MISSING, "请选择要处理的候选", 422)
    done: list[dict] = []
    failed: list[dict] = []
    for cid in dict.fromkeys(candidate_ids):
        row = await session.get(PublicPoolRecycleCandidate, cid)
        if row is None:
            failed.append({"candidate_id": cid, "reason": "候选不存在", "code": 40401})
            continue
        try:
            await svc.assert_candidate_in_scope(session, user, row)
            result = await svc.decide_candidate(
                session,
                candidate=row,
                decision=payload.decision,
                operator_id=user.id,
                note=payload.note,
                source="WEB",
                allow_early=payload.early,
            )
        except AppError as error:
            failed.append(
                {"candidate_id": cid, "reason": error.message, "code": error.code}
            )
            continue
        done.append({"candidate_id": cid, "status": result["status"]})
    return ok(
        {"done": done, "failed": failed},
        f"已处理 {len(done)} 条" + (f"，{len(failed)} 条未处理" if failed else ""),
    )


class CandidateRestore(BaseModel):
    note: str | None = Field(default=None, max_length=255)


@router.post("/public-pool/recycle-candidates/{candidate_id}/restore")
async def restore_recycle_candidate(
    candidate_id: int,
    payload: CandidateRestore,
    request: Request,
    user: CurrentUser = Depends(require_permission("customer:pool_review")),
    session: AsyncSession = Depends(get_db),
):
    """把已回收的客户交还原负责人。复核权限和数据范围仍适用。"""
    if "admin" not in user.roles and not user.has("customer:pool_restore"):
        raise AppError(ErrorCode.FORBIDDEN, "恢复公海客户需要「恢复公海客户」权限", 403)

    from app.modules.settings.model import PublicPoolRecycleCandidate

    row = await session.get(PublicPoolRecycleCandidate, candidate_id)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "该回收候选不存在", 404)
    await svc.assert_candidate_in_scope(session, user, row)

    result = await svc.restore_candidate(
        session,
        candidate=row,
        operator_id=user.id,
        note=payload.note,
        source="WEB",
    )
    return ok(result, "客户已恢复给原负责人")


@router.get("/task-rules")
async def list_task_rules(
    _: CurrentUser = Depends(require_permission("task:view", "settings:manage")),
    session: AsyncSession = Depends(get_db),
):
    rows = (await session.execute(select(TaskRule).order_by(TaskRule.id.asc()))).scalars().all()
    return ok([serialize_task_rule(row) for row in rows])


@router.post("/task-rules")
async def create_task_rule(
    payload: TaskRuleInput,
    request: Request,
    user: CurrentUser = Depends(require_permission("settings:manage")),
    session: AsyncSession = Depends(get_db),
):
    # 不能写成 TaskRule(**payload.model_dump(), status="active")：
    # TaskRuleInput 自带 status 字段，model_dump() 里已经有它，
    # 再显式传一次会 TypeError: got multiple values for keyword argument 'status'，
    # 直接 500。这个接口此前一直是坏的（没有用例覆盖到）。
    data = payload.model_dump()
    data.setdefault("status", "active")
    if data.get("status") is None:
        data["status"] = "active"
    await svc.lock_task_scan(session)
    row = TaskRule(**data)
    svc.validate_task_rule(row)
    await svc.reject_duplicate_task_rule(session, row)
    session.add(row)
    await session.flush()
    await write_audit(
        session,
        operator_id=user.id,
        action="create",
        business_type="task_rule",
        business_id=row.id,
        after=serialize_task_rule(row),
        ip=client_ip(request),
    )
    await session.commit()
    return ok(serialize_task_rule(row), "规则已创建")


@router.patch("/task-rules/{rule_id}")
async def update_task_rule(
    rule_id: int,
    payload: TaskRuleUpdate,
    request: Request,
    user: CurrentUser = Depends(require_permission("settings:manage")),
    session: AsyncSession = Depends(get_db),
):
    await svc.lock_task_scan(session)
    row = await session.get(TaskRule, rule_id)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "规则不存在", 404)
    before = serialize_task_rule(row)
    changes = payload.model_dump(exclude_unset=True)
    candidate = TaskRule(**{
        "id": row.id,
        **{field: getattr(row, field) for field in TaskRuleInput.model_fields},
        **changes,
    })
    if candidate.status == "active" or {"trigger_type", "trigger_config"} & changes.keys():
        svc.validate_task_rule(candidate)
    await svc.reject_duplicate_task_rule(session, candidate)
    for field, value in changes.items():
        setattr(row, field, value)
    await session.flush()
    await write_audit(
        session,
        operator_id=user.id,
        action="update",
        business_type="task_rule",
        business_id=row.id,
        before=before,
        after=serialize_task_rule(row),
        ip=client_ip(request),
    )
    await session.commit()
    return ok(serialize_task_rule(row), "已保存")


@router.delete("/task-rules/{rule_id}")
async def delete_task_rule(
    rule_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("settings:manage")),
    session: AsyncSession = Depends(get_db),
):
    """删除自动任务规则（03-API §25）。

    规则是配置数据，删掉不会影响已经生成的任务 ——
    `tasks.source_rule_id` 只做溯源，不做外键级联，
    所以这里可以安全地真删，历史任务仍能看出"当初是哪条规则生成的"。
    """
    await svc.lock_task_scan(session)
    row = await session.get(TaskRule, rule_id)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "规则不存在", 404)
    before = serialize_task_rule(row)
    await session.delete(row)
    await write_audit(
        session,
        operator_id=user.id,
        action="delete",
        business_type="task_rule",
        business_id=rule_id,
        before=before,
        ip=client_ip(request),
    )
    await session.commit()
    return ok(None, "规则已删除，已生成的任务不受影响")


@router.post("/tasks/run-auto-rules")
async def run_task_rules(
    user: CurrentUser = Depends(require_permission("settings:manage")),
    session: AsyncSession = Depends(get_db),
):
    """立即按规则生成一次自动任务。审计同样写在 service 内部。"""
    result = await svc.run_auto_tasks(session, user.id)
    return ok(result, f"已生成 {result['created_count']} 条自动任务")


# ---- 编号规则（03-API §36，PRD §2.6 系统管理员能力）-----------------------


async def _rule_with_current(session: AsyncSession, rule: NumberingRule) -> dict:
    moment = now_business()
    key = period_key(rule.reset_period, moment)
    current = (
        await session.execute(
            select(NumberSequence.current_no).where(
                NumberSequence.rule_code == rule.code,
                NumberSequence.period_key == key,
            )
        )
    ).scalar_one_or_none()
    return serialize_rule(rule, key, int(current) if current is not None else None, now=moment)


@router.get("/numbering-rules")
async def list_numbering_rules(
    _: CurrentUser = Depends(require_permission("settings:manage")),
    session: AsyncSession = Depends(get_db),
):
    """编号规则列表，附带"下一个号长什么样"的预览。"""
    rows = (
        await session.execute(select(NumberingRule).order_by(NumberingRule.id.asc()))
    ).scalars().all()
    return ok([await _rule_with_current(session, row) for row in rows])


@router.post("/numbering-rules")
async def create_numbering_rule(
    payload: NumberingRuleCreate,
    request: Request,
    user: CurrentUser = Depends(require_permission("settings:manage")),
    session: AsyncSession = Depends(get_db),
):
    if payload.reset_period not in RESET_PERIODS:
        raise AppError(
            ErrorCode.PARAM_ERROR,
            f"重置周期只能是 {list(RESET_PERIODS)} 之一",
            422,
        )
    if payload.seq_length < 1 or payload.seq_length > 12:
        raise AppError(ErrorCode.PARAM_ERROR, "流水位数应在 1~12 之间", 422)
    existing = (
        await session.execute(
            select(NumberingRule).where(NumberingRule.code == payload.code)
        )
    ).scalars().first()
    if existing is not None:
        raise AppError(ErrorCode.DUPLICATE, f"编号规则 {payload.code} 已存在", 409)

    row = NumberingRule(**payload.model_dump())
    validate_rule_period(row)
    preview = await _rule_with_current(session, row)
    validate_rule_length(row, preview["current_no"])
    session.add(row)
    try:
        await session.flush()
    except IntegrityError:
        # B23-05：并发同 code 撞唯一键 → 409，不让它变 500
        raise AppError(ErrorCode.DUPLICATE, f"编号规则 {payload.code} 已存在", 409)
    await write_audit(
        session,
        operator_id=user.id,
        action="create",
        business_type="numbering_rule",
        business_id=row.id,
        after=await _rule_with_current(session, row),
        ip=client_ip(request),
    )
    await session.commit()
    return ok(await _rule_with_current(session, row), "规则已创建")


@router.patch("/numbering-rules/{rule_id}")
async def update_numbering_rule(
    rule_id: int,
    payload: NumberingRuleUpdate,
    request: Request,
    user: CurrentUser = Depends(require_permission("settings:manage")),
    session: AsyncSession = Depends(get_db),
):
    """改编号规则。

    已经发出的单号**不会**被改写（历史数据保持原样），
    改规则只影响之后新生成的号 —— 这是刻意的：
    改一条规则就把历史单号一起改掉，对账时会灾难性。
    """
    # B23-05：锁内读-改-写，防并发改同一规则丢更新
    row = (
        await session.execute(
            select(NumberingRule).where(NumberingRule.id == rule_id).with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "编号规则不存在", 404)

    data = payload.model_dump(exclude_unset=True)
    for field, label in {
        "name": "规则名称", "prefix": "前缀", "date_format": "日期格式",
        "seq_length": "流水位数", "reset_period": "重置周期", "enabled": "启用状态",
    }.items():
        if field in data and data[field] is None:
            raise AppError(ErrorCode.PARAM_ERROR, f"{label}不能为 null", 422)
    if "reset_period" in data and data["reset_period"] not in RESET_PERIODS:
        raise AppError(
            ErrorCode.PARAM_ERROR, f"重置周期只能是 {list(RESET_PERIODS)} 之一", 422
        )
    if data.get("seq_length") is not None and not 1 <= data["seq_length"] <= 12:
        raise AppError(ErrorCode.PARAM_ERROR, "流水位数应在 1~12 之间", 422)

    before = await _rule_with_current(session, row)
    candidate = NumberingRule(**{
        **{field: getattr(row, field) for field in NumberingRuleCreate.model_fields},
        **data,
    })
    if candidate.enabled or {"date_format", "reset_period"} & data.keys():
        validate_rule_period(candidate)
    preview = await _rule_with_current(session, candidate)
    validate_rule_length(candidate, preview["current_no"])
    for field, value in data.items():
        setattr(row, field, value)
    await session.flush()
    await write_audit(
        session,
        operator_id=user.id,
        action="update",
        business_type="numbering_rule",
        business_id=row.id,
        before=before,
        after=await _rule_with_current(session, row),
        ip=client_ip(request),
    )
    await session.commit()
    return ok(await _rule_with_current(session, row), "已保存，仅影响之后新生成的单号")


# ---- 字典（03-API §36）---------------------------------------------------


def serialize_dictionary(row: DictionaryItem) -> dict:
    label = row.label
    if row.type == "customer_level" and row.code in LEVEL_NAMES:
        if label in {row.code, f"{row.code}级", f"{row.code} 级", f"{row.code} 级客户", f"{row.code}级客户"}:
            label = LEVEL_NAMES[row.code]
    return {
        "id": row.id,
        "type": row.type,
        "code": row.code,
        "label": label,
        "sort_no": row.sort_no,
        "enabled": row.enabled,
        "remark": row.remark,
    }


@router.get("/dictionaries")
async def list_dictionaries(
    type: str | None = None,
    enabled_only: bool = False,
    _: CurrentUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
):
    """字典列表。不传 type 返回全部；界面下拉传 type + enabled_only=true。

    权限只要求登录：这些是下拉选项数据，业务员建单时也要读。
    """
    stmt = select(DictionaryItem).where(
        (DictionaryItem.type != "customer_level") | (DictionaryItem.code != "D")
    )
    if type:
        stmt = stmt.where(DictionaryItem.type == type)
    if enabled_only:
        stmt = stmt.where(DictionaryItem.enabled.is_(True))
    rows = (
        await session.execute(stmt.order_by(DictionaryItem.type, DictionaryItem.sort_no, DictionaryItem.id))
    ).scalars().all()
    return ok([serialize_dictionary(row) for row in rows])


@router.post("/dictionaries")
async def create_dictionary(
    payload: DictionaryItemCreate,
    request: Request,
    user: CurrentUser = Depends(require_permission("settings:manage")),
    session: AsyncSession = Depends(get_db),
):
    existing = (
        await session.execute(
            select(DictionaryItem).where(
                DictionaryItem.type == payload.type, DictionaryItem.code == payload.code
            )
        )
    ).scalars().first()
    if existing is not None:
        raise AppError(
            ErrorCode.DUPLICATE, f"{payload.type} 下已有编码 {payload.code}", 409
        )
    row = DictionaryItem(**payload.model_dump())
    session.add(row)
    try:
        await session.flush()
    except IntegrityError:
        raise AppError(ErrorCode.DUPLICATE, f"{payload.type} 下已有编码 {payload.code}", 409)
    await write_audit(
        session,
        operator_id=user.id,
        action="create",
        business_type="dictionary",
        business_id=row.id,
        after=serialize_dictionary(row),
        ip=client_ip(request),
    )
    await session.commit()
    return ok(serialize_dictionary(row), "字典项已创建")


@router.patch("/dictionaries/{item_id}")
async def update_dictionary(
    item_id: int,
    payload: DictionaryItemUpdate,
    request: Request,
    user: CurrentUser = Depends(require_permission("settings:manage")),
    session: AsyncSession = Depends(get_db),
):
    row = await session.get(DictionaryItem, item_id)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "字典项不存在", 404)
    before = serialize_dictionary(row)
    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(row, field, value)
    await session.flush()
    await write_audit(
        session,
        operator_id=user.id,
        action="update",
        business_type="dictionary",
        business_id=row.id,
        before=before,
        after=serialize_dictionary(row),
        ip=client_ip(request),
    )
    await session.commit()
    return ok(serialize_dictionary(row), "已保存")


# ---- 客户等级（03-API §36）-----------------------------------------------

CUSTOMER_LEVEL_TYPE = "customer_level"
PRODUCT_CATEGORY_TYPE = "product_category"
PRODUCT_STYLE_CATEGORY_TYPE = "product_style_category"

DICTIONARY_TYPE_LABELS = {
    CUSTOMER_LEVEL_TYPE: "客户等级",
    PRODUCT_CATEGORY_TYPE: "产品大类",
    PRODUCT_STYLE_CATEGORY_TYPE: "款式分类",
}


async def _product_dictionary_references(
    session: AsyncSession, type_: str, code: str
) -> int:
    """产品分类的引用数。

    产品删除是软删除、可从回收站恢复，所以**连回收站里的产品也一起算**；
    否则删掉分类后，恢复一个旧产品就会留下找不到显示名的编码。
    """
    from app.modules.product.model import Product

    column = (
        Product.product_category_code
        if type_ == PRODUCT_CATEGORY_TYPE
        else Product.style_category_code
    )
    return int(
        await session.scalar(select(func.count(Product.id)).where(column == code))
        or 0
    )


async def _customer_level_references(session: AsyncSession, code: str) -> list[str]:
    from app.modules.approval.model import ApprovalRule, ApprovalRuleVersion
    from app.modules.customer.model import Customer
    from app.modules.pricing.model import PriceRule
    from app.modules.quote.model import QuoteItem
    from app.modules.settings.model import PublicPoolRecycleCandidate

    references = []
    for label, column in (
        ("客户档案", Customer.level),
        ("报价明细", QuoteItem.customer_level_snapshot),
        ("等级价规则", PriceRule.customer_level),
        ("公海回收规则", PublicPoolRule.level),
        ("公海回收记录", PublicPoolRecycleCandidate.level),
    ):
        if await session.scalar(select(column).where(column == code).limit(1)) is not None:
            references.append(label)

    task_configs = await session.scalars(
        select(TaskRule.trigger_config).where(TaskRule.trigger_type == "customer_silent")
    )
    for config in task_configs:
        levels = (config or {}).get("levels") or ["A"]
        if isinstance(levels, list) and code in levels:
            references.append("自动任务规则")
            break

    def uses_level(conditions) -> bool:
        for condition in conditions or []:
            if not isinstance(condition, dict) or condition.get("field") != "customer_level":
                continue
            value = condition.get("value")
            if value == code or (isinstance(value, list) and code in value):
                return True
        return False

    approval_conditions = await session.scalars(select(ApprovalRule.conditions))
    if any(uses_level(conditions) for conditions in approval_conditions):
        references.append("报价审批规则")
    approval_versions = await session.scalars(select(ApprovalRuleVersion.payload))
    if any(uses_level((payload or {}).get("conditions")) for payload in approval_versions):
        references.append("审批规则历史版本")
    return references


@router.delete("/dictionaries/{item_id}")
async def delete_dictionary(
    item_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("settings:manage")),
    session: AsyncSession = Depends(get_db),
):
    row = await session.get(DictionaryItem, item_id, with_for_update=True)
    if row is None or row.type not in DICTIONARY_TYPE_LABELS:
        raise AppError(ErrorCode.NOT_FOUND, "字典项不存在", 404)

    type_label = DICTIONARY_TYPE_LABELS[row.type]
    if row.enabled:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, f"请先停用该{type_label}", 409)

    if row.type == CUSTOMER_LEVEL_TYPE:
        references = await _customer_level_references(session, row.code)
        if references:
            raise AppError(
                ErrorCode.VERSION_CONFLICT,
                f"该等级已被{'、'.join(references)}引用，无法删除",
                409,
            )
    else:
        reference_count = await _product_dictionary_references(session, row.type, row.code)
        if reference_count:
            raise AppError(
                ErrorCode.VERSION_CONFLICT,
                f"该{type_label}仍被 {reference_count} 个产品使用（含回收站），"
                "请先在产品中心改掉这些产品的分类",
                409,
            )

    before = serialize_dictionary(row)
    await session.delete(row)
    await write_audit(
        session,
        operator_id=user.id,
        action="delete",
        business_type="dictionary",
        business_id=item_id,
        before=before,
        ip=client_ip(request),
    )
    await session.commit()
    return ok(None, "字典项已删除")


@router.get("/customer-levels")
async def list_customer_levels(
    enabled_only: bool = False,
    _: CurrentUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
):
    stmt = select(DictionaryItem).where(
        DictionaryItem.type == CUSTOMER_LEVEL_TYPE, DictionaryItem.code != "D",
    )
    if enabled_only:
        stmt = stmt.where(DictionaryItem.enabled.is_(True))
    rows = (
        await session.execute(stmt.order_by(DictionaryItem.sort_no, DictionaryItem.id))
    ).scalars().all()
    return ok([serialize_dictionary(row) for row in rows])


@router.post("/customer-levels")
async def create_customer_level(
    payload: CustomerLevelCreate,
    request: Request,
    user: CurrentUser = Depends(require_permission("settings:manage")),
    session: AsyncSession = Depends(get_db),
):
    existing = (
        await session.execute(
            select(DictionaryItem).where(
                DictionaryItem.type == CUSTOMER_LEVEL_TYPE,
                DictionaryItem.code == payload.code,
            )
        )
    ).scalars().first()
    if existing is not None:
        raise AppError(ErrorCode.DUPLICATE, f"客户等级 {payload.code} 已存在", 409)
    row = DictionaryItem(
        type=CUSTOMER_LEVEL_TYPE,
        code=payload.code,
        label=payload.name,
        sort_no=payload.sort_no,
        enabled=payload.enabled,
        remark=payload.remark,
    )
    session.add(row)
    try:
        await session.flush()
    except IntegrityError:
        raise AppError(ErrorCode.DUPLICATE, f"客户等级 {payload.code} 已存在", 409)
    await write_audit(
        session,
        operator_id=user.id,
        action="create",
        business_type="customer_level",
        business_id=row.id,
        after=serialize_dictionary(row),
        ip=client_ip(request),
    )
    await session.commit()
    return ok(serialize_dictionary(row), "客户等级已创建")


@router.patch("/customer-levels/{level_id}")
async def update_customer_level(
    level_id: int,
    payload: CustomerLevelUpdate,
    request: Request,
    user: CurrentUser = Depends(require_permission("settings:manage")),
    session: AsyncSession = Depends(get_db),
):
    row = await session.get(DictionaryItem, level_id)
    if row is None or row.type != CUSTOMER_LEVEL_TYPE:
        raise AppError(ErrorCode.NOT_FOUND, "客户等级不存在", 404)
    before = serialize_dictionary(row)
    data = payload.model_dump(exclude_unset=True)
    if data.get("name") is not None:
        row.label = data["name"]
    for field in ("sort_no", "enabled", "remark"):
        if data.get(field) is not None:
            setattr(row, field, data[field])
    await session.flush()
    await write_audit(
        session,
        operator_id=user.id,
        action="update",
        business_type="customer_level",
        business_id=row.id,
        before=before,
        after=serialize_dictionary(row),
        ip=client_ip(request),
    )
    await session.commit()
    return ok(serialize_dictionary(row), "已保存")


@router.post("/customer-levels/unrated/rules")
async def save_unrated_rules(
    payload: "UnratedRulesInput",
    request: Request,
    user: CurrentUser = Depends(require_permission("settings:manage")),
    session: AsyncSession = Depends(get_db),
):
    """未配置就不开启；管理员显式保存后才建立未分级专用规则。"""
    await svc.lock_task_scan(session)
    pool = (await session.execute(select(PublicPoolRule).where(PublicPoolRule.level == "UNRATED")
                .order_by(PublicPoolRule.enabled.desc(), PublicPoolRule.id).limit(1)
                .with_for_update().execution_options(populate_existing=True))).scalars().first()
    task = (await session.execute(select(TaskRule).where(TaskRule.code == "customer_unrated_silent")
                .with_for_update().execution_options(populate_existing=True))).scalars().first()
    if payload.recycle_enabled:
        await _reject_pool_rule_conflict(session, level="UNRATED", rule_id=pool.id if pool else None)
    reminder_action = {"title": "未分级客户久未联系，请跟进并了解客户后评级", "type": "followup"}
    if payload.reminder_enabled:
        await svc.reject_duplicate_task_rule(session, TaskRule(
            id=task.id if task else None, status="active", trigger_type="customer_silent",
            trigger_config={"levels": ["UNRATED"]},
            action_config=reminder_action,
        ))
    if pool is not None or payload.recycle_days is not None:
        before = serialize_pool_rule(pool) if pool else None
        if pool is None:
            pool = PublicPoolRule(level="UNRATED", days=payload.recycle_days,
                                  enabled=False, remark="未分级客户独立回收规则")
            session.add(pool)
        if payload.recycle_days is not None:
            pool.days = payload.recycle_days
        pool.enabled = payload.recycle_enabled
        await session.flush()
        await write_audit(session, operator_id=user.id, action="update" if before else "create",
                          business_type="public_pool_rule", business_id=pool.id, before=before,
                          after=serialize_pool_rule(pool), ip=client_ip(request))
    if task is not None or payload.reminder_days is not None:
        before = serialize_task_rule(task) if task else None
        if task is None:
            task = TaskRule(code="customer_unrated_silent", name="未分级客户久未联系提醒",
                            trigger_type="customer_silent", status="inactive")
            session.add(task)
        config = dict(task.trigger_config or {})
        if payload.reminder_days is not None:
            config["days"] = payload.reminder_days
        config["levels"] = ["UNRATED"]
        task.trigger_config = config
        task.action_config = reminder_action
        task.status = "active" if payload.reminder_enabled else "inactive"
        await session.flush()
        await write_audit(session, operator_id=user.id, action="update" if before else "create",
                          business_type="task_rule", business_id=task.id, before=before,
                          after=serialize_task_rule(task), ip=client_ip(request))
    await session.commit()
    return ok({"reminder": serialize_task_rule(task) if task else None,
               "recycle": serialize_pool_rule(pool) if pool else None}, "未分级规则已保存")
