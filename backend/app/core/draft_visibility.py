"""Private CRM drafts retain their original account and business references."""

from sqlalchemy import case, false, func, or_, select, true

from app.core.errors import AppError, ErrorCode


def private_draft(model):
    table = model.__tablename__
    if table == "quotes":
        from app.modules.quote.model import QuoteVersion

        submitted = select(QuoteVersion.id).where(
            QuoteVersion.id == model.current_version_id,
            or_(QuoteVersion.approval_status.in_(("pending", "approved")), QuoteVersion.sent_at.is_not(None)),
        ).correlate(model).exists()
        return (model.status == "draft") & ~submitted
    if table == "order_drafts":
        return model.status == "draft"
    if table == "quote_versions":
        return (model.approval_status == "not_submitted") & model.sent_at.is_(None)
    if table == "biz_docs":
        return model.status == "draft"
    if table == "sales_cases":
        return model.status.in_(("draft", "rejected"))
    if table == "sample_requests":
        oa = model.source_context["dingtalk_oa"]
        return (model.status == "pending") & oa["mode"].as_string().is_not(None) & (
            ~func.coalesce(oa["submitted"].as_boolean(), false())
        )
    if table in {"contract_documents", "custom_inquiries"}:
        from app.modules.dingtalk.model import OaInstance

        oa_type = "contract" if table == "contract_documents" else "inquiry"
        submitted = select(OaInstance.id).where(
            OaInstance.oa_type == oa_type, OaInstance.inquiry_id == model.id,
            OaInstance.instance_id.is_not(None),
        )
        submitted = submitted.correlate(model)
        if oa_type == "inquiry":
            submitted = submitted.where(OaInstance.inquiry_version == model.version)
            return model.extra["oa_draft"].as_string().is_not(None) & ~submitted.exists()
        return (model.status == "draft") & ~submitted.exists()
    raise ValueError(f"Draft privacy is not defined for {table}")


def draft_creator(model):
    if model.__tablename__ == "sales_cases":
        return model.author_id
    if model.__tablename__ == "sample_requests":
        handover_owner = model.source_context["handover_owner_id"].as_integer()
        return case((handover_owner == model.owner_id, model.owner_id),
                    else_=func.coalesce(model.created_by, model.owner_id))
    if model.__tablename__ == "quotes":
        from app.modules.quote.model import QuoteVersion

        current_creator = (
            select(QuoteVersion.created_by)
            .where(QuoteVersion.id == model.current_version_id, QuoteVersion.quote_id == model.id)
            .correlate(model)
            .scalar_subquery()
        )
        return func.coalesce(current_creator, model.created_by, model.owner_id)
    if model.__tablename__ in {"order_drafts", "biz_docs"}:
        return func.coalesce(model.created_by, model.owner_id)
    return model.created_by


def draft_reader(model, user_id):
    """这个用户算不算这条草稿的"自己人"。

    2026-12-07（主人）：报价的可见范围不能只看"谁建了当前版本"。
    实际撞到的事故：主管/admin 给业务员的单建了一版 V2，结果业务员
    本人——这单的负责人——反而看不到自己的报价了。"谁最后改了一版，
    单就归谁"说不通。

    报价的身份有三层，任一仍在就该能看：
      1. 当前版本的创建人（谁做的这一版价格）
      2. 报价单创建人（谁开的这张单）
      3. 报价负责人 / 该客户的跟进人（这单归谁跟）
    一旦被转走（owner 改了、跟进关系删了），自然就看不到了。

    其他业务对象维持原口径：只认 draft_creator 一个人。
    """
    if model.__tablename__ == "quotes":
        from app.modules.customer.model import CustomerFollower
        from app.modules.quote.model import QuoteVersion

        current_creator = (
            select(QuoteVersion.created_by)
            .where(QuoteVersion.id == model.current_version_id, QuoteVersion.quote_id == model.id)
            .correlate(model)
            .scalar_subquery()
        )
        follows_customer = (
            select(CustomerFollower.id)
            .where(
                CustomerFollower.customer_id == model.customer_id,
                CustomerFollower.user_id == user_id,
                CustomerFollower.deleted_at.is_(None),
            )
            .correlate(model)
            .exists()
        )
        return or_(
            func.coalesce(current_creator, model.created_by, model.owner_id) == user_id,
            model.owner_id == user_id,
            follows_customer,
        )
    if model.__tablename__ == "quote_versions":
        # 2026-12-07 主人选 A：版本的地位跟着它所属的报价单走。
        # 报价单对负责人、跟进人已经放开了，版本却还只认自己的创建人，
        # 就会出现"单是草稿、可选版本只有已审批的"这种自相矛盾的界面，
        # 业务员连"为什么这单变草稿了"都看不到。
        from app.modules.quote.model import Quote

        quote_visible = (
            select(Quote.id)
            .where(Quote.id == model.quote_id, draft_reader(Quote, user_id))
            .correlate(model)
            .exists()
        )
        return or_(model.created_by == user_id, quote_visible)
    return draft_creator(model) == user_id


def draft_scope(model, user_id, normal_scope=None):
    private = private_draft(model)
    return or_(private & draft_reader(model, user_id), ~private & (
        true() if normal_scope is None else normal_scope
    ))


async def ensure_draft_access(session, model, row_id, user_id):
    """Return whether this visible record is a private draft owned by the caller."""
    result = (await session.execute(
        select(private_draft(model), draft_reader(model, user_id)).where(model.id == row_id)
    )).first()
    if result and result[0]:
        if not result[1]:
            raise AppError(ErrorCode.NOT_FOUND, "记录不存在", 404)
        return True
    return False
