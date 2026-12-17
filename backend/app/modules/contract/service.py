"""合同文档台账：上传原件、签署/作废、替代关系与提醒（系统模板生成已删除）。"""

import hashlib
import json
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import func, or_, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.textfit import fit_column
from app.core.draft_visibility import draft_scope
from app.core.errors import AppError, ErrorCode
from app.core.timebase import business_day_end, today_business
from app.core.response import paginate
from app.modules.user.model import User
from app.modules.contract.model import (
    DOC_STATUS_LABEL,
    DOC_TYPE_LABEL,
    ContractDocument,
    ContractMediaLink,
    ContractTemplate,
)
from app.modules.customer.model import Customer
from app.modules.file.model import BusinessFile, FileRecord
from app.modules.order.model import SalesOrder
from app.modules.quote.model import Quote, QuoteVersion

#: 模板库里的原文件挂在这个"业务对象"下（business_files.business_type）。
#: 它指向一行 `contract_templates`，可见性与权限判据登记在 file/access.py。
TEMPLATE_FILE_BUSINESS_TYPE = "contract_template"
TEMPLATE_FILE_CATEGORY = "template"

def _request_fingerprint(payload) -> str:
    """合同上传幂等键对应的完整业务请求指纹。

    只用 customer 会把同一把键换订单、报价版本或附加字段的请求错误地回放成
    旧合同。指纹放进上传快照的内部字段，不新增迁移，且不暴露给前端。
    """
    data = payload.model_dump(mode="json", exclude={"request_key"})
    if data.get("ledger_export_id") is None:
        data.pop("ledger_export_id", None)
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


#: 生成时会被**后端改写**的请求字段。
#:
#: - `quote_id` / `quote_version_id`：只选订单时由 `order.quote_version_id` 带出，
#:   也可以由版本反推报价单；
#: - `title`：不传（或传 null）时生成「销售合同-客户名」这种默认标题。
#:
#: 旧合同拿请求现值比库里值时必须跳过这几个：客户端**无法区分**
#: "传 null 让后端补全"与"不传"，补全后的值本来就不等于请求原值。
_AUTO_FILLED_FIELDS = frozenset({"quote_id", "quote_version_id", "title"})

#: 旧合同能逐字段比较的字段（模型上确实有对应快照列）。
_ECHO_COMPARABLE = (
    "order_id",
    "quote_id",
    "quote_version_id",
    "title",
    "expiry_date",
    "effective_date",
    "parent_id",
)


def _request_echo(payload) -> dict:
    """客户端当初提交的原值（只留参与比较的字段），**JSON 可序列化**。

    不带 `request_key`：它已经被幂等分支用掉了，且同一把键本来就是前提。

    ⚠️ 必须走 `model_dump(mode="json")`：`filled_data` 是 JSON 列，
    直接塞 `date` 对象会在 flush 时报
    `TypeError: Object of type date is not JSON serializable`（实测 500）。
    """
    dumped = payload.model_dump(mode="json")
    return {field: dumped[field] for field in _ECHO_COMPARABLE if field in payload.model_fields_set}


def _request_values(payload) -> dict:
    """参与比较时**请求侧**的取值：只含本次请求**明确提交过**的字段。

    键集与 `_request_echo` 完全一致（两边都只收 `model_fields_set` 里的字段），
    所以可以直接逐键比较，不会因为"一边有键一边没有"而误判。

    ⚠️ 必须走 `model_dump(mode="json")`，不能用 `getattr(payload, field)`：
    后者拿到的是 `date` 对象，而回显里存的是 `"2026-11-01"` 字符串 ——
    **字符串永远不等于 date**，内容完全相同的重试会被误判成冲突
    （比 500 更隐蔽：只在"日期非空"时出现）。
    """
    dumped = payload.model_dump(mode="json")
    return {field: dumped.get(field) for field in _ECHO_COMPARABLE if field in payload.model_fields_set}


async def _header_snapshot(
    session: AsyncSession, *, customer, order, quote, quote_version, our_company: str | None = None
) -> dict:
    """生成时的抬头快照（存进 filled_data 的 `_header` 键）。

    含：公司名、客户名、关联的订单号 / 报价号 / 报价版本号。

    公司名优先用经办人这次填写的「我方主体」；没填才回落到系统设置里的默认抬头。
    2026-11-13 已确认签约主体由经办人填写，上传合同再拿全局默认值会显示成
    「未设置公司抬头」，与发起 OA 时填的内容对不上。

    存它就是为了"历史原件下载出来和当初一模一样"：客户改名、公司换抬头、
    报价后来出了 V2，都不该让已经发出去的那份合同跟着变。
    下载与打印统一走 `_header`；老数据（本批之前生成的）没有这个键，回落到实时查询。
    """
    from app.modules.settings import service as settings_service

    entered = (our_company or "").strip()
    return {
        "company_name": entered or await settings_service.get_text(session, "company_name", "text", ""),
        "customer_name": customer.name,
        "order_no": order.order_no if order is not None else None,
        "quote_no": quote.quote_no if quote is not None else None,
        "quote_version_no": getattr(quote_version, "version_no", None),
    }


def serialize_template(
    template: ContractTemplate, *, is_current: bool = False, file: FileRecord | None = None
) -> dict:
    return {
        "id": template.id,
        "doc_type": template.doc_type,
        "doc_type_label": DOC_TYPE_LABEL.get(template.doc_type, template.doc_type),
        "name": template.name,
        "version": template.version,
        "body": template.body,
        "enabled": template.enabled,
        "is_current": is_current,
        "created_at": template.created_at,
        # 上传人：合同资料库/培训资料库据此决定“本人或管理员才能删/恢复”。
        "created_by": template.created_by,
        # 模板库的原文件；历史"文本模板"没有文件，为 None。
        "file": None if file is None else {
            "file_id": file.id,
            "file_name": file.file_name,
            "mime_type": file.mime_type,
            "size": file.size,
            "uploaded_at": file.created_at,
        },
    }


def serialize_document(
    doc: ContractDocument,
    *,
    customer_name: str | None = None,
    parent_doc_no: str | None = None,
    media_link_count: int = 0,
) -> dict:
    filled = doc.filled_data or {}
    header = filled.get("_header") or {}
    return {
        "id": doc.id,
        "doc_no": doc.doc_no,
        "ledger_number": filled.get("_ledger_number"),
        "doc_type": doc.doc_type,
        "doc_type_label": DOC_TYPE_LABEL.get(doc.doc_type, doc.doc_type),
        "title": doc.title,
        "customer_id": doc.customer_id,
        # 台账上显示**当前**客户名（改了名要在台账里找得到）；
        # 下载出来的原件走 header 快照，两者故意不同，见 service._header_snapshot。
        "customer_name": customer_name or header.get("customer_name"),
        # 签署回传视频（存在 NAS，库里只存链接）的条数：台账据此标出"这单有视频"。
        # 详情页读的是 media_links 明细，这里的数字只给列表用。
        "media_link_count": media_link_count,
        "order_id": doc.order_id,
        "quote_id": doc.quote_id,
        "quote_version_id": doc.quote_version_id,
        "quote_version_no": header.get("quote_version_no"),
        "content_snapshot": doc.content_snapshot,
        "filled_data": ({key: value for key, value in filled.items()
                         if key != "_supersession_task_states"} if doc.filled_data is not None else None),
        "source_type": filled.get("_source_type", "crm_template"),
        "original_file_id": filled.get("_original_file_id"),
        "contract_origin": filled.get("_contract_origin"),
        "our_company": filled.get("_our_company"),
        "counterparty_name": filled.get("_counterparty_name"),
        "contract_origin_label": {"company": "我方合同", "customer": "客户合同"}.get(filled.get("_contract_origin"), "来源未标注"),
        "dingtalk_oa": filled.get("_dingtalk_oa"),
        # 抬头快照（生成时的公司名/客户名/单号）：详情页据此说明"当时是以谁的名义出的"
        "header_snapshot": header or None,
        "status": doc.status,
        "status_label": DOC_STATUS_LABEL.get(doc.status, doc.status),
        "expiry_date": doc.expiry_date,
        "effective_date": doc.effective_date,
        "parent_id": doc.parent_id,
        # 关系链往上一级：这份是补充/续签谁来的。界面据此显示"基于 CTxxx"，
        # 没有它就只能看到一个孤零零的 parent_id（审查阶段 C 第 5 点）。
        "parent_doc_no": parent_doc_no,
        "signed_at": doc.signed_at,
        "void_reason": doc.void_reason,
        "deleted_at": doc.deleted_at,
        "created_at": doc.created_at,
    }


