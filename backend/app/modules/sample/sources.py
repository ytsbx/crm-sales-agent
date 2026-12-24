"""询价/报价版本 → 打样：仅复制已知资料，来源快照与本次差异分开保存。"""
import hashlib
import json
from decimal import Decimal

from sqlalchemy import select

from app.core.audit import write_audit
from app.core.errors import AppError, ErrorCode
from app.modules.customer import service as customer_service
from app.modules.inquiry import service as inquiry_service
from app.modules.inquiry.model import CustomInquiry
from app.modules.file.model import BusinessFile, FileRecord
from app.modules.quote import service as quote_service
from app.modules.sample import service
from app.modules.sample.model import SampleItem, SampleRequest


async def load_source(session, user, *, quote_version_id=None, inquiry_id=None):
    if 'admin' not in user.roles and not user.has('quote:view'):
        raise AppError(ErrorCode.FORBIDDEN, '读取打样来源需要报价/询价查看权限', 403)
    if quote_version_id:
        version = await quote_service.get_visible_version(session, user, quote_version_id, for_update=True)
        quote = await quote_service.get_visible_quote(session, user, version.quote_id)
        context = {'type': 'quote_version', 'id': version.id, 'quote_id': quote.id,
                   'no': quote.quote_no, 'version': version.version_no,
                   'approval_status': version.approval_status,
                   'is_historical': quote.current_version_id != version.id,
                   'delivery_terms': version.delivery_terms}
        customer_id, opportunity_id, contact_id = quote.customer_id, quote.opportunity_id, quote.contact_id
        items = [{
            'source_item_id': item.id, 'sku_id': item.sku_id, 'inquiry_id': item.inquiry_id,
            'inquiry_no': item.inquiry_no_snapshot, 'sku_code': item.sku_code_snapshot,
            'name': item.sku_name_snapshot or item.inquiry_no_snapshot or '未命名明细',
            'specification': item.spec_snapshot, 'original_quantity': str(item.quantity),
            'remark': item.remark,
        } for item in await quote_service.version_items(session, version.id)]
    else:
        inquiry = await inquiry_service.get_visible_or_404(session, user, inquiry_id)
        await session.execute(select(CustomInquiry).where(
            CustomInquiry.id == (inquiry.root_id or inquiry.id)
        ).with_for_update())
        await session.refresh(inquiry)
        if inquiry.deleted_at is not None:
            raise AppError(ErrorCode.NOT_FOUND, "询价已移入回收站", 404)
        if inquiry.status == "archived":
            raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "已归档的询价无法申请打样，请使用新的询价版本", 409)
        context = {'type': 'inquiry', 'id': inquiry.id, 'no': inquiry.inquiry_no,
                   'version': inquiry.version or 1, 'is_historical': inquiry.superseded_at is not None}
        customer_id, opportunity_id, contact_id = inquiry.customer_id, inquiry.opportunity_id, inquiry.contact_id
        items = [{
            'source_item_id': inquiry.id, 'sku_id': None, 'inquiry_id': inquiry.id,
            'inquiry_no': inquiry.inquiry_no, 'sku_code': None, 'name': inquiry.title,
            'specification': inquiry.description,
            'original_quantity': str(inquiry.quantity) if inquiry.quantity is not None else None,
            'remark': inquiry.remark,
        }]
    if not customer_id:
        raise AppError(ErrorCode.PARAM_ERROR, '来源尚未关联客户，请先补客户再打样', 422)
    customer = await customer_service.get_visible_customer(session, user, customer_id)
    from app.modules.product.service import cleared_code_ids
    cleared = await cleared_code_ids(session, (item['sku_id'] for item in items))
    if cleared:
        items = [item for item in items if item['sku_id'] not in cleared]
        if not items:
            raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "原报价商品编码已删除，请重新选择商品", 409)
    opportunity_id = None
    if contact_id is not None:
        await quote_service.require_quote_customer_contact(session, customer_id, contact_id)
    return {'source': context, 'customer_id': customer_id, 'customer_name': customer.name,
            'opportunity_id': opportunity_id, 'contact_id': contact_id,
            'opportunity_title': None,
            'owner_id': user.id,
            'items': items}


