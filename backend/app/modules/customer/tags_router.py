"""客户标签、合并与查重接口（03-API §7）。

对应文档里此前缺失的 6 个路径 + 一个标签字典接口：
  GET    /tags                            标签字典
  POST   /tags                            新建标签
  PATCH  /tags/{tag_id}                   编辑标签
  DELETE /tags/{tag_id}                   删除标签
  POST   /customers/{id}/tags             给客户打标签
  DELETE /customers/{id}/tags/{tag_id}    摘除标签
  POST   /customers/deduplicate           查重（打分，返回疑似列表）
  POST   /customers/merge                 合并
  POST   /customers/batch-tag             批量打标签
  POST   /customers/batch-transfer        批量转移负责人

注册顺序：`/tags`、`/customers/deduplicate`、`/customers/merge`、`/customers/batch-*`
这些静态路径必须排在 customer_router 的 `/customers/{id}` 之前，
所以本路由在 main.py 里注册在 customer_router 之前（和 io_router 同理）。
"""

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import write_audit
from app.core.data_scope import scoped_owner_ids
from app.core.database import get_db
from app.core.deps import CurrentUser, client_ip, require_permission
from app.core.errors import AppError, ErrorCode
from app.core.response import ok, page_data
from app.modules.contact_util import customer_match_mobile, find_duplicate_customers, lock_customer_row
from app.modules.customer import service as svc
from app.modules.customer import tags as tag_svc
from app.modules.customer.model import Customer
from app.modules.customer.tags_schema import (
    CustomerBatchTag,
    CustomerBatchTransfer,
    CustomerMergeRequest,
    CustomerTagAttach,
    TagCreate,
    TagUpdate,
)

router = APIRouter(tags=["Customer"])


# ---------------------------------------------------------------- 标签字典

@router.get("/tags")
async def list_tags(
    only_active: bool = False,
    _: CurrentUser = Depends(require_permission("customer:view")),
    session: AsyncSession = Depends(get_db),
):
    rows = await tag_svc.list_tags(session, only_active=only_active)
    return ok([tag_svc.serialize_tag(tag) for tag in rows])


@router.post("/tags")
async def create_tag(
    payload: TagCreate,
    request: Request,
    user: CurrentUser = Depends(require_permission("customer:update")),
    session: AsyncSession = Depends(get_db),
):
    tag = await tag_svc.create_tag(
        session, name=payload.name, type_=payload.type, sort_no=payload.sort_no
    )
    await write_audit(
        session,
        operator_id=user.id,
        action="create",
        business_type="tag",
        business_id=tag.id,
        after=tag_svc.serialize_tag(tag),
        ip=client_ip(request),
    )
    await session.commit()
    return ok(tag_svc.serialize_tag(tag), "标签已创建")


@router.patch("/tags/{tag_id}")
async def update_tag(
    tag_id: int,
    payload: TagUpdate,
    request: Request,
    user: CurrentUser = Depends(require_permission("customer:update")),
    session: AsyncSession = Depends(get_db),
):
    tag = await tag_svc.lock_tag_or_404(session, tag_id)
    before = tag_svc.serialize_tag(tag)
    tag = await tag_svc.update_tag(session, tag, payload.model_dump(exclude_unset=True))
    await write_audit(
        session,
        operator_id=user.id,
        action="update",
        business_type="tag",
        business_id=tag.id,
        before=before,
        after=tag_svc.serialize_tag(tag),
        ip=client_ip(request),
    )
    await session.commit()
    return ok(tag_svc.serialize_tag(tag), "已保存")


@router.delete("/tags/{tag_id}")
async def delete_tag(
    tag_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("customer:update")),
    session: AsyncSession = Depends(get_db),
):
    tag = await tag_svc.lock_tag_or_404(session, tag_id)
    before = tag_svc.serialize_tag(tag)
    await tag_svc.delete_tag(session, tag)
    await write_audit(
        session,
        operator_id=user.id,
        action="delete",
        business_type="tag",
        business_id=tag_id,
        before=before,
        ip=client_ip(request),
    )
    await session.commit()
    return ok(None, "标签已删除")


# ---------------------------------------------------------------- 客户查重与合并

