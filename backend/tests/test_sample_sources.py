from decimal import Decimal
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.modules.sample.model import SampleItem
from app.modules.sample.schema import SampleFromSource, SampleSource
from app.modules.sample.service import serialize_item


@pytest.mark.parametrize('payload', [{}, {'quote_version_id': 1, 'inquiry_id': 2}, {'inquiry_id': 0}])
def test_source_requires_one_valid_reference(payload):
    with pytest.raises(ValidationError):
        SampleSource(**payload)


def test_default_one_does_not_require_procurement_quantity():
    payload = SampleFromSource(inquiry_id=1, request_key=uuid4(), items=[{'source_item_id': 1}])
    assert payload.items[0].quantity == Decimal(1)


@pytest.mark.parametrize('quantity', [0, -1, '1.0001', '10000000000000'])
def test_invalid_sample_quantity_rejected(quantity):
    with pytest.raises(ValidationError):
        SampleFromSource(inquiry_id=1, request_key=uuid4(), items=[{'source_item_id': 1, 'quantity': quantity}])


def test_repeated_source_item_rejected():
    with pytest.raises(ValidationError):
        SampleFromSource(inquiry_id=1, request_key=uuid4(), items=[{'source_item_id': 1}, {'source_item_id': 1}])


def test_serialization_keeps_source_and_sample_quantities_and_specs_separate():
    item = SampleItem(id=1, sample_request_id=2, item_name='原名称', original_quantity=Decimal(10000),
                      quantity=Decimal(2), specification='本次规格', remark='本次备注',
                      source_snapshot={'name': '原名称', 'sku_code': 'ORIGINAL', 'original_quantity': '10000',
                                       'specification': '原规格', 'remark': '原备注'})
    result = serialize_item(item)
    assert result['original_quantity'] == 10000 and result['quantity'] == 2
    assert result['source_snapshot']['original_quantity'] == '10000'
    assert result['differences'] == {'quantity_changed': True, 'specification_changed': True, 'remark_changed': True}
    assert result['specification'] == '本次规格'


def test_inquiry_sample_pieces_and_image_scope():
    with pytest.raises(ValidationError):
        SampleFromSource(inquiry_id=1, request_key=uuid4(), items=[{'source_item_id': 1, 'quantity': '1.5'}])
    with pytest.raises(ValidationError):
        SampleFromSource(quote_version_id=1, inquiry_image_ids=[1], request_key=uuid4(), items=[{'source_item_id': 1}])


@pytest.mark.anyio
async def test_inquiry_sample_carries_only_its_own_images(monkeypatch, tmp_path):
    from sqlalchemy.orm import Session
    from sqlalchemy import select
    from tests.test_oa_sample_inquiry_flow import _engine
    from tests.conftest import SyncSessionAsAsync, make_user, follow_customer
    from app.core.errors import AppError
    from app.modules.customer.model import Customer
    from app.modules.file.model import BusinessFile, FileRecord
    from app.modules.inquiry.model import CustomInquiry
    from app.modules.sample.sources import create_from_source
    from app.modules.user.model import User
    from app.modules.oa import sample as oa_sample

    engine = _engine()
    SampleItem.__table__.create(engine, checkfirst=True)
    with Session(engine) as raw:
        actor = make_user(101, permissions=('sample:manage','quote:view','file:view','file:manage'))
        raw.add(User(id=101, name='测试', username='test', password_hash='x', status='active'))
        raw.add(Customer(id=1, name='测试客户', owner_id=101))
        raw.add(CustomInquiry(id=2, title='浴桶', customer_id=1, quantity=1000,
                              description='原规格', created_by=101, inquiry_no='XQ-2'))
        for i in (1, 2, 3):
            raw.add(FileRecord(id=i, object_key=str(i), file_name=f'{i}.png', mime_type='image/png', size=1))
            raw.add(BusinessFile(file_id=i, business_type='inquiry', business_id=3 if i == 3 else 2,
                                 category='oa_attachment' if i == 2 else None))
        raw.flush()
        follow_customer(raw, 1, 101)
        raw.commit()
        session = SyncSessionAsAsync(raw)
        def payload(image):
            return SampleFromSource(inquiry_id=2, request_key=uuid4(), inquiry_image_ids=[image],
                                    items=[{'source_item_id':2, 'quantity':2, 'specification':'新规格'}])
        for invalid in [2, 3]:
            with pytest.raises(AppError, match='原询价图案'):
                await create_from_source(session, actor, payload(invalid))
        body = payload(1)
        sample, replay = await create_from_source(session, actor, body)
        assert not replay
        raw.commit()
        assert (await create_from_source(session, actor, body))[1]
        item = raw.scalar(select(SampleItem))
        assert item.quantity == 2 and item.original_quantity == 1000 and item.specification == '新规格'
        assert item.source_snapshot['specification'] == '原规格'
        assert list(raw.scalars(select(BusinessFile.file_id).where(BusinessFile.business_type=='sample'))) == [1]
        with pytest.raises(AppError, match='Excel'):
            await oa_sample._selected_detail_files(session, actor, sample, [1])
        raw.add(FileRecord(id=4, object_key='4', file_name='明细.xlsx', size=1))
        raw.add(BusinessFile(file_id=4, business_type='sample', business_id=sample.id, category='sample_details'))
        raw.commit()
        for name in ['1', '4']:
            (tmp_path / name).write_bytes(b'a')
        monkeypatch.setattr(oa_sample, 'absolute_path', lambda key: tmp_path / key)
        async def upload(actor, name, content, mime):
            return {'name': name}
        monkeypatch.setattr(oa_sample.client, 'upload_file', upload)
        result = await oa_sample._selected_detail_files(session, actor, sample, [4, 1], applicant='test')
        assert [r['name'] for r in result] == ['明细.xlsx', '1.png']
    engine.dispose()
