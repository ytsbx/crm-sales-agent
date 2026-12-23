from types import SimpleNamespace
from unittest.mock import AsyncMock
from datetime import datetime, UTC

import pytest
from starlette.requests import Request
from conftest import make_user, SyncSessionAsAsync
from app.core.config import settings
from app.core.errors import AppError
from app.modules.inquiry import review as r
from app.modules.oa.business_gates import require_inquiry_items_approved


@pytest.mark.anyio
@pytest.mark.parametrize('subject',list(r.REVIEWERS))
async def test_crm_inquiry(db_session,monkeypatch,subject):
    monkeypatch.setattr(settings,'identity_platform_bindings_enabled',False)
    monkeypatch.setattr(r,'write_audit',AsyncMock())
    for table in [r.OaInstance,r.FileRecord,r.BusinessFile]:
        table.__table__.create(db_session.get_bind(),checkfirst=True)
    session=SyncSessionAsAsync(db_session)
    author=make_user(1,data_scope='all')
    approver=make_user(2,data_scope='all')
    req=Request({'type':'http','headers':[]})
    stamp=datetime.now(UTC)
    db_session.add(r.User(id=2,name='审批人',username='review',status='active',oa_user_id=subject,password_hash='x',created_at=stamp,updated_at=stamp))
    row=r.CustomInquiry(id=9,created_by=1,created_at=stamp,customer_id=3,title='测试',description='棉',quantity=20,
        extra={'oa_draft':{'quote_owner_user_id':next(iter(r.QUOTERS)),'fields':{'reply_date':'2026-12-24','provide_sample':'是','quote_scope':'生产'}}})
    db_session.add(row)
    db_session.flush()
    for n in (1,2):
        db_session.add(r.FileRecord(id=n,object_key=str(n),file_name='test.png',mime_type='image/png',size=100,created_at=stamp))
        db_session.add(r.BusinessFile(file_id=n,business_id=9,business_type='inquiry',created_at=stamp))
    db_session.commit()
    payload=r.Submission(expected_updated_at=row.created_at)
    await r.submit(9,payload,req,author,session)
    assert await r.frozen(session,9)
    assert not (await r.inbox('pending',author,session))['data']
    items=[SimpleNamespace(inquiry_id=9)]
    with pytest.raises(AppError):
        await require_inquiry_items_approved(session,items)
    first,=(await r.inbox('pending',approver,session))['data']
    assert first['details']['photo_ids']==[1,2]
    choice=r.Decision(review_id=first['id'],action='rejected',comment='补图')
    with pytest.raises(AppError):
        await r.decide(9,choice,req,author,session)
    await r.decide(9,choice,req,approver,session)
    assert not await r.frozen(session,9)
    await r.submit(9,payload,req,author,session)
    with pytest.raises(AppError):
        await r.decide(9,choice,req,approver,session)
    current,=(await r.inbox('pending',approver,session))['data']
    choice=r.Decision(review_id=current['id'],action='approved')
    await r.decide(9,choice,req,approver,session)
    with pytest.raises(AppError):
        await r.decide(9,choice,req,approver,session)
    assert not (await r.inbox('pending',approver,session))['data']
    assert len((await r.inbox('mine',author,session))['data'])==2
    await r.service.require_price_approval(session,row)
    await require_inquiry_items_approved(session,items)