@router.post("/customers/deduplicate")
async def deduplicate(
    payload: dict,
    user: CurrentUser = Depends(require_permission("customer:view")),
    session: AsyncSession = Depends(get_db),
):
    """客户查重：按名称/手机/税号/域名/地址加权打分，返回疑似重复列表。

    可直接传已有客户的 id（编辑场景），也可传待建客户的字段（新建场景）。
    """
    customer_id = payload.get("customer_id")
    fields = {
        "company_name": payload.get("name") or payload.get("company_name"),
        "mobile": payload.get("mobile"),
        "tax_no": payload.get("tax_no"),
        "domain": payload.get("domain"),
        "address": payload.get("address"),
    }
    exclude_id = None
    customer_type = payload.get("customer_type")

    if customer_id:
        # 编辑场景也必须和详情、合并、批量操作使用同一条数据范围判据。
        # 直接 session.get 只能判断存在；而且 Customer 没有 mobile 列，旧实现
        # 继续读取 existing.mobile 会让所有带 customer_id 的查重请求直接 500。
        # 统一走可见性读取，同时保留请求中的联系人手机号，修复这两个确定问题。
        existing = await svc.get_visible_customer(session, user, customer_id)
        exclude_id = existing.id
        customer_type = existing.customer_type
        fields = {
            "company_name": existing.name,
            "mobile": fields["mobile"] or (
                await customer_match_mobile(session, existing.id) if customer_type == "个人" else None
            ),
            "tax_no": existing.tax_no,
            "domain": existing.domain,
            "address": existing.address,
        }

    if not any(fields.values()):
        raise AppError(
            ErrorCode.REQUIRED_FIELD_MISSING,
            "至少要提供名称、手机号、税号、域名、地址中的一项才能查重",
        )

    matches = await find_duplicate_customers(
        session, **fields, customer_type=customer_type, exclude_id=exclude_id,
        owner_ids=await scoped_owner_ids(session, user),
    )

    return ok({"matches": matches, "count": len(matches)})


@router.get("/customers/{customer_id}/merge-preview")
async def merge_preview(
    customer_id: int,
    target_customer_id: int = Query(..., description="要保留的那个客户"),
    user: CurrentUser = Depends(require_permission("customer:view")),
    session: AsyncSession = Depends(get_db),
):
    """合并**影响清单**（只读，返工单 6.8）。

    先看这个再决定合不合：会跟着走的关联各有多少条、有没有必须先拍板的冲突。
    合并不可逆，不能点一下才发现有两百张单子跟着换门牌。
    """
    source = await svc.get_visible_customer(session, user, customer_id)
    target = await svc.get_visible_customer(session, user, target_customer_id)
    preview = await tag_svc.merge_preview(session, source=source, target=target)
    is_admin = "admin" in user.roles
    for conflict in preview["conflicts"]:
        if conflict["key"] == "customer_price":
            if not (is_admin or user.has("product:view")):
                conflict["items"] = []
            elif conflict["items"]:
                from app.modules.product.model import Sku

                items = conflict["items"]
                sku_ids = {item["sku_id"] for item in items}
                sku_labels = {
                    row.id: f"{row.name} · {row.sku_code}" if row.name else row.sku_code
                    for row in (await session.execute(
                        select(Sku.id, Sku.name, Sku.sku_code).where(Sku.id.in_(sku_ids))
                    )).all()
                }
                for item in items:
                    item["sku_label"] = sku_labels.get(item["sku_id"])
            if not (is_admin or user.has("price:manage")):
                conflict["options"] = []
                conflict["detail"] += "。请联系有价格维护权限的同事处理"
    return ok(preview)


