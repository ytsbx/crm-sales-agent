"""询价审批与打样审批独立，保留打样来源和历史事实。"""
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request

from app.core.audit import AuditLog
from app.core.errors import AppError
from app.modules.oa import inquiry as inquiry_oa
from app.modules.sample import dingtalk as sample_approval
from app.modules.sample import service as sample_service
from app.modules.sample.model import SampleItem, SampleRequest
from conftest import SyncSessionAsAsync, make_user


def request() -> Request:
    return Request({'type': 'http', 'headers': [], 'client': ('127.0.0.1', 1)})


def _tables(db):
    for model in (SampleRequest, SampleItem, AuditLog):
        model.__table__.create(db.get_bind(), checkfirst=True)


def _sample(status='pending', **meta):
    return SampleRequest(
        id=7, status=status, owner_id=1, version=1, customer_id=None, opportunity_id=None,
        made_at=None, shipped_at=None,
        source_context={'dingtalk_oa': {'mode': 'inquiry', 'source_oa_id': 5,
                                       'submitted': True, **meta}},
        created_at=datetime.now(UTC),
    )


@pytest.mark.anyio
async def test_inquiry_approval_sync_keeps_linked_sample_pending(db_session):
    from app.modules.dingtalk.model import OaInstance

    _tables(db_session)
    sample = _sample()
    db_session.add(sample)
    db_session.commit()

    row = OaInstance(id=5, inquiry_id=5, oa_type='inquiry', provider='self_oa', status='pending')
    await inquiry_oa.apply_inquiry_summary(SyncSessionAsAsync(db_session), row, {'status': 'approved'})

    assert row.status == 'approved'
    assert sample.status == 'pending'
    assert sample.approved_at is None
    assert sample.source_context['dingtalk_oa']['source_oa_id'] == 5


@pytest.mark.anyio
@pytest.mark.parametrize('handler', [sample_approval.submit, sample_approval.save_draft])
@pytest.mark.parametrize('mode', ['inquiry', 'standalone'])
async def test_sample_endpoints_reject_inquiry_approval(handler, mode, monkeypatch):
    lookup = AsyncMock()
    monkeypatch.setattr(sample_service, 'get_visible_or_404', lookup)
    with pytest.raises(AppError, match='须单独提交'):
        await handler(
            7, sample_approval.Draft(mode=mode, source_oa_id=5),
            request(), make_user(1, permissions=('sample:manage',)), SimpleNamespace(),
        )
    lookup.assert_not_awaited()


@pytest.mark.anyio
async def test_historical_link_requires_a_sample_approval(db_session):
    from app.modules.dingtalk.model import OaInstance
    from app.modules.oa.business_gates import require_sample_approved

    _tables(db_session)
    OaInstance.__table__.create(db_session.get_bind(), checkfirst=True)
    sample = _sample(status='approved')
    db_session.add_all([
        sample,
        OaInstance(id=5, inquiry_id=7, inquiry_version=1, oa_type='inquiry',
                   provider='self_oa', instance_id='inquiry-7', status='approved',
                   idempotency_key='inquiry-7', submit_round=1, created_at=datetime.now(UTC)),
    ])
    db_session.commit()
    session = SyncSessionAsAsync(db_session)
    with pytest.raises(AppError, match='打样审批尚未通过'):
        await require_sample_approved(session, sample)
    assert sample.status == 'approved'


@pytest.mark.anyio
async def test_item_without_sku_is_treated_as_custom(db_session):
    _tables(db_session)
    sample = SampleRequest(id=7, status='pending', owner_id=1, created_at=datetime.now(UTC))
    db_session.add(sample)
    db_session.add(SampleItem(
        id=1, sample_request_id=7, sku_id=None, inquiry_id=None, item_name='全新产品', quantity=1,
    ))
    db_session.commit()
    assert await sample_service.sample_is_custom(SyncSessionAsAsync(db_session), sample) is True

    item = db_session.get(SampleItem, 1)
    item.sku_id = 3
    db_session.commit()
    assert await sample_service.sample_is_custom(SyncSessionAsAsync(db_session), sample) is False


def test_pending_status_label_distinguishes_not_submitted_and_in_oa():
    from app.modules.sample.service import serialize_request

    def label(submitted, is_custom=True, ship_approval=None):
        sample = SampleRequest(
            id=7, status='pending', owner_id=1, version=1,
            source_context={'dingtalk_oa': {'mode': 'standalone', 'fields': {},
                                           'submitted': submitted}},
        )
        return serialize_request(sample, is_custom=is_custom, ship_approval=ship_approval)['status_label']

    assert label(False) == '待提交审批'
    assert label(True) == '待 OA 审批'
    assert label(False, is_custom=False) == '待提交寄样申请'
    assert label(False, is_custom=False, ship_approval={'status': 'pending'}) == '待寄样审批'


def test_linked_inquiry_status_view_hides_details():
    from app.modules.dingtalk.model import OaInstance

    row = OaInstance(
        id=3, inquiry_id=1, inquiry_version=1, oa_type='inquiry', provider='self_oa',
        instance_id='oa-3', status='approved', submit_round=1, idempotency_key='k',
        attempt_count=1, result={'secret': '询价明细'}, synced_at=datetime.now(UTC),
        created_at=datetime.now(UTC),
    )
    payload = sample_approval._serialize_linked_inquiry_status(row)
    assert payload['status'] == 'approved'
    assert payload['instance_id'] is None
    assert payload['result'] is None
    assert payload['allowed_actions'] == []
    assert '状态' in payload['sync_notice']