async def _next_template_version(session: AsyncSession, doc_type: str, name: str) -> int:
    """下一个版本号 = 同类型同名里最大的版本 + 1。

    **连软删的行一起看**（不加 `deleted_at IS NULL`）：版本号是永久标识，
    软删一行不该把它的号腾出来——否则下一个新建的会顶用同一个号，
    同一个「v2」先后指向两份不同正文，(类型,名称,版本) 的唯一约束也会直接冲突。
    """
    latest = (
        await session.execute(
            select(ContractTemplate.version)
            .where(
                ContractTemplate.doc_type == doc_type,
                ContractTemplate.name == name,
            )
            .order_by(ContractTemplate.version.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return 1 if latest is None else latest + 1


async def create_file_template(
    session: AsyncSession, *, payload, user_id: int
) -> tuple[ContractTemplate, FileRecord, bool]:
    """保存一版**资料文件**（2026-11-25：文档管理里的「资料库」入口）。

    与已删除的文本模板生成刻意分开：
    - 正文留空、`enabled=False`：`create_document` 只认启用中的模板，
      资料文件即使被直接选中也生成不出一份空白合同；
    - 同一份文件重复提交（连点 / 网络重试）直接返回已挂的那一版，
      台账上不出现两个内容完全相同的版本。

    返回 `(资料, 原文件, 是否新建)`；"是否新建"给调用方决定要不要写审计。
    """
    doc_type = payload.doc_type if payload.doc_type in DOC_TYPE_LABEL else "contract"
    name = payload.name.strip()
    if not name:
        raise AppError(ErrorCode.REQUIRED_FIELD_MISSING, "请填写资料名称", 422)
    # 锁住文件行再判"是否已挂载"：两个人同时把同一份文件存资料时，
    # 后到的那个等前者提交后能看到资料关联，走后面的幂等分支，而不是各建一版。
    file_row = (
        await session.execute(
            select(FileRecord).where(FileRecord.id == payload.file_id).with_for_update()
        )
    ).scalars().first()
    if file_row is None:
        raise AppError(ErrorCode.NOT_FOUND, "资料文件不存在，请重新上传", 404)
    # 资料挂上后对**所有有订单查看权的人**可见（见 file/access.py 的
    # NO_OWNER_MODELS）。所以只认"本人刚上传、还没挂到业务数据上"的文件：
    # 否则有资料维护权的人可以把别人的签署件/凭证翻出来挂成资料，等于把
    # 一份受数据范围保护的文件转成全员可下载 —— 典型的横向越权。
    if file_row.uploaded_by != user_id:
        raise AppError(
            ErrorCode.FORBIDDEN, "只能把自己刚上传的文件存为资料", 403
        )
    suffix = file_row.file_name.rsplit(".", 1)[-1].lower() if "." in file_row.file_name else ""
    # 合同模板只收可打印、可归档的 PDF/Word；培训资料允许 PPT/Excel 等内部课件，
    # 但仍拒绝 HTML/SVG 这类下载后可能被浏览器当网页执行的文件。
    training_suffixes = {
        "pdf", "doc", "docx", "ppt", "pptx", "xls", "xlsx",
        "txt", "md", "csv", "png", "jpg", "jpeg", "webp", "zip",
    }
    allowed_suffixes = training_suffixes if doc_type == "training" else {"pdf", "doc", "docx"}
    if suffix not in allowed_suffixes:
        if doc_type == "training":
            raise AppError(
                ErrorCode.PARAM_ERROR,
                "培训资料支持 PDF / Word / PPT / Excel / 图片 / 文本 / ZIP 文件",
                422,
            )
        raise AppError(ErrorCode.PARAM_ERROR, "资料只支持 PDF / Word 文件", 422)
    existing_links = (
        await session.execute(
            select(BusinessFile).where(BusinessFile.file_id == file_row.id)
        )
    ).scalars().all()
    template_links = [
        link for link in existing_links
        if link.business_type == TEMPLATE_FILE_BUSINESS_TYPE
    ]
    if len(template_links) != len(existing_links):
        raise AppError(
            ErrorCode.PARAM_ERROR,
            "这份文件已经挂在业务数据上，不能再存为资料；请重新上传一份资料文件",
            422,
        )
    existing_link = template_links[0] if template_links else None
    if existing_link is not None:
        template = await session.get(ContractTemplate, existing_link.business_id)
        # 同一个文件不能既当培训资料又当合同模板：两种资料的可见范围、
        # 生命周期和回收站入口都不同。发现类型不一致时要求重新上传，
        # 而不是把培训资料原样返回成一份“合同模板”。
        if template is not None and template.doc_type != doc_type:
            raise AppError(
                ErrorCode.PARAM_ERROR,
                "这份文件已经存为其他类型的资料，请重新上传一份",
                422,
            )
        if template is not None and template.deleted_at is None:
            return template, file_row, False
    for _ in range(3):
        version = await _next_template_version(session, doc_type, name)
        try:
            # 保存点：撞唯一约束时只回滚这一次插入，外层事务还能继续用
            async with session.begin_nested():
                template = ContractTemplate(
                    doc_type=doc_type,
                    name=name,
                    version=version,
                    body="",
                    enabled=False,
                    created_by=user_id,
                    created_at=datetime.now(UTC),
                )
                session.add(template)
                await session.flush()
                session.add(
                    BusinessFile(
                        business_type=TEMPLATE_FILE_BUSINESS_TYPE,
                        business_id=template.id,
                        file_id=file_row.id,
                        # 培训资料单独一个类别：回收站、原件保护和审计都能按类别分开看。
                        category="training" if doc_type == "training" else TEMPLATE_FILE_CATEGORY,
                    )
                )
                await session.flush()
        except IntegrityError:
            continue
        return template, file_row, True
    raise AppError(
        ErrorCode.STATUS_NOT_ALLOWED,
        "模板版本号连续冲突，请重试；若反复出现请检查是否有同名模板在被批量创建",
        409,
    )


async def list_templates(session: AsyncSession, doc_type: str | None = None) -> list[dict]:
    """资料文件列表。

    `doc_type=None` 是合同资料库的默认口径：**排除培训资料**，避免培训资料
    出现在合同模板页。资料库页面显式传 `doc_type="training"`。
    """
    stmt = (
        select(ContractTemplate)
        .where(ContractTemplate.deleted_at.is_(None))
        .order_by(
            ContractTemplate.doc_type, ContractTemplate.name, ContractTemplate.version.desc()
        )
    )
    if doc_type is None:
        stmt = stmt.where(ContractTemplate.doc_type != "training")
    else:
        stmt = stmt.where(ContractTemplate.doc_type == doc_type)
    rows = (await session.execute(stmt)).scalars().all()
    current_keys = {
        (t.doc_type, t.name): max(
            x.version for x in rows if x.doc_type == t.doc_type and x.name == t.name
        )
        for t in rows
    }
    # 模板库原文件：一次查完当前所有模板的挂载，避免逐行 N+1。
    # 同一模板理论上只挂一份文件；万一历史上有多次挂载，取最新的一条。
    files: dict[int, FileRecord] = {}
    if rows:
        links = (
            await session.execute(
                select(BusinessFile.business_id, FileRecord)
                .join(FileRecord, FileRecord.id == BusinessFile.file_id)
                .where(
                    BusinessFile.business_type == TEMPLATE_FILE_BUSINESS_TYPE,
                    BusinessFile.business_id.in_([t.id for t in rows]),
                )
                .order_by(BusinessFile.id.desc())
            )
        ).all()
        for business_id, file_row in links:
            files.setdefault(business_id, file_row)
    return [
        serialize_template(
            t,
            is_current=current_keys.get((t.doc_type, t.name)) == t.version,
            file=files.get(t.id),
        )
        for t in rows
    ]


async def soft_delete_template(
    session: AsyncSession,
    template_id: int,
    *,
    user_id: int,
    is_admin: bool,
    doc_types: set[str],
) -> ContractTemplate:
    """把一份资料文件移入回收站（软删，不动物理文件）。

    资料文件对全公司可见，删除权不能只按模块写权限放开：有订单维护权的人很多，
    随手删掉别人整理的培训课件是不可逆的协作破坏。这里只允许**上传本人**或管理员
    删除；其他人要删，先找管理员。删除后文件仍留在磁盘上，回收站恢复时直接用原文件，
    不会出现“恢复了但文件已经没了”的空记录。
    """
    template = (
        await session.execute(
            select(ContractTemplate)
            .where(ContractTemplate.id == template_id)
            .with_for_update()
        )
    ).scalars().first()
    if template is None or template.deleted_at is not None or template.doc_type not in doc_types:
        raise AppError(ErrorCode.NOT_FOUND, "资料不存在或已经删除", 404)
    if template.created_by != user_id and not is_admin:
        raise AppError(ErrorCode.FORBIDDEN, "只能删除自己上传的资料；其他人的资料请联系管理员", 403)
    template.deleted_at = datetime.now(UTC)
    await session.flush()
    return template


async def restore_template(
    session: AsyncSession,
    template_id: int,
    *,
    user_id: int,
    is_admin: bool,
    doc_types: set[str],
) -> ContractTemplate:
    """从回收站恢复一份资料文件。权限与删除同一档：本人或管理员。"""
    template = (
        await session.execute(
            select(ContractTemplate)
            .where(ContractTemplate.id == template_id)
            .with_for_update()
        )
    ).scalars().first()
    if template is None or template.doc_type not in doc_types:
        raise AppError(ErrorCode.NOT_FOUND, "资料不存在", 404)
    if template.deleted_at is None:
        return template
    if template.created_by != user_id and not is_admin:
        raise AppError(ErrorCode.FORBIDDEN, "只能恢复自己上传的资料；其他人的资料请联系管理员", 403)
    template.deleted_at = None
    await session.flush()
    return template


async def generate_document(
    session: AsyncSession, *, payload, user_id: int
) -> tuple[ContractDocument, bool]:
    """创建合同记录：**只接受上传的原文件**，不再按模板生成正文。

    返回 `(文档, 是不是重复请求)`。`request_key` 命中已有文档时直接返回那一份、
    不再新建——网络重试和连点两次都不该在台账上留下两份一模一样的合同
    （两份还各有一个 doc_no，事后分不清哪份有效）。
    """
    request_fingerprint = _request_fingerprint(payload)
    if payload.request_key:
        # 先拿 advisory lock 再查：连点 / 网络重发会让两个请求同时越过"查不到"这一句，
        # 后者 INSERT 时撞 request_key 唯一约束、被错误兜底成 500（而不是"返回原来那份"）。
        # 与 order/drafts.py 的幂等写法保持一致。
        import hashlib

        from sqlalchemy import text as _text

        # SQLite（内存测试/本地开发）没有 PostgreSQL advisory lock；请求键的
        # 唯一约束仍负责兜底，生产 PostgreSQL 才启用事务锁来串行化重试。
        try:
            dialect = session.get_bind().dialect.name
        except Exception:  # noqa: BLE001
            dialect = ""
        if dialect == "postgresql":
            await session.execute(
                _text("SELECT pg_advisory_xact_lock(:key)"),
                {
                    "key": int.from_bytes(
                        hashlib.sha256(f"contract-doc:{payload.request_key}".encode()).digest()[:8],
                        "big",
                        signed=True,
                    )
                },
            )
        replayed = (
            await session.execute(
                select(ContractDocument).where(
                    ContractDocument.request_key == payload.request_key,
                    ContractDocument.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if replayed is not None:
            # 命中幂等键，但这一份不是本次要生成的那份：说明编号被复用/猜到了。
            # 直接返回它等于把**别人客户的合同快照**交给调用方——路由层的范围校验
            # 只针对本次请求里的客户，管不到被返回的这一份。键相同内容不同一律拒绝。
            stored_fingerprint = (replayed.filled_data or {}).get("_request_fingerprint")
            if stored_fingerprint is not None and stored_fingerprint != request_fingerprint:
                raise AppError(
                    ErrorCode.PARAM_ERROR, "该请求编号已用于不同内容的合同，请换一个编号", 409
                )
            # 没有指纹的文档只能逐字段比。这里有**两个坑**，都不是靠直觉能对的：
            #
            # ❶ 判据是 `model_fields_set`，不是 `payload.x is not None`。
            #    可选字段不传时模型给默认值 None，拿默认值反推请求内容会把
            #    旧的 `title=None` 误判成冲突；而**显式传 null 是一次真实意图**，必须比。
            #    （`is not None` 把两者混成一种：旧合同到期日 11-01、显式传
            #    `expiry_date: null` 会被静默回放 —— 复核 2026-10-10 抓到的就是这条。）
            #
            # ❷ **不能拿"补全后的值"当基准**：`quote_id` / `quote_version_id` 会由订单带出、
            #    `title` 会生成默认值。客户端**分不清**"传 null 让后端补全"与"不传"，
            #    所以拿请求里的 null 去比补全后的版本 id，**内容完全相同的幂等重试会 409**
            #    （复核 2026-10-10 第二轮抓到的回归）。
            #
            # 优先用生成时存下的 `_request_echo`（客户端原值，同一把尺子）；
            # 那之前生成的老行没有回显，只能退化成"跳过会被自动补全的字段"。
            echo = (replayed.filled_data or {}).get("_request_echo")
            submitted = payload.model_fields_set
            if isinstance(echo, dict):
                requested = _request_values(payload)
                legacy_mismatch = replayed.customer_id != payload.customer_id or any(
                    echo.get(field) != requested.get(field) for field in submitted
                )
            else:
                # 连回显都没有的最老行（本轮修复之前生成的）：只能逐字段比，
                # 但**跳过条件要收窄**——
                #   只有"请求传空 **且** 这个字段会被生成逻辑自动补全"才跳过。
                # 不能无条件跳过这三个字段（复核 2026-10-10 第三轮指出的：
                # 从前那样写，同一把请求编号**明确换成另一个报价/版本/标题**也会
                # 成功回放原合同 —— 实测 code=0，而修改前是 409）。
                # 明确提交的**非空值**没有任何"自动补全"能解释，必须比。
                def _legacy_field_differs(field: str) -> bool:
                    if field not in submitted:
                        return False  # 请求根本没提这个字段，不该拿去比
                    incoming = getattr(payload, field)
                    stored = getattr(replayed, field)
                    if field in _AUTO_FILLED_FIELDS and incoming is None:
                        # 传 null = 让后端补全，客户端**分不清**它与"不传"；
                        # 补全后的值当然不等于 null，不能据此判冲突。
                        return False
                    return stored != incoming

                legacy_mismatch = replayed.customer_id != payload.customer_id or any(
                    _legacy_field_differs(field) for field in _ECHO_COMPARABLE
                )
            if stored_fingerprint is None and legacy_mismatch:
                raise AppError(
                    ErrorCode.PARAM_ERROR, "该请求编号已用于另一份合同，请换一个编号", 409
                )
            return replayed, True

    # 合同入口只收上传的原文件：系统模板生成已停用（2026-11-25 删除）。
    original_id = getattr(payload, "original_file_id", None)
    if not original_id:
        raise AppError(ErrorCode.REQUIRED_FIELD_MISSING, "请上传合同 Word 或 PDF 原文件", 422)
    if payload.source_type != "customer_drafted" or payload.template_id is not None:
        raise AppError(ErrorCode.PARAM_ERROR, "系统模板生成已停用，请上传合同 Word 或 PDF 原文件", 422)
    if payload.parent_id is not None or payload.supersede_parent:
        raise AppError(ErrorCode.PARAM_ERROR, "补充或续签合同请作为新合同原文件上传", 422)

    customer = await session.get(Customer, payload.customer_id)
    if customer is None or customer.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "客户不存在", 404)
    order = await session.get(SalesOrder, payload.order_id) if payload.order_id else None
    if payload.order_id and order is None:
        raise AppError(ErrorCode.NOT_FOUND, "订单不存在", 404)
    if order is not None and order.customer_id != customer.id:
        raise AppError(ErrorCode.PARAM_ERROR, "所选订单不属于该客户", 422)
    quote = await session.get(Quote, payload.quote_id) if payload.quote_id else None
    if payload.quote_id and (quote is None or quote.deleted_at is not None):
        raise AppError(ErrorCode.NOT_FOUND, "报价单不存在或已删除", 404)
    if quote is not None and quote.customer_id != customer.id:
        raise AppError(ErrorCode.PARAM_ERROR, "所选报价不属于该客户", 422)
    quote_version = None
    if payload.quote_version_id is not None:
        if quote is None:
            raise AppError(ErrorCode.PARAM_ERROR, "选了报价版本就必须同时选报价单", 422)
        quote_version = await session.get(QuoteVersion, payload.quote_version_id)
        if quote_version is None:
            raise AppError(ErrorCode.NOT_FOUND, "报价版本不存在", 404)
        if quote_version.quote_id != quote.id:
            raise AppError(ErrorCode.PARAM_ERROR, "所选报价版本不属于该报价单", 422)

    # 只选了订单、没指定版本：跟订单依据的那一版走，合同台账才证明得了金额依据。
    if quote_version is None and order is not None and order.quote_version_id is not None:
        auto_version = await session.get(QuoteVersion, order.quote_version_id)
        if auto_version is not None and (quote is None or auto_version.quote_id == quote.id):
            quote_version = auto_version
    if quote is None and quote_version is not None:
        quote = await session.get(Quote, quote_version.quote_id)
        if quote is None or quote.deleted_at is not None:
            raise AppError(ErrorCode.NOT_FOUND, "报价单不存在或已删除", 404)
    if order is not None and quote is not None and order.quote_id not in (None, quote.id):
        raise AppError(ErrorCode.PARAM_ERROR, "所选报价与订单不匹配", 422)
    if (
        order is not None
        and quote_version is not None
        and order.quote_version_id is not None
        and order.quote_version_id != quote_version.id
    ):
        order_version = await session.get(QuoteVersion, order.quote_version_id)
        order_no = order_version.version_no if order_version is not None else order.quote_version_id
        raise AppError(
            ErrorCode.PARAM_ERROR,
            f"所选报价版本（第 {quote_version.version_no} 版）与订单依据的版本"
            f"（第 {order_no} 版）不一致，不能保存合同："
            f"请选订单依据的那一版，或先在订单上变更报价依据",
            422,
        )

    if (
        payload.effective_date is not None
        and payload.expiry_date is not None
        and payload.effective_date > payload.expiry_date
    ):
        raise AppError(
            ErrorCode.PARAM_ERROR,
            f"生效日（{payload.effective_date}）不能晚于到期日"
            f"（{payload.expiry_date}）—— 一份协议不可能到期之后才生效。",
            422,
        )

    from app.modules.contract.amounts import CURRENCY_KEY, AMOUNT_KEY, SOURCE_KEY, resolve_generation_amount
    _amount, _amount_source = resolve_generation_amount(order, quote_version)
    filled: dict = {
        "_request_fingerprint": request_fingerprint,
        "_source_type": payload.source_type,
        AMOUNT_KEY: format(_amount, "f") if _amount is not None else None,
        CURRENCY_KEY: "CNY",
        SOURCE_KEY: _amount_source,
        "_original_file_id": original_id,
    }
    from .ledger import bind_export
    await bind_export(session, payload, filled)
    if payload.contract_origin:
        filled["_contract_origin"] = payload.contract_origin
    if (payload.contract_number or "").strip():
        filled["_contract_number"] = payload.contract_number.strip()
    if (payload.our_company or "").strip():
        filled["_our_company"] = payload.our_company.strip()
    if (payload.counterparty_name or "").strip():
        filled["_counterparty_name"] = payload.counterparty_name.strip()
    if (payload.contract_number_rule_type or "").strip():
        filled["_contract_number_rule_type"] = payload.contract_number_rule_type.strip()
    if (payload.contract_number_rule_fix or "").strip():
        filled["_contract_number_rule_fix"] = payload.contract_number_rule_fix.strip()
    oa_fields = dict(payload.extra_fields)
    if 'our_parties' in oa_fields or 'other_parties' in oa_fields:
        from app.modules.oa.contract_form import contract_party_rows
        for key, primary in (('our_parties', payload.our_company), ('other_parties', payload.counterparty_name)):
            if key in oa_fields:
                oa_fields[key] = contract_party_rows(oa_fields[key], primary or '')
    if oa_fields:
        filled["_oa_fields"] = oa_fields
    filled["_request_echo"] = _request_echo(payload)
    filled["_header"] = await _header_snapshot(
        session, customer=customer, order=order, quote=quote, quote_version=quote_version,
        our_company=payload.our_company,
    )
    from app.modules.settings import numbering

    doc = ContractDocument(
        doc_no=await numbering.generate_for(
            session, "contract", model=ContractDocument, column=ContractDocument.doc_no
        ),
        doc_type="contract",
        title=fit_column(
            payload.title or customer.name,
            200,
            prefix="" if payload.title else f"{DOC_TYPE_LABEL.get('contract', 'contract')}-",
        ),
        customer_id=customer.id,
        order_id=payload.order_id,
        quote_id=quote.id if quote is not None else None,
        quote_version_id=quote_version.id if quote_version is not None else None,
        content_snapshot="上传的合同原件，完整条款以随附原文件为准。",
        filled_data=filled,
        expiry_date=payload.expiry_date,
        effective_date=payload.effective_date,
        parent_id=None,
        request_key=payload.request_key,
        created_by=user_id,
        created_at=datetime.now(UTC),
    )
    session.add(doc)
    await session.flush()
    return doc, False


async def get_doc_or_404(
    session: AsyncSession, doc_id: int, *, for_update: bool = False,
    protect_transfer: bool = False,
) -> ContractDocument:
    """取合同文档；`for_update=True` 时加行锁。

    签署 / 作废这种"改了就回不去"的动作必须走 `for_update=True`：
    否则两个人同时点「登记签署」，两边都读到 `draft`、都通过检查，
    结果挂上两份签署件、发出两条签署通知——台账上签字页有两张，
    事后说不清哪张才算数。行锁让后来者读到已改的状态，被既有的状态检查挡掉。

    签署入口 protect_transfer=True：在任何合同/来源订单/文件锁之前保护客户
    引用，与改派的客户排他锁互斥。这里只读标识；权限、状态仍在锁后重查。
    """
    customer_id = None
    if protect_transfer:
        from app.modules.customer.locking import protect_customer_transfer

        customer_id = await session.scalar(
            select(ContractDocument.customer_id).where(ContractDocument.id == doc_id)
        )
        if customer_id is not None:
            await protect_customer_transfer(session, customer_id)
    if for_update:
        ancestors = []
        current_id = doc_id
        while current_id is not None:
            if current_id in ancestors:
                raise AppError(ErrorCode.PARAM_ERROR, "合同关系链存在循环，请联系管理员修复", 409)
            ancestors.append(current_id)
            current_id = (await session.execute(
                select(ContractDocument.parent_id).where(ContractDocument.id == current_id)
            )).scalar_one_or_none()
        locked = (await session.execute(
            select(ContractDocument).where(ContractDocument.id.in_(ancestors))
            .order_by(ContractDocument.id).with_for_update()
            .execution_options(populate_existing=True)
        )).scalars().all()
        doc = next((row for row in locked if row.id == doc_id), None)
    else:
        doc = await session.get(ContractDocument, doc_id)
    if doc is None or doc.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "合同文档不存在", 404)
    if protect_transfer and doc.customer_id != customer_id:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "合同所属客户已变化，请刷新后重试", 409)
    return doc


async def list_signed_files(session: AsyncSession, doc_id: int) -> list[dict]:
    """这份合同的**签署原件**清单（category=signed，按登记时间倒序）。

    详情接口带上它，前端才能在已签状态下给出"看签署原件"的入口——
    否则用户点「下载」拿到的是生成稿，却以为拿的是自己签回来的那一份。
    """
    from app.modules.file.model import BusinessFile, FileRecord

    doc = await session.get(ContractDocument, doc_id)
    if doc is None or (doc.status != "signed" and doc.signed_at is None):
        return []
    signed_file_id = (doc.filled_data or {}).get("_signed_file_id")
    rows = (
        await session.execute(
            select(
                FileRecord.id,
                FileRecord.file_name,
                FileRecord.size,
                FileRecord.checksum,
                BusinessFile.created_at,
            )
            .join(BusinessFile, BusinessFile.file_id == FileRecord.id)
            .where(
                BusinessFile.business_type == "contract",
                BusinessFile.business_id == doc_id,
                BusinessFile.category == "signed",
                FileRecord.id == signed_file_id if signed_file_id is not None else True,
            )
            .order_by(BusinessFile.created_at.desc(), BusinessFile.id.desc())
        )
    ).all()
    return [
        {
            "file_id": file_id,
            "file_name": file_name,
            "size": size,
            "checksum": checksum,
            "attached_at": attached_at,
        }
        for file_id, file_name, size, checksum, attached_at in rows
    ]


#: 报价里"客户手里已经有这份东西"的状态。草稿 / 待审批不算——
#: 拿一份客户还没见过的报价去签合同，等于没有依据。
_QUOTE_SIGNABLE_STATUSES = ("sent", "accepted")


def _version_was_seen_by_customer(version: QuoteVersion) -> bool:
    """这一版**客户那边真的见过**吗？

    判据落在**版本**自己身上（发出去 / 被接受过的时间），不是报价的状态：
    一份报价可能发过 V2，而合同依据的是从未发出的 V1 —— 只看报价状态就会把它放行。
    「同一业务判据全项目只留一个出口」，签署与别处都走这里。
    """
    return version.sent_at is not None or version.accepted_at is not None


async def _ensure_signable_source(session: AsyncSession, doc: ContractDocument) -> None:
    """「提前备合同」口径（业务方 2026-10-05 定）：条款可以先备，签署前必须有正式依据。

    - **销售合同**：挂上了正式订单（未被取消），或挂上了**已发送 / 已接受**的报价；
    - **月结协议**：只关联客户即可——它本来就是跟客户约定的结算方式，未必有单。

    为什么卡在"登记签署"这一步、而不是"生成"：先备条款是真实业务需求
    （客户要求先把合同发过去、签了才下单）。但若一路签完字都没有依据，
    这份合同签的到底是什么、按哪个价，就没有出处了。

    ⚠️ 挂了报价时要连着问两句（2026-10-08 复审 10.8）：

    ① 「**合同钉住的那一版**是不是报价的**当前版**」—— 报价可以出 V2/V3，客户
       最终确认的是哪一版，看 `quote.current_version_id`。合同生成时会把当时那一版
       记在 `doc.quote_version_id` 上、之后不再变；只问"那一版发过没有"挡不住
       **发过的旧版**：报价发过 V2 之后，一份钉在**发过、但已被 V2 取代的 V1** 上的
       合同照样能签字，台账上于是留下一个假依据 —— 翻账的人会以为 V1 是最终确认的那版。
    ② 「那一版**客户见过**没有」（`sent_at` / `accepted_at`）—— 报价单状态是
       "已发送"只说明**整份报价**出过门，不代表**这一版**出过门。

    两句判据、以及对报价行的加锁都在这个函数里：判完到落库之间不许被并发换版改掉。
    """
    if doc.doc_type == "monthly":
        return
    if doc.order_id is not None:
        # ⚠️ **锁住订单行再判状态**（第七批 P1-3）。
        #
        # 原来是 `session.get(SalesOrder, ...)` —— 不加锁的读。审查用受控交错复现：
        # 签署这边先读到"订单有效"，另一请求把订单取消并**提交**，签署再继续
        # 锁文件、落库，最后订单已取消、合同却已签署，**签署时间还晚于取消时间**。
        #
        # 加锁顺序（刻意选的，不是随手放的）：本函数由 `sign_document` 调用，
        # 调用前后已有的锁是 **合同文档行（router 里 for_update）→ 文件行**。
        # 这里插在文档锁之后、文件锁之前，整体顺序是
        # **订单 → 合同文档 → 文件**里"文档先于订单"的反例吗？不是：
        # 取消订单那条路（`order/router.py` 的 `get_visible_order(for_update=True)`）
        # **只锁订单、从不锁合同文档**，所以两边不存在"我持文档等订单、你持订单等文档"
        # 的环。将来若让取消去动合同，这个顺序必须重新审一遍。
        #
        # 锁后必须**重新读状态**：identity map 里可能已有旧对象，
        # 不加 `populate_existing` 就会拿着锁比对旧值（项目里踩过同样的坑）。
        order = (
            await session.execute(
                select(SalesOrder)
                .where(SalesOrder.id == doc.order_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if order is not None and order.status == "cancelled":
            # 拿到锁才发现订单已取消 —— 与"依据不一致"同一个口径：不放行。
            raise AppError(
                ErrorCode.STATUS_NOT_ALLOWED,
                "这份合同关联的订单已被取消，不能登记签署："
                "订单取消后合同不再有履约依据，如仍需签署请按现行依据重新生成一份",
                422,
            )
        if order is not None:
            # ⚠️ 挂订单**不等于"依据一定没问题"**（C4-02，2026-10-09 修）。
            # 这里原先无条件 `return`，等于"只要合同挂了未取消的订单就跳过全部依据校验"——
            # 于是生成阶段被放过的版本不一致（订单 V1 / 合同 V2）到签署阶段**再放一次**，
            # 一路签完。现在：订单自己的依据与合同钉的版本对不上时，不放行。
            # 订单也没记版本（手工建单）时维持老口径：有订单就算有依据。
            if (
                order.quote_version_id is not None
                and doc.quote_version_id is not None
                and order.quote_version_id != doc.quote_version_id
            ):
                raise AppError(
                    ErrorCode.STATUS_NOT_ALLOWED,
                    "这份合同依据的报价版本与关联订单的依据不一致，不能登记签署："
                    "请按订单依据的那一版重新生成一份合同",
                    422,
                )
            return
    if doc.quote_id is not None:
        # 锁住报价行再读（第十批 10.8 复审）：下面要拿"当前版本"当判据，
        # 判完到落库之间不能被并发换版改掉 —— 否则"检查通过"只是判的那一瞬间成立。
        quote = (
            await session.execute(
                select(Quote)
                .where(Quote.id == doc.quote_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if (
            quote is not None
            and quote.deleted_at is None
            and quote.status in _QUOTE_SIGNABLE_STATUSES
        ):
            # 没钉版本的（先备条款时可以不选）沿用老口径：整份报价是正式依据。
            if doc.quote_version_id is None:
                return
            version = await session.get(QuoteVersion, doc.quote_version_id)
            if version is None or version.quote_id != quote.id:
                raise AppError(
                    ErrorCode.STATUS_NOT_ALLOWED,
                    "这份合同依据的报价版本不属于这份报价，不能登记签署："
                    "请按客户看过的那一版重新生成一份合同",
                    422,
                )
            # ① 依据的必须是**报价的当前版本**
            if version.id != quote.current_version_id:
                raise AppError(
                    ErrorCode.STATUS_NOT_ALLOWED,
                    "这份合同依据的报价版本已经不是当前版本（报价后来又出了/确认了新的"
                    "一版），不能登记签署：请先确认当前报价，再按它重新生成一份合同",
                    422,
                )
            # ② 当前版本还得是**客户见过**的那一版
            if not _version_was_seen_by_customer(version):
                raise AppError(
                    ErrorCode.STATUS_NOT_ALLOWED,
                    "这份合同依据的报价版本还没有发给过客户，不能登记签署："
                    "请先把当前报价发给客户，再按它生成一份合同",
                    422,
                )
            return
    raise AppError(
        ErrorCode.STATUS_NOT_ALLOWED,
        "登记签署前要先绑定正式依据：关联一张正式订单，或关联一份已发送/已接受的报价"
        "（月结协议不受此限）",
        422,
    )


async def _signed_file_used_elsewhere(session: AsyncSession, doc_id: int, record) -> bool:
    from app.modules.file.model import BusinessFile, FileRecord

    same_file = FileRecord.id == record.id
    if record.checksum:
        same_file = or_(same_file, FileRecord.checksum == record.checksum)
        if session.get_bind().dialect.name == "postgresql":
            # 同一份文件可以被重复上传成不同记录，文件行锁无法串行化这种情况。
            digest = hashlib.sha256(f"contract-sign:{record.checksum}".encode()).digest()
            await session.execute(
                text("SELECT pg_advisory_xact_lock(:key)"),
                {"key": int.from_bytes(digest[:8], "big", signed=True)},
            )
    signed_file = ContractDocument.filled_data["_signed_file_id"].as_integer()
    return (await session.execute(
        select(BusinessFile.id)
        .join(ContractDocument, ContractDocument.id == BusinessFile.business_id)
        .join(FileRecord, FileRecord.id == BusinessFile.file_id)
        .where(
            BusinessFile.business_type == "contract", BusinessFile.category == "signed",
            ContractDocument.id != doc_id,
            or_(ContractDocument.status == "signed", ContractDocument.signed_at.is_not(None)),
            or_(signed_file.is_(None), signed_file == BusinessFile.file_id),
            same_file,
        )
        .limit(1)
    )).scalar_one_or_none() is not None


async def sign_document(
    session: AsyncSession, doc: ContractDocument, *, file_id: int, note: str | None,
    reuse_reason: str | None = None,
) -> None:
    """登记签署：签署件按通用附件挂到文档上（business_type=contract，category=signed）。

    签的是扫描件（电子签章不是前置）；草稿状态与签署件在台账上永远分明。
    """
    from app.modules.file.model import CONTRACT_PENDING_SIGNATURE, BusinessFile

    doc = await get_doc_or_404(session, doc.id, for_update=True)
    if doc.status == "signed":
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "该文档已登记签署")
    if doc.status == "void":
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "已作废的文档不能签署")
    await _ensure_signable_source(session, doc)
    original_id = (doc.filled_data or {}).get("_original_file_id")
    # 上传原稿的合同必须先审批通过；没有发起记录也不能直接回签。
    if original_id or (doc.filled_data or {}).get("_dingtalk_oa"):
        from app.modules.oa import service as oa_service
        approval = await oa_service.latest_contract_row(session, doc.id)
        if approval is None or approval.status != "approved":
            raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "OA 合同审批通过后才能登记回签归档", 422)
    if original_id and file_id == original_id:
        raise AppError(ErrorCode.PARAM_ERROR, "请上传双方签好的合同，不能直接使用提交前的原稿", 422)
    if doc.parent_id is not None and (doc.filled_data or {}).get("_supersedes") and doc.effective_date is None:
        raise AppError(ErrorCode.REQUIRED_FIELD_MISSING, "替代旧月结协议前必须填写生效日，请按完整信息重新生成续签协议", 422)
    # 登记签署 = 给一份**已存在**的文件加 `signed` 引用。加引用之前先锁住文件行，
    # 与删除入口（通用删除、回款删凭证）用同一把锁：否则财务那边正在删回款凭证时，
    # 这边可以把同一份文件登记成签署件 → 出现指向已删文件的悬空引用
    # （第十一批 11.2 第 7 条）。
    from app.modules.file import service as file_service

    # ⚠️ 用**锁后重读到的那一条**（2026-10-08 复审 11.2）：`lock_file_row` 之前
    # 可能已经 `session.get` 过，identity map 里存着旧对象；拿到锁后继续用它，
    # 就会出现"锁等到了、文件却已经被删掉"。返回 None = 已经没了，直接拒绝。
    record = await file_service.lock_file_row(session, file_id)
    if record is None:
        raise AppError(ErrorCode.NOT_FOUND, "文件不存在，请先通过 /files/upload 上传", 404)
    if original_id:
        from app.modules.contract.support import verified_content
        verified_content(record)
    # 不能把系统生成的其他单据稿登记成"客户签回来的那一份"：那会让台账上
    # "原件到底是客户签回的还是系统出的"分不清。合同已不再生成稿，但
    # `generated` 类文件仍可能来自单据生成，统一在这里拦住。
    if (
        await session.execute(
            select(BusinessFile.id)
            .where(BusinessFile.file_id == file_id, BusinessFile.category == "generated")
            .limit(1)
        )
    ).scalar_one_or_none() is not None:
        raise AppError(
            ErrorCode.PARAM_ERROR,
            "这是系统生成的文件，不能登记为签署原件；请上传客户签回的扫描件",
            422,
        )
    if await _signed_file_used_elsewhere(session, doc.id, record):
        reason = (reuse_reason or "").strip()
        if not reason:
            raise AppError(
                ErrorCode.CONFIRM_REQUIRED,
                "这份文件已用于另一份合同的回签，请核对是否选错。"
                "如果这个 PDF 确实包含多份已签合同，请填写说明后再归档。",
                422,
            )
        doc.filled_data = {**(doc.filled_data or {}), "_signed_file_reuse_reason": reason}
    link = (await session.execute(
        select(BusinessFile).where(
            BusinessFile.business_type == "contract",
            BusinessFile.business_id == doc.id,
            BusinessFile.file_id == file_id,
            BusinessFile.category.in_(("signed", CONTRACT_PENDING_SIGNATURE)),
        ).order_by((BusinessFile.category == "signed").desc(), BusinessFile.id).limit(1)
    )).scalar_one_or_none()
    if link is None:
        link = BusinessFile(
            business_type="contract",
            business_id=doc.id,
            file_id=file_id,
            category="signed",
        )
        session.add(link)
    else:
        link.category = "signed"
    doc.status = "signed"
    doc.signed_at = datetime.now(UTC)
    doc.filled_data = {**(doc.filled_data or {}), "_signed_file_id": file_id}
    if note:
        doc.filled_data = {**(doc.filled_data or {}), "sign_note": note}
    await session.flush()
    # 客户起草合同的待办直到回签件真正登记才结束。
    from app.modules.task.model import Task
    await session.execute(
        update(Task)
        .where(
            Task.source_business_type == "contract",
            Task.source_business_id == doc.id,
            Task.source_key == f"contract:signed-upload:{doc.id}",
            Task.status.in_(("pending", "doing")),
        )
        .values(status="done", completed_at=datetime.now(UTC), completion_note="已上传并登记客户回签文件")
    )
    if doc.parent_id is not None and (doc.filled_data or {}).get("_supersedes"):
        await refresh_supersession(session, doc.parent_id)



async def void_document(session: AsyncSession, doc: ContractDocument, *, reason: str) -> int:
    """作废文档，并结束它带出来的在办待办，返回被取消的待办数。

    作废之后就不该再提醒了——否则负责人会收到"某某协议即将到期"的待办，
    点进去发现那份协议早就作废了（审查第 7 条）。
    """
    doc = await get_doc_or_404(session, doc.id, for_update=True)
    if doc.status == "void":
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "文档已经是作废状态")
    doc.status = "void"
    doc.void_reason = reason
    cancelled = await cancel_auto_tasks(session, doc.id)
    await session.flush()
    if doc.parent_id is not None and (doc.filled_data or {}).get("_supersedes"):
        await refresh_supersession(session, doc.parent_id)
    return cancelled


async def list_documents(
    session: AsyncSession,
    *,
    include_preparation: bool = False,
    owner_ids: list[int] | None,
    customer_id: int | None,
    status: str | None,
    order_id: int | None = None,
    quote_id: int | None = None,
    page: int = 1,
    page_size: int = 20,
    deleted_only: bool = False,
    keyword: str | None = None,
    viewer_id: int | None = None,
) -> tuple[list[dict], int]:
    """台账（分页）：数据范围跟客户负责人**当前**归属走——

    换负责人后新负责人按权限查看历史原件（场景14），不存过期 owner 快照。

    2026-10-05 之前这里是 `.limit(500)` 硬顶：第 501 份合同在页面上永远不出现，
    而且没有任何提示——用户只会以为"一共就这么些"。

    order_id / quote_id 是给业务详情页用的（从订单、报价点进来看"这单签了什么"）。
    做成服务端筛选而不是前端把全量拉回来本地过滤：台账分页之后，
    本地那点数据根本不完整，第 21 份以后就直接看不见了。
    """
    stmt = (
        select(ContractDocument)
        .join(Customer, Customer.id == ContractDocument.customer_id)
        # ⚠️ `SalesOrder` 必须 **outerjoin**（2026-10-14 修，我第一版漏了）：
        # 下面的范围判据要用 `SalesOrder.owner_id`（与 `visibility.py` 的三级回退
        # 对齐），而这里原来只 join 了 `Customer` —— 少了这个 join 时 SQLAlchemy
        # 会把 `sales_orders` 加进 FROM 变成**笛卡尔积**，行数被放大、
        # 分页与 `total` 全错（CI 上 `check_contract_documents` 四条断言同时红，
        # 就是我先漏了这个 join）。`outerjoin` 而非 `join`：合同可以没有来源订单。
        .outerjoin(SalesOrder, SalesOrder.id == ContractDocument.order_id)
        .where(ContractDocument.deleted_at.is_not(None) if deleted_only else ContractDocument.deleted_at.is_(None))
    )
    if keyword and keyword.strip():
        stmt = stmt.where(or_(ContractDocument.doc_no.icontains(keyword.strip(), autoescape=True),
                              ContractDocument.title.icontains(keyword.strip(), autoescape=True),
                              Customer.name.icontains(keyword.strip(), autoescape=True)))
    if customer_id:
        stmt = stmt.where(ContractDocument.customer_id == customer_id)
    if order_id:
        stmt = stmt.where(ContractDocument.order_id == order_id)
    if quote_id:
        stmt = stmt.where(ContractDocument.quote_id == quote_id)
    if status:
        stmt = stmt.where(ContractDocument.status == status)
    scope = None
    if owner_ids is not None:
        # ⚠️ 台账的范围判据必须与 `visibility.py::contract_scope_owner_id` **等价**
        # （2026-10-14 审查修）。原来这里写的是裸 `Customer.owner_id.in_(owner_ids)`
        # —— 客户负责人为 NULL 时 `IN (...)` **恒不成立**，于是那份合同对**所有**
        # 非全量范围的人从台账里消失；而详情 / 生成稿下载 / 签署原件下载走的是
        # "客户负责人 → 订单负责人 → 创建人"三级回退，**同一份合同照样打得开**。
        # 触发很常见：客户被"超期未跟进自动回收"进公海时 `owner_id` 被置 NULL
        # （`settings/service.py` 的回收），而合同不会跟着消失。
        # 结果就是业务在台账里找不到自己客户已签的合同（以为丢了），
        # 却能从订单页/客户页点开同一份 —— 正是 `visibility.py` 开头要消灭的
        # "同一份合同两个答案"，它自己的注释也写着"不能因为客户进公海就谁都点不开"。
        # 这里用 COALESCE 把三级回退表达成**同一条 SQL**，与 Python 判据逐级对齐。
        # 用 `or_` 逐级表达（而不是 `COALESCE(...) IN (...)`）：三级归属全为空的
        # 合同在 `COALESCE` 写法下结果是 NULL，`NULL IN (...)` 仍不成立；
        # 逐级 `or_` 更直白，也和 `visibility.py` 的 if 链一一对应。
        # 多跟进人：客户当前负责人或任一有效跟进人在范围内 → 可见；
        # 否则沿用"订单负责人 → 创建人"的回退链（与 visibility.py 一致）
        from app.modules.customer.model import CustomerFollower

        follower_exists = select(CustomerFollower.id).where(
            CustomerFollower.customer_id == ContractDocument.customer_id,
            CustomerFollower.user_id.in_(owner_ids),
            CustomerFollower.deleted_at.is_(None),
        ).exists()
        scope = or_(
            follower_exists,
            Customer.pool_status == "public",
            SalesOrder.owner_id.in_(owner_ids),
            ContractDocument.created_by.in_(owner_ids),
        )
    if viewer_id is not None:
        stmt = stmt.where(draft_scope(ContractDocument, viewer_id, scope))
    elif scope is not None:
        stmt = stmt.where(scope)
    keys = None
    if include_preparation and not (customer_id or status or order_id or quote_id or (keyword and not deleted_only)):
        from .ledger import ledger_page
        keys, prepared, total = await ledger_page(session, stmt, owner_ids, page, page_size, trash=deleted_only, keyword=keyword)
        doc_ids = [key for kind, key in keys if kind == "doc"]
        docs = (await session.scalars(stmt.where(ContractDocument.id.in_(doc_ids)))).all() if doc_ids else []
    else:
        docs, total = await paginate(
            session, stmt.order_by(ContractDocument.created_at.desc()), page, page_size
        )
    # 客户名单独批量取：paginate 内部走 scalars()，双列查询会把第二列丢掉
    names: dict[int, str] = {}
    customer_ids = {doc.customer_id for doc in docs}
    if customer_ids:
        names = dict(
            (
                await session.execute(
                    select(Customer.id, Customer.name).where(Customer.id.in_(customer_ids))
                )
            ).all()
        )
    # 父文档号同样批量取：列表上要显示"基于 CTxxx"，一条一查就是 N+1
    parent_ids = {doc.parent_id for doc in docs if doc.parent_id}
    parent_nos: dict[int, str] = {}
    if parent_ids:
        parent_nos = dict(
            (
                await session.execute(
                    select(ContractDocument.id, ContractDocument.doc_no).where(
                        ContractDocument.id.in_(parent_ids)
                    )
                )
            ).all()
        )
    # 视频条数同理批量聚合：台账要标"这单有视频"，逐份 count 又是一轮 N+1。
    # 软删的链接不算（删掉的视频不该还挂在台账上）。
    media_counts: dict[int, int] = {}
    doc_ids = [doc.id for doc in docs]
    if doc_ids:
        media_counts = dict(
            (
                await session.execute(
                    select(ContractMediaLink.document_id, func.count(ContractMediaLink.id))
                    .where(
                        ContractMediaLink.document_id.in_(doc_ids),
                        ContractMediaLink.deleted_at.is_(None),
                    )
                    .group_by(ContractMediaLink.document_id)
                )
            ).all()
        )
    records = [
        serialize_document(
            doc,
            customer_name=names.get(doc.customer_id),
            parent_doc_no=parent_nos.get(doc.parent_id) if doc.parent_id else None,
            media_link_count=media_counts.get(doc.id, 0),
        )
        for doc in docs
    ]
    if keys is not None:
        prepared.update({("doc", item["id"]): item for item in records})
        records = [prepared[key] for key in keys if key in prepared]
    return records, total


async def list_amendments(session: AsyncSession, doc_id: int, *, viewer_id: int) -> list[dict]:
    """这份文档下面挂了哪些衍生件（补充协议 / 续签）。

    关系链往下走的那一半：往上看是 `parent_doc_no`，往下看是这个。
    审查阶段 C 第 5 点要的是"关系链可查看"，两头都得给。
    """
    rows = (
        await session.execute(
            select(
                ContractDocument.id,
                ContractDocument.doc_no,
                ContractDocument.doc_type,
                ContractDocument.effective_date,
                ContractDocument.status,
                ContractDocument.created_at,
            )
            .where(
                ContractDocument.parent_id == doc_id,
                ContractDocument.deleted_at.is_(None),
                draft_scope(ContractDocument, viewer_id),
            )
            .order_by(ContractDocument.id.desc())
        )
    ).all()
    return [
        {
            "id": doc_id_,
            "doc_no": doc_no,
            "doc_type": doc_type,
            "doc_type_label": DOC_TYPE_LABEL.get(doc_type, doc_type),
            "effective_date": effective_date,
            "status": status,
            "status_label": DOC_STATUS_LABEL.get(status, status),
            "created_at": created_at,
        }
        for doc_id_, doc_no, doc_type, effective_date, status, created_at in rows
    ]


def _monthly_remind_key(doc_id: int, expiry_date) -> str:
    """月结到期待办的**去重身份键**：`contract:monthly:{文档id}:{到期日}`。

    到期日必须进键里：续签换了到期日就是一个新的周期，该提醒还得提醒；
    而同一份协议、同一个到期日，永远只该对应一张待办。
    """
    return f"contract:monthly:{doc_id}:{expiry_date}"


async def cancel_auto_tasks(session: AsyncSession, doc_id: int) -> int:
    """结束这份协议带出来的自动待办（作废、或被续签替代时调用）。

    只动**还没结束**的（待处理 / 处理中）。已经完成的原样保留——
    那是历史记录，当时的处理人和完成时间都不该被改写（审查第 7 条的要求）。

    为什么是"取消"而不是"删除"：一条待办曾经存在过、后来被作废终止，
    这件事本身有追溯价值；删掉就成了"从来没提醒过"，与事实不符。
    """
    from app.modules.task.model import Task

    rows = (
        await session.execute(
            select(Task).where(
                Task.source_business_type == "contract",
                Task.source_business_id == doc_id,
                Task.status.in_(("pending", "doing")),
            )
        )
    ).scalars().all()
    for task in rows:
        task.status = "cancelled"
    return len(rows)


_SUPERSESSION_TASK_NOTE = "[月结续签自动取消]"


async def refresh_supersession(session: AsyncSession, parent_id: int, *, today=None) -> bool:
    """根据已签署、生效的替代协议同步旧协议与提醒；只恢复本函数明确取消的任务。

    调用方签署/作废先按祖先→子文档加锁；扫描先按文档 id 顺序加锁。
    子文档状态变更都须先持有父锁，因此这里只读子状态，不倒序锁子文档。
    """
    from app.modules.task.model import Task

    parent = (await session.execute(
        select(ContractDocument).where(ContractDocument.id == parent_id)
        .with_for_update().execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if parent is None or parent.doc_type != "monthly":
        return False
    today = today or today_business()
    data = dict(parent.filled_data or {})
    previous = data.get("_superseded_by") or {}
    # 兼容旧标记，但用目标文档的真实状态和日期复核，草稿/作废不能继续停旧提醒。
    try:
        previous_id = int(previous.get("id"))
    except (TypeError, ValueError):
        previous_id = None
    candidates = (await session.execute(
        select(ContractDocument).where(or_(ContractDocument.parent_id == parent_id,
                                          ContractDocument.id == previous_id))
        .execution_options(populate_existing=True)
    )).scalars().all()
    eligible = []
    for child in candidates:
        intent = (child.filled_data or {}).get("_supersedes") or {}
        is_replacement = intent.get("id") == parent_id or child.id == previous_id
        if (is_replacement and child.id != parent_id and child.customer_id == parent.customer_id
                and child.doc_type == "monthly" and child.status == "signed" and child.deleted_at is None
                and child.effective_date is not None and child.effective_date <= today):
            eligible.append(child)
    winner = max(eligible, key=lambda row: (row.effective_date or date.min, row.id), default=None)
    states = list(data.get("_supersession_task_states") or [])
    if winner is not None:
        data["_superseded_by"] = {"id": winner.id, "doc_no": winner.doc_no,
            "effective_date": winner.effective_date.isoformat() if winner.effective_date else None}
        tasks = (await session.execute(select(Task).where(
            Task.source_business_type == "contract", Task.source_business_id == parent_id,
            Task.status.in_(("pending", "doing")),
        ).order_by(Task.id).with_for_update().execution_options(populate_existing=True))).scalars().all()
        for task in tasks:
            states.append({"id": task.id, "status": task.status, "completion_note": task.completion_note})
            task.status = "cancelled"
            task.completion_note = _SUPERSESSION_TASK_NOTE
        if states:
            data["_supersession_task_states"] = states
    else:
        data.pop("_superseded_by", None)
        # 不重开人工取消/已完成的任务；旧算法没留下取消来源的历史任务也不猜。
        if (states and parent.status == "signed" and parent.deleted_at is None
                and (parent.expiry_date is None or parent.expiry_date >= today)):
            tasks = (await session.execute(select(Task).where(
                Task.id.in_([row["id"] for row in states]),
                Task.source_business_type == "contract", Task.source_business_id == parent_id,
            ).order_by(Task.id).with_for_update().execution_options(populate_existing=True))).scalars().all()
            by_id = {row.id: row for row in tasks}
            for state in states:
                task = by_id.get(state["id"])
                if task and task.status == "cancelled" and task.completion_note == _SUPERSESSION_TASK_NOTE:
                    task.status = state["status"]
                    task.completion_note = state["completion_note"]
        data.pop("_supersession_task_states", None)
    if data != (parent.filled_data or {}):
        parent.filled_data = data
    await session.flush()
    return winner is not None


def is_superseded(doc: "ContractDocument") -> bool:
    """这份协议是否已经被续签**替代**（续签时勾了「替代旧协议」）。"""
    return bool((doc.filled_data or {}).get("_superseded_by"))


def should_remind(doc: "ContractDocument") -> bool:
    """这份协议现在**还应不应该**产生到期提醒 —— 全项目唯一判据。

    为什么必须抽出来（第三批审查 P2，2026-10-12）：替代旧协议这个动作只结束
    **当时已经存在**的待办（`cancel_auto_tasks`），而旧协议仍保留 `signed`。
    如果替代发生在提醒窗口**之前**，当时没有任何待办可结束 —— 等日期进入窗口，
    扫描只看状态和到期日，就会给一份"明确已被替代"的旧协议凭空建出提醒。

    所以"要不要提醒"必须同时看**替代标记**：扫描建提醒、以及以后任何新增的
    提醒入口都走这里，避免又出现"这条路径忘了看标记"。
    """
    return (
        doc.doc_type == "monthly"
        and doc.status == "signed"
        and doc.deleted_at is None
        and not is_superseded(doc)
    )


async def notify_expiring_monthly(session: AsyncSession, *, owner_id: int | None = None) -> int:
    """月结协议到期前提醒负责人（§3.6），返回本轮新建条数。

    `owner_id`：只扫这个负责人名下的协议。**登录时扫自己那一份走这个参数**
    （口径已确认 2026-10-05）——定时任务那条路因为 `SCHEDULER_ENABLED` 按约定
    一直关着，等于永远不会触发，所以把扫描挂到登录上；不传则扫全体（供定时任务/
    手动补扫用）。

    每建一张待办同时写一条**站内通知**（口径已确认）：只建待办的话，负责人不去翻
    任务列表就完全不知道，提醒形同虚设。通知类型用 `system`，它不在企微推送名单
    （`WECOM_EVENT_TYPES`）里，因此只站内、不叠加企微外发——与"建待办 + 站内通知"
    这个已确认口径一致；以后要加企微推送是改类型的事，不是改这里。

    2026-10-05 重写。改之前是**按标题去重、且只看"待处理 / 处理中"的任务**，于是：
    - 任务一旦完成或被取消，下次扫描找不到它 → 又建一条同样的待办，天天冒出来；
    - 标题被人改一个字，就成了"另一条"；
    - 待办上没记是哪份协议，点进去不知道要处理谁。

    现在：
    - 去重靠 `source_key`（含到期日），**不论任务当前是什么状态**——
      同一协议同一到期周期永远只对应一张待办；
    - 完成后**不自动重建**（业务口径 2026-10-05：要接着办就重新打开原来那张）；
    - 待办上记 `source_business_type / source_business_id`，界面可跳转到协议；
    - 协议作废 / 被续签替代时，它的待办由 `cancel_auto_tasks` 结束；
    - 提前提醒天数继续用现有配置 `contract.monthly_remind_days`，不另写固定值。
    """
    from app.modules.settings import service as settings_service
    from app.modules.task.model import Task

    days = int(await settings_service.get_number(session, "contract", "monthly_remind_days", 30))
    today = today_business()
    conditions = [
        ContractDocument.doc_type == "monthly",
        ContractDocument.status == "signed",
        ContractDocument.deleted_at.is_(None),
        ContractDocument.expiry_date.is_not(None),
        ContractDocument.expiry_date >= today,
        ContractDocument.expiry_date <= today + timedelta(days=days),
    ]
    if owner_id is not None:
        # 登录时只扫「自己是跟进人」的客户的协议（客户没有负责人）
        from app.modules.customer.model import CustomerFollower

        conditions.append(
            Customer.id.in_(
                select(CustomerFollower.customer_id).where(
                    CustomerFollower.user_id == owner_id,
                    CustomerFollower.deleted_at.is_(None),
                )
            )
        )
    # ⚠️ **锁住这些协议行再建任务**（第十批审查 ⑦，2026-10-13）。
    #
    # 原来这里是普通查询（无锁）。实测的竞态：
    #   扫描读到协议有效 → 准备建续签任务；
    #   另一事务**作废**该协议并提交（作废侧走 `get_doc_or_404(..., for_update=True)`，
    #   它锁的是*行*，但扫描不持锁，所以两边不互相等）；
    #   扫描随后提交 → 终态是"协议已 void、续签任务仍 pending"。
    # 作废侧靠 `cancel_auto_tasks` 取消任务，可它**看不到扫描尚未提交**的那条，
    # 于是留下一条没人管的待办（还会在到期前反复提醒一个已作废的协议）。
    #
    # 修法与报告一致：**扫描生成任务前锁住并刷新协议，在锁内重新判断是否要提醒**。
    # 锁与作废/续签替代共用同一把（都是对 `contract_documents` 行 `FOR UPDATE`），
    # 锁序也一致（单表单行，无嵌套）。
    #
    # 为什么整批 `FOR UPDATE` 而不是逐条：候选集由"30 天内到期"限定，
    # 正常是十几条；逐条锁会让"锁定顺序"依赖遍历顺序，反而更容易与作废侧交叉等待。
    # 拿锁后用 `populate_existing` 刷新，`should_remind(doc)` 判的就是**锁内最新**状态。
    rows = (
        await session.execute(
            select(ContractDocument, Customer)
            .join(Customer, Customer.id == ContractDocument.customer_id)
            .where(*conditions)
            .order_by(ContractDocument.id)
            .with_for_update(of=ContractDocument)
            .execution_options(populate_existing=True)
        )
    ).all()
    created = 0
    for doc, customer in rows:
        # 客户有跟进人时，提醒仍派给**客户跟进人**（2026-11-27 去掉默认负责人后
        # 沿用旧口径的第一位有效跟进人）；没有跟进人（如公海）才退回合同创建人，
        # 创建人不在职再退回正在扫描的这位（登录补扫场景），都没有就跳过。
        from app.modules.customer.followers import active_follower_ids

        owner = None
        for follower_id in await active_follower_ids(session, customer.id):
            follower = await session.get(User, follower_id)
            if follower is not None and follower.status == "active":
                owner = follower_id
                break
        if owner is None and doc.created_by is not None:
            creator = await session.get(User, doc.created_by)
            if creator is not None and creator.status == "active":
                owner = doc.created_by
        if owner is None and owner_id is not None:
            scanner = await session.get(User, owner_id)
            if scanner is not None and scanner.status == "active":
                owner = owner_id
        if owner is None:
            continue
        # 已被续签替代的旧协议**不再提醒**（第三批审查 P2，2026-10-12）：
        # 替代动作发生在提醒窗口之前时，当时没有待办可结束，只靠 SQL 条件
        # 会在进入窗口后凭空建出一条提醒。判据只有 `should_remind` 一份。
        await refresh_supersession(session, doc.id, today=today)
        if not should_remind(doc):
            continue
        source_key = _monthly_remind_key(doc.id, doc.expiry_date)
        existing = (
            await session.execute(select(Task.id).where(Task.source_key == source_key))
        ).scalar_one_or_none()
        if existing is not None:
            # 已经有过了（不管是待处理、已完成还是已取消）：不再新建。
            # 这一句就是"完成后又冒出来"的解药。
            continue
        session.add(
            Task(
                title=f"月结协议 {doc.doc_no} 将于 {doc.expiry_date} 到期",
                task_type="followup",
                customer_id=doc.customer_id,
                owner_id=owner,
                priority="high",
                status="pending",
                # 截止时间取**协议到期日**，不是"此刻"。
                # 用创建时刻会让这条待办一出生就带「已逾期」（due < now 立刻成立），
                # 负责人看到的是"刚提醒我就已经迟了"，像系统出错。
                #
                # ⚠️ 「到期日 23:59」是**北京时间**的 23:59，必须先按业务时区构造
                # 再转 UTC（第十批审查 ⑧，2026-10-13）。
                # 原来写的是 `tzinfo=UTC` —— 把北京时间当成了 UTC，实际上早了 8 小时，
                # 任务截止显示成**次日 07:59**（协议 10-13 到期 → 10-14 07:59），
                # 相当于白送半天宽限，还跨了一天。
                due_at=business_day_end(doc.expiry_date),
                source="system",
                source_rule_id=None,
                source_business_type="contract",
                source_business_id=doc.id,
                source_key=source_key,
            )
        )
        # 同时写一条站内通知：只建待办的话，负责人不主动翻任务列表就完全不知道。
        # 同一次扫描里同一份协议只走到这里一次（上面的 source_key 已去重），
        # 所以通知也不会重复；类型 system 只站内、不排队企微。
        from app.modules.notification import service as notification_service

        await notification_service.notify(
            session,
            user_id=owner,
            type_="system",
            title=f"月结协议 {doc.doc_no} 将于 {doc.expiry_date} 到期",
            content=(
                f"客户「{customer.name}」的月结协议还有 "
                f"{(doc.expiry_date - today).days} 天到期，请及时安排续签。"
            ),
            business_type="contract",
            business_id=doc.id,
        )
        created += 1
    await session.flush()
    return created


#: 一份合同最多登记几个外部链接。签一次约现场视频通常 2–3 个，
#: 留到 5 是给"现场 + 盖章特写 + 交付验收"这种多段留证的余地，不是无限仓库。
MAX_MEDIA_LINKS = 5


def serialize_media_link(row: ContractMediaLink) -> dict:
    """外部链接的统一出参。

    `is_share_path` 是给前端用的：共享路径（\\\\server\\share）浏览器打不开，
    只能复制到资源管理器里粘，前端据此把「打开」换成「复制路径」。
    """
    return {
        "id": row.id,
        "document_id": row.document_id,
        "title": row.title,
        "url": row.url,
        "note": row.note,
        "is_share_path": row.url.startswith("\\\\"),
        "created_by": row.created_by,
        "created_at": row.created_at,
    }


async def list_media_links(session: AsyncSession, doc_id: int) -> list[dict]:
    rows = (
        await session.execute(
            select(ContractMediaLink)
            .where(
                ContractMediaLink.document_id == doc_id,
                ContractMediaLink.deleted_at.is_(None),
            )
            .order_by(ContractMediaLink.id.asc())
        )
    ).scalars().all()
    return [serialize_media_link(row) for row in rows]


async def add_media_link(
    session: AsyncSession, doc_id: int, payload, user_id: int | None
) -> dict:
    """登记一条外部链接（视频在 NAS 上，这里只存位置）。"""
    existing = (
        await session.execute(
            select(ContractMediaLink).where(
                ContractMediaLink.document_id == doc_id,
                ContractMediaLink.deleted_at.is_(None),
            )
        )
    ).scalars().all()
    if len(existing) >= MAX_MEDIA_LINKS:
        raise AppError(
            ErrorCode.PARAM_ERROR,
            f"一份合同最多登记 {MAX_MEDIA_LINKS} 个链接，多的请合并或删掉旧的",
            422,
        )
    # 同一个链接重复提交（连点两下、刷新重试）不该在台账上多出一条，
    # 视频链接是给人看的清单，出现两条一模一样的只会让人怀疑哪条才是真的。
    for row in existing:
        if row.url == payload.url:
            raise AppError(ErrorCode.PARAM_ERROR, "这个链接已经登记过了", 422)

    row = ContractMediaLink(
        document_id=doc_id,
        title=payload.title,
        url=payload.url,
        note=payload.note,
        created_by=user_id,
        created_at=datetime.now(UTC),
    )
    session.add(row)
    await session.flush()
    return serialize_media_link(row)


async def delete_media_link(session: AsyncSession, link_id: int) -> None:
    """软删：链接从清单里消失，审计与历史仍能查到当时登记过什么。"""
    row = await session.get(ContractMediaLink, link_id)
    if row is None or row.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "这条链接不存在", 404)
    row.deleted_at = datetime.now(UTC)