@router.post("/customers/merge")
async def merge_customers(
    payload: CustomerMergeRequest,
    request: Request,
    user: CurrentUser = Depends(require_permission("customer:update")),
    session: AsyncSession = Depends(get_db),
):
    """把来源客户合并进目标客户（不可逆，先存快照）。

    有冲突（专属价不一致、税号不一致）时必须带上 `resolutions`，
    否则返回 422 让你先去「合并影响」做选择——不静默覆盖。
    """
    if payload.duplicate_case_id is not None and "admin" not in user.roles and not user.has("customer:assign"):
        raise AppError(ErrorCode.FORBIDDEN, "需要「分配客户」权限才能提交撞单裁定", 403)

    source = await svc.get_visible_customer(session, user, payload.source_customer_id)
    target = await svc.get_visible_customer(session, user, payload.target_customer_id)

    result = await tag_svc.merge_customers(
        session,
        source=source,
        target=target,
        user=user,
        reason=payload.reason,
        resolutions=payload.resolutions,
        duplicate_case_id=payload.duplicate_case_id,
    )

    await write_audit(
        session,
        operator_id=user.id,
        action="merge",
        business_type="customer",
        business_id=target.id,
        before={"source_customer_id": source.id, "source_snapshot": result["snapshot"]},
        after={
            "target_customer_id": target.id,
            "moved": result["moved"],
            "conflicts": result.get("conflicts"),
            "resolved_duplicate_case_ids": result["resolved_duplicate_case_ids"],
            "target_follower_ids": result.get("target_follower_ids"),
        },
        ip=client_ip(request),
    )
    await session.commit()
    return ok(
        {
            "target_customer_id": target.id,
            "source_customer_id": source.id,
            "moved": result["moved"],
            "conflicts": result.get("conflicts"),
            "merge_log_id": result["merge_log_id"],
        },
        f"已将「{result['snapshot']['name']}」合并进「{target.name}」",
    )


# ---------------------------------------------------------------- 客户打标签

@router.post("/customers/{customer_id}/tags")
async def attach_customer_tags(
    customer_id: int,
    payload: CustomerTagAttach,
    request: Request,
    user: CurrentUser = Depends(require_permission("customer:update")),
    session: AsyncSession = Depends(get_db),
):
    customer = await svc.get_visible_customer(session, user, customer_id)
    # 关联表主键是 (customer_id, tag_id)。先查再插若并发执行，两边都看不到
    # 对方尚未提交的关联，后一个 INSERT 会撞主键并返回 500；客户行是这组
    # 标签变更的共同锁，和联系人主位使用同一把锁。
    await lock_customer_row(session, customer.id)
    added = await tag_svc.attach_tags(session, customer.id, payload.tag_ids)
    await write_audit(
        session,
        operator_id=user.id,
        action="tag",
        business_type="customer",
        business_id=customer.id,
        after={"added_tag_ids": payload.tag_ids},
        ip=client_ip(request),
    )
    await session.commit()
    return ok({"added": added}, "标签已更新")


@router.delete("/customers/{customer_id}/tags/{tag_id}")
async def detach_customer_tag(
    customer_id: int,
    tag_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("customer:update")),
    session: AsyncSession = Depends(get_db),
):
    customer = await svc.get_visible_customer(session, user, customer_id)
    await lock_customer_row(session, customer.id)
    await tag_svc.detach_tag(session, customer.id, tag_id)
    await write_audit(
        session,
        operator_id=user.id,
        action="untag",
        business_type="customer",
        business_id=customer.id,
        before={"tag_id": tag_id},
        ip=client_ip(request),
    )
    await session.commit()
    return ok(None, "标签已移除")


