"""商品资料回写一档回归：差量入箱/身份门槛/防回环/失败重试/清空语义。"""

from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.modules.product import writeback as wb
from app.core.errors import AppError
from app.modules.product.model import JstWritebackJob, Product, Sku
from conftest import SyncSessionAsAsync, make_engine

NOW = datetime(2026, 12, 9, 8, 0, tzinfo=UTC)


def test_edit_requires_enabled_writeback_and_verified_fields(monkeypatch):
    monkeypatch.setattr(wb.settings, 'jst_product_writeback_enabled', False)
    with pytest.raises(AppError, match='在聚水潭修改'):
        wb.require_verified_edit(['name'])
    monkeypatch.setattr(wb.settings, 'jst_product_writeback_enabled', True)
    wb.require_verified_edit(['name'])
    with pytest.raises(AppError, match='在聚水潭修改'):
        wb.require_verified_edit(['name', 'remark'])
    with pytest.raises(AppError, match='在聚水潭修改'):
        wb.require_verified_edit(['specification'], is_sku=True)


@pytest.fixture
def box():
    engine = make_engine()
    for model in (Product, Sku, JstWritebackJob):
        model.__table__.create(engine, checkfirst=True)
    with Session(engine, expire_on_commit=False) as db:
        yield db, SyncSessionAsAsync(db)
    engine.dispose()


@pytest.fixture
def seeded(box):
    db, session = box
    product = Product(id=1, name='老名字', jst_style_code='STYLE-A')
    matched = Sku(id=11, product_id=1, sku_code='S-1', jst_id='JST-1')
    unmatched = Sku(id=12, product_id=1, sku_code='S-2')
    bundle = Sku(id=13, product_id=1, sku_code='S-3', jst_id='JST-3', jst_bundle_code='B-1')
    db.add_all([product, matched, unmatched, bundle])
    db.commit()
    return db, session, product, matched


@pytest.mark.anyio
async def test_enqueue_only_changed_and_matched(seeded):
    db, session, product, matched = seeded
    n = await wb.enqueue_product_writeback(
        session, product, {'name': '新名字', 'description': '不入箱'}, operator_id=9)
    await session.flush()
    assert n == 1  # 只有已匹配身份的普通 SKU；未匹配/组合装都不入箱
    job = db.scalar(select(JstWritebackJob))
    assert job.payload == {'name': '新名字'}
    assert job.jst_sku_id == 'S-1' and job.jst_i_id == 'STYLE-A'
    assert job.status == 'pending'


@pytest.mark.anyio
async def test_no_identity_no_job(box):
    db, session = box
    product = Product(id=2, name='无身份产品')
    sku = Sku(id=21, product_id=2, sku_code='S-21', jst_id='JST-21')
    db.add_all([product, sku])
    db.commit()
    assert await wb.enqueue_product_writeback(session, product, {'name': 'x'}, operator_id=None) == 0
    assert await wb.enqueue_sku_writeback(session, sku, product, {'specification': 'x'}, operator_id=None) == 0
    assert db.scalar(select(JstWritebackJob)) is None


@pytest.mark.anyio
async def test_sku_spec_and_clear_semantics(seeded):
    db, session, product, matched = seeded
    n = await wb.enqueue_sku_writeback(session, matched, product,
                                       {'specification': None, 'source_image_url': 'http://x/a.png'},
                                       operator_id=9)
    await session.flush()
    assert n == 1
    job = db.scalar(select(JstWritebackJob))
    # 本地显式清空 → 官方"传空清空"；没改的字段一个都不带
    assert job.payload == {'properties_value': '', 'sku_pic': 'http://x/a.png'}


@pytest.mark.anyio
async def test_process_success_failure_and_retry(seeded):
    db, session, product, matched = seeded
    await wb.enqueue_product_writeback(session, product, {'name': '新名字'}, operator_id=9)
    await session.commit()
    calls = []

    async def writer(items):
        calls.append(items)
        if len(calls) <= wb.MAX_ATTEMPTS:
            return {'code': '130', 'msg': '参数错误'}
        return {'code': '0', 'msg': '执行成功'}
    for _ in range(wb.MAX_ATTEMPTS):
        result = await wb.process_pending(session, writer=writer, now=NOW)
        assert result['success'] == 0
    job = db.scalar(select(JstWritebackJob))
    assert job.status == 'failed' and job.attempts == wb.MAX_ATTEMPTS and job.last_error
    # 失败后不再自动重发
    again = await wb.process_pending(session, writer=writer, now=NOW)
    assert again['picked'] == 0
    await wb.retry_job(session, job.id)
    await session.commit()
    result = await wb.process_pending(session, writer=writer, now=NOW)
    assert result['success'] == 1
    job = db.scalar(select(JstWritebackJob))
    assert job.status == 'success' and job.finished_at == NOW
    # 上传内容只含差量 + 身份
    assert calls[-1] == [{'sku_id': 'S-1', 'i_id': 'STYLE-A', 'name': '新名字'}]


@pytest.mark.anyio
async def test_process_skips_old_job_that_contains_jst_autoid(seeded):
    db, session, product, matched = seeded
    await wb.enqueue_product_writeback(session, product, {'name': '新名字'}, operator_id=9)
    await session.flush()
    job = db.scalar(select(JstWritebackJob))
    job.jst_sku_id = matched.jst_id
    await session.commit()

    async def writer(_items):
        pytest.fail('Autoid must never be sent as a product code')

    assert await wb.process_pending(session, writer=writer, now=NOW) == {'picked': 1, 'success': 0, 'failed': 1}
    assert job.status == 'failed'
    assert '未发送回写' in job.last_error


@pytest.mark.anyio
async def test_sync_path_never_enqueues(seeded, monkeypatch):
    """防回环：聚水潭→CRM 同步模块不引用入箱函数（结构性保证）。"""
    import app.modules.product.jst_sync as sync
    source = open(sync.__file__, encoding='utf-8').read()
    assert 'enqueue_product_writeback' not in source and 'enqueue_sku_writeback' not in source