async def create_from_source(session, user, payload, *, ip=None):
    key = str(payload.request_key)
    content = payload.model_dump(mode='json', exclude={'request_key'})
    if not content.get('use_dingtalk'):content.pop('use_dingtalk',None)  # 兼容旧请求摘要。
    if not content.get('inquiry_image_ids'):
        content.pop('inquiry_image_ids', None)  # 保持旧版幂等摘要
    digest = hashlib.sha256(json.dumps(content,
                            sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    # 同 key 串行化；不用外部锁，事务失败时一并释放。
    from sqlalchemy import text
    # SQLite（内存测试/本地开发）没有 PostgreSQL advisory lock；幂等键仍由
    # 唯一约束兜底，生产 PostgreSQL 才启用事务锁来串行化同 key 请求。
    try:
        dialect = session.get_bind().dialect.name
    except Exception:  # noqa: BLE001
        dialect = ""
    if dialect == "postgresql":
        await session.execute(text('SELECT pg_advisory_xact_lock(:key)'),
                              {'key': int.from_bytes(hashlib.sha256(key.encode()).digest()[:8], 'big', signed=True)})
    existing = (await session.execute(select(SampleRequest).where(SampleRequest.request_key == key))).scalar_one_or_none()
    if existing:
        if existing.created_by != user.id:
            raise AppError(ErrorCode.FORBIDDEN, '该请求编号不可使用', 403)
        if existing.request_hash != digest:
            raise AppError(ErrorCode.PARAM_ERROR, '该请求编号已用于其他打样内容，请重新发起', 409)
        await service.get_visible_or_404(session, user, existing.id)
        return existing, True
    source = await load_source(session, user, quote_version_id=payload.quote_version_id, inquiry_id=payload.inquiry_id)
    available = {row['source_item_id']: row for row in source['items']}
    owner_id = payload.owner_id or user.id
    from app.modules.user.model import User

    owner = await session.get(User, owner_id)
    if owner is None:
        raise AppError(ErrorCode.NOT_FOUND, f"负责人 id={owner_id} 不存在", 404)
    if owner.status != "active":
        raise AppError(ErrorCode.PARAM_ERROR, f"负责人「{owner.name}」已停用", 422)
    if any(row.source_item_id not in available for row in payload.items):
        raise AppError(ErrorCode.PARAM_ERROR, '所选明细不属于该来源版本', 422)
    if payload.quote_version_id:
        ids = {available[row.source_item_id]["inquiry_id"] for row in payload.items} - {None}
        if ids:
            inquiries = (await session.scalars(select(CustomInquiry).where(CustomInquiry.id.in_(ids))
                         .order_by(CustomInquiry.id).with_for_update().execution_options(populate_existing=True))).all()
            if len(inquiries) != len(ids) or any(i.deleted_at or i.status == "archived" for i in inquiries):
                raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "所选明细包含已归档或不可用的询价，请重新选择", 409)
    images = sorted(set(payload.inquiry_image_ids))
    if images:
        if not user.has('file:view') or not user.has('file:manage'):
            raise AppError(ErrorCode.FORBIDDEN, '带入产品图案需要文件查看和管理权限', 403)
        linked = (await session.execute(
            select(FileRecord.id).join(BusinessFile, BusinessFile.file_id == FileRecord.id)
            .where(BusinessFile.business_type == 'inquiry', BusinessFile.business_id == payload.inquiry_id,
                   BusinessFile.category.is_distinct_from('oa_attachment'), FileRecord.id.in_(images),
                   FileRecord.mime_type.in_(['image/jpeg', 'image/png']))
            .order_by(FileRecord.id).with_for_update()
        )).scalars().all()
        if set(images) != set(linked):
            raise AppError(ErrorCode.PARAM_ERROR, '原询价图案已变更或格式不支持，请重新打开申请核对', 422)
    sample = SampleRequest(customer_id=source['customer_id'], opportunity_id=source['opportunity_id'],
                           contact_id=source['contact_id'], owner_id=owner_id,
                           status='pending', requested_at=service.now(), created_at=service.now(), remark=payload.remark, source_context={**source['source'], 'dingtalk_oa': {'mode': 'standalone', 'fields': {}}},
                           request_key=key, request_hash=digest, created_by=user.id)
    session.add(sample)
    await session.flush()
    for file_id in images:
        session.add(BusinessFile(business_type='sample', business_id=sample.id,
                                 file_id=file_id, category='sample_reference'))
    for selected in payload.items:
        original = available[selected.source_item_id]
        session.add(SampleItem(sample_request_id=sample.id, sku_id=original['sku_id'],
                    inquiry_id=original['inquiry_id'], inquiry_no_snapshot=original['inquiry_no'],
                    item_name=original['name'], source_snapshot=original,
                    original_quantity=Decimal(original['original_quantity']) if original['original_quantity'] is not None else None, quantity=selected.quantity,
                    specification=selected.specification if selected.specification is not None else original['specification'],
                    remark=selected.remark if selected.remark is not None else original['remark']))
    await session.flush()
    await write_audit(session, operator_id=user.id, action='create', business_type='sample',
                      business_id=sample.id, after={'source': source['source'], 'item_count': len(payload.items)}, ip=ip)
    await customer_service.touch_progress(session, sample.customer_id)
    return sample, False