@router.post("/customers/batch-tag")
async def batch_tag(
    payload: CustomerBatchTag,
    request: Request,
    user: CurrentUser = Depends(require_permission("customer:update")),
    session: AsyncSession = Depends(get_db),
):
    """批量打标签。mode: add 追加 / replace 覆盖 / remove 摘除。"""
    if not payload.customer_ids:
        raise AppError(ErrorCode.REQUIRED_FIELD_MISSING, "请先选择客户")
    if payload.mode not in ("add", "replace", "remove"):
        raise AppError(ErrorCode.PARAM_ERROR, "mode 只能是 add / replace / remove", 422)
    if not payload.tag_ids:
        raise AppError(ErrorCode.REQUIRED_FIELD_MISSING, "请先选择标签")

    affected = 0
    before_tag_ids: dict[int, list[int]] = {}
    for customer_id in dict.fromkeys(payload.customer_ids):
        customer = await session.get(Customer, customer_id)
        if customer is None or customer.deleted_at is not None:
            continue
        # 批量不等于可以绕过数据范围：此前这里只判存在，业务员拿 id 就能跨范围
        # 给别人客户打标签，`replace` 模式还会先摘掉该客户**全部**现有标签。
        # 与单个路径同口径（单客户走 get_visible_customer）。
        await svc.assert_customer_visible(session, user, customer)
        await lock_customer_row(session, customer.id)
        # 三种模式都保留每个实际处理客户的事前集合；replace 同时复用这份结果摘标签。
        # 必须在客户锁内读取，避免把并发的标签变更漏出审计快照。
        existing = await tag_svc.tags_of_customers(session, [customer.id])
        before_tag_ids[customer.id] = [tag["id"] for tag in existing.get(customer.id, [])]
        if payload.mode == "remove":
            for tag_id in payload.tag_ids:
                await tag_svc.detach_tag(session, customer.id, tag_id)
        else:
            if payload.mode == "replace":
                for tag_id in before_tag_ids[customer.id]:
                    await tag_svc.detach_tag(session, customer.id, tag_id)
            await tag_svc.attach_tags(session, customer.id, payload.tag_ids)
        affected += 1

    # 一次查询取得实际事后集合。审计只列真正处理的客户，不把不存在或已删除的
    # 请求编号伪装成已生效；配合 before 可还原每个客户被新增或移除的标签。
    after_tags = await tag_svc.tags_of_customers(session, list(before_tag_ids))
    after_tag_ids = {
        customer_id: [tag["id"] for tag in after_tags.get(customer_id, [])]
        for customer_id in before_tag_ids
    }
    before_snapshot = {
        str(customer_id): tag_ids for customer_id, tag_ids in before_tag_ids.items()
    }
    after_snapshot = {
        str(customer_id): tag_ids for customer_id, tag_ids in after_tag_ids.items()
    }
    await write_audit(
        session,
        operator_id=user.id,
        action=f"batch_tag_{payload.mode}",
        business_type="customer",
        business_id=None,
        before={"tag_ids_by_customer": before_snapshot},
        after={
            "customer_ids": payload.customer_ids,
            "tag_ids": payload.tag_ids,
            "tag_ids_by_customer": after_snapshot,
        },
        ip=client_ip(request),
    )
    await session.commit()
    return ok({"affected": affected}, f"已处理 {affected} 个客户")


@router.post("/customers/batch-transfer")
async def batch_transfer(
    payload: CustomerBatchTransfer,
    request: Request,
    user: CurrentUser = Depends(require_permission("customer:assign")),
    session: AsyncSession = Depends(get_db),
):
    """批量转移负责人；owner_id 为空表示放入公海。

    目标负责人的存在性/在职校验，以及**清空负责人时的履约保护校验**，
    都放在 svc.transfer_customer 里，单个与批量共用同一条规则
    （第六批审查第 1 条：批量入口曾是绕过保护把客户丢进公海的旁路）。
    """
    if not payload.customer_ids:
        raise AppError(ErrorCode.REQUIRED_FIELD_MISSING, "请先选择客户")

    affected_ids: list[int] = []
    already_assigned_ids: list[int] = []
    unavailable_ids: list[int] = []
    documents_moved = documents_skipped = 0
    for customer_id in sorted(set(payload.customer_ids)):
        try:
            customer = await svc.get_visible_customer(session, user, customer_id, for_update=True)
        except AppError as error:
            if error.http_status != 404:
                raise
            unavailable_ids.append(customer_id)
            continue
        if payload.owner_id is not None:
            from app.modules.customer.followers import is_follower

            if await is_follower(session, customer.id, payload.owner_id):
                already_assigned_ids.append(customer_id)
                continue
        documents = await svc.transfer_customer(
            session, user, customer, payload.owner_id, payload.reason,
            # 原始 reason 参与保护校验，默认文案只进归属历史
            default_reason="批量转移",
        )
        affected_ids.append(customer_id)
        documents_moved += documents["moved_total"]
        documents_skipped += documents["skipped_total"]

    # 批量放公海与批量转给人，审计动作分开记（同单个转移的口径）
    to_pool = payload.owner_id is None
    affected = len(affected_ids)
    summary = {
        "affected": affected,
        "already_assigned": len(already_assigned_ids),
        "unavailable": len(unavailable_ids),
        "documents_moved": documents_moved,
        "documents_skipped": documents_skipped,
    }
    await write_audit(
        session,
        operator_id=user.id,
        action="batch_transfer_to_pool" if to_pool else "batch_transfer",
        business_type="customer",
        business_id=None,
        after={
            "customer_ids": payload.customer_ids,
            "owner_id": payload.owner_id,
            "affected_customer_ids": affected_ids,
            "already_assigned_customer_ids": already_assigned_ids,
            "unavailable_customer_ids": unavailable_ids,
            **summary,
        },
        ip=client_ip(request),
    )
    await session.commit()
    return ok(
        summary,
        f"已放入公海 {affected} 个客户" if to_pool else f"已转移 {affected} 个客户",
    )


