"""询价进度仅用于展示，不更改原始状态和审批记录。"""
from sqlalchemy import case, func, select
from sqlalchemy.orm import aliased

from app.core.draft_visibility import draft_scope
from app.modules.dingtalk.model import OaInstance
from app.modules.inquiry.model import CustomInquiry as I
from app.modules.quote.model import Quote, QuoteItem, QuoteVersion

LABELS = {
    "draft": "草稿", "pending": "审批中", "rejected": "已驳回",
    "pricing": "待登记出厂价", "ready": "待对客报价", "unsent": "报价未发送", "quoted": "已报价",
    "archived": "已归档", "check": "待核对", "history": "历史版本",
}
BLOCKED = ("pending", "submitting", "needs_review")


def with_progress(stmt, viewer_id):
    latest = (select(OaInstance.id).where(
        OaInstance.inquiry_id == I.id, OaInstance.inquiry_version == I.version,
        OaInstance.oa_type == "inquiry", OaInstance.provider.in_(("crm", "self_oa")),
    ).order_by(OaInstance.submit_round.desc(), OaInstance.id.desc()).limit(1)
        .correlate(I).scalar_subquery())
    oa = aliased(OaInstance)
    visible = (select(QuoteItem.id).join(QuoteVersion, QuoteVersion.id == QuoteItem.quote_version_id)
              .join(Quote, Quote.id == QuoteVersion.quote_id)
              .where(QuoteItem.inquiry_id == I.id, Quote.deleted_at.is_(None),
                     draft_scope(Quote, viewer_id)).correlate(I))
    sent = visible.where(
        QuoteVersion.sent_at.is_not(None) | QuoteVersion.accepted_at.is_not(None) |
        QuoteVersion.declined_at.is_not(None) |
        ((Quote.status.in_(("sent", "accepted", "declined"))) &
         ((Quote.current_version_id == QuoteVersion.id) | Quote.current_version_id.is_(None)))
    ).exists()
    price = func.coalesce(I.extra["factory_prices"][0]["price"].as_string(),
                          I.extra["factory_price"].as_string(), "")
    priced = price.regexp_match(r"^[0-9]+([.][0-9]+)?$") & price.regexp_match("[1-9]")
    stage = case(
        (I.status == "archived", "archived"),
        (I.superseded_at.is_not(None), "history"),
        (sent, "quoted"),
        (oa.status == "needs_review", "check"),
        (oa.status.in_(("pending", "submitting")), "pending"),
        (oa.status == "rejected", "rejected"),
        (visible.exists(), "unsent"),
        ((oa.status == "approved") & (func.trim(oa.instance_id) != ""),
         case((priced, "ready"), else_="pricing")),
        (oa.status == "approved", "check"),
        else_="draft",
    ).label("progress")
    return stmt.outerjoin(oa, oa.id == latest).add_columns(stage), stage

async def sample_progress(session, user, ids):
    """仅返回本人有权查看的样品进度，按申请倒序排列。"""
    from app.modules.sample import service
    from app.modules.sample.model import SampleItem, SampleRequest

    if not ids or not (user.has("sample:view") or "admin" in user.roles):
        return {}
    stmt = (select(SampleItem.inquiry_id, SampleRequest)
            .join(SampleRequest, SampleRequest.id == SampleItem.sample_request_id)
            .where(SampleItem.inquiry_id.in_(ids), SampleRequest.deleted_at.is_(None))
            .order_by(SampleRequest.id.desc()))
    stmt = await service.apply_data_scope(stmt, user, session)
    result = {}
    seen = set()
    for key, sample in (await session.execute(stmt)).all():
        if (key, sample.id) in seen:
            continue
        seen.add((key, sample.id))
        label = service.serialize_request(sample, is_custom=True)["status_label"]
        if sample.archived_at:
            label += "（已归档）"
        result.setdefault(key, []).append(label)
    return result


async def linked_ids(session, ids):
    """与移入回收站的保护规则共用，包含历史关联，不返回关联单据内容。"""
    from app.modules.sample.model import SampleItem

    if not ids:
        return set()
    stmt = select(QuoteItem.inquiry_id).where(QuoteItem.inquiry_id.in_(ids)).union(
        select(SampleItem.inquiry_id).where(SampleItem.inquiry_id.in_(ids)))
    return set((await session.scalars(stmt)).all())