@router.get("/customers/{customer_id}/merge-logs")
async def customer_merge_logs(
    customer_id: int,
    user: CurrentUser = Depends(require_permission("customer:view")),
    session: AsyncSession = Depends(get_db),
):
    await svc.get_visible_customer(session, user, customer_id)
    return ok(await tag_svc.merge_logs(session, customer_id))


__all__ = ["router", "Query"]


# ---------------------------------------------------------------- 撞单裁定（验收 20）

@router.get("/customer-duplicate-cases")
async def list_duplicate_cases(
    status: str | None = Query("pending"),
    customer_id: int | None = Query(None, ge=1),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    user: CurrentUser = Depends(require_permission("customer:view")),
    session: AsyncSession = Depends(get_db),
):
    """撞单待裁定队列（**真分页**，返工单 6.5）。

    原来是 `limit<=300` 硬顶、没有总数：第 301 条起永远打不开，
    而用户看到的是一个"看着就这么多"的列表，不会想到要翻。
    现在返回 `items/page/page_size/total`。
    """
    from app.modules.customer import duplicates as dup_service

    items, total = await dup_service.list_cases(
        session, user=user, status=status, customer_id=customer_id, page=page, page_size=page_size
    )
    return ok(page_data(items, total, page, page_size))


@router.post("/customers/{customer_id}/duplicate-cases")
async def open_duplicate_cases(
    customer_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("customer:assign")),
    session: AsyncSession = Depends(get_db),
):
    """对一条客户再跑一次查重并开待裁定单（幂等：同一对只留一张未决单）。"""
    from app.modules.customer import duplicates as dup_service

    customer = await svc.get_visible_customer(session, user, customer_id)
    cases = await dup_service.open_cases_for_customer(
        session, customer=customer, source="manual", actor_id=user.id
    )
    await write_audit(
        session,
        operator_id=user.id,
        action="open_customer_duplicate_cases",
        business_type="customer",
        business_id=customer.id,
        after={"source": "manual", "pending_case_ids": [case.id for case in cases]},
        ip=client_ip(request),
    )
    await session.commit()
    return ok({"opened": len(cases)}, f"该客户有 {len(cases)} 条疑似撞单待裁定")


@router.post("/customer-duplicate-cases/{case_id}/resolve")
async def resolve_duplicate_case(
    case_id: int,
    payload: dict,
    request: Request,
    user: CurrentUser = Depends(require_permission("customer:assign")),
    session: AsyncSession = Depends(get_db),
):
    """裁定撞单：判为不同客户 / 归已有客户负责人 / 指定负责人。

    归属由人指定，代码**不按建档先后推导**（文档 §11.4 对场景 20 的原话）。
    """
    from app.modules.customer import duplicates as dup_service
    from app.modules.customer.model import CustomerDuplicateCase

    case = await session.get(CustomerDuplicateCase, case_id)
    if case is None:
        raise AppError(ErrorCode.NOT_FOUND, "撞单记录不存在", 404)
    await svc.get_visible_customer(session, user, case.customer_id)
    await svc.get_visible_customer(session, user, case.candidate_id)
    await dup_service.resolve_case(
        session,
        case=case,
        decision=str(payload.get("decision") or ""),
        owner_id=payload.get("owner_id"),
        remark=payload.get("remark"),
        actor=user,
    )
    names = {}
    for cid in (case.customer_id, case.candidate_id):
        row = await session.get(Customer, cid)
        if row is not None:
            names[cid] = row.name
    result = dup_service.serialize_case(case, names)
    await write_audit(
        session,
        operator_id=user.id,
        action="resolve_customer_duplicate",
        business_type="customer_duplicate_case",
        business_id=case.id,
        before={"owners": result.get("before_owners")},
        after=result,
        ip=client_ip(request),
    )
    await session.commit()
    return ok(result, "裁定已登记")
