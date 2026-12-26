import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.requests import Request

from app.core.audit import AuditLog
from app.core.deps import get_current_user
from app.core.errors import AppError, register_exception_handlers
from app.modules.product import jst_sync, packing_links as packing
from app.modules.product.field_overrides import mark_manual_override
from app.modules.product.model import Product, Sku
from app.modules.product.router import edit_packaging, packing_batch_edit
from app.modules.product.schema import PackingBatch, SkuUpdate
from conftest import make_user
from test_jst_product_sync import catalog, record
from test_product_bundles import bundles
from test_product_sku_overview import _client


pytestmark = pytest.mark.anyio
request = Request({'type': 'http', 'headers': []})
user = make_user(1, permissions={'product:view'})
DIMENSIONS = (710, 105, 720)


@pytest.fixture
async def styles(bundles):
    db, session = bundles
    await jst_sync.apply_records(session, [
        record(1, name='折叠浴桶【椭圆】粉色95*55*55', unit='个'),
        record(2, name='折叠浴桶【椭圆】粉色95*55*55', unit='个'),
        record(3, i_id='STYLE-B', name='折叠浴桶【椭圆】蓝色;95×55×55cm', unit='个', pic='https://example.org/3.jpg'),
        record(4, i_id='STYLE-B', name='折叠浴桶【椭圆】粉色95*55*55', unit='个'),
    ])
    for product in db.scalars(select(Product)):
        product.product_category_code = 'tub'
        product.style_category_code = 'folding'
    source, peer, chosen, other = db.scalars(select(Sku).order_by(Sku.id)).all()
    source.bulk_length, source.bulk_width, source.bulk_height = DIMENSIONS
    source.carton_length, source.carton_width, source.carton_height, source.carton_qty = 750, 450, 750, 4
    db.commit()
    return db, session, source, peer, chosen, other


def proposal(source, changes=None):
    if changes is None:
        changes = dict(zip(packing.INNER, packing.values(source, packing.INNER)))
    old = {k: str(getattr(source, k)) if getattr(source, k) is not None else None for k in changes}
    return {"changes": changes, "expected_fields": old}


async def links(session, source, changes=None, viewer=user):
    payload = PackingBatch(**proposal(source, changes))
    return (await packing_batch_edit(source.id, payload, request, viewer, session))["data"]


def target(preview, sku):
    row = next(item for item in preview["items"] + preview["copy_items"] if item["id"] == sku.id)
    return {"id": sku.id, "version": row["version"]}


async def confirm(session, source, preview, *selected):
    old = preview["source"]["current"]
    payload = PackingBatch(changes=preview["changes"], baseline=preview["source"]["version"],
                           expected_fields={k: None if old[k] is None else str(old[k]) for k in preview["changes"]},
                           targets=[s if isinstance(s, dict) else target(preview, s) for s in selected])
    return (await packing_batch_edit(source.id, payload, request, user, session))["data"]["count"]


@pytest.mark.parametrize('link_peer', [False, True])
async def test_copy_only_selected_inner_dimensions_without_parent(styles, link_peer):
    db, session, source, peer, chosen, other = styles
    preview = await links(session, source)
    assert [item['id'] for item in preview['items']] == [peer.id]
    candidates = {item['id']: item for item in preview['copy_items']}
    assert set(candidates) == {chosen.id, other.id}
    row = candidates[chosen.id]
    assert row['style_code'] == 'STYLE-B' and row['source_image_url'] == chosen.source_image_url
    assert row['size_label'] == '95 × 55 × 55 cm' and row['version']
    ids = [peer.id] if link_peer else []
    selected = [chosen, peer] if link_peer else [chosen]
    assert await confirm(session, source, preview, *selected) == 2 + len(ids)
    db.expire_all()
    assert packing.values(chosen, packing.INNER) == DIMENSIONS
    assert packing.values(chosen, packing.FIELDS[3:]) == (None,) * 4
    assert all(chosen.manual_fields['fields'][key]['by'] == user.id for key in packing.INNER)
    assert not chosen.manual_fields.get('packing_parent')
    assert packing.vacant(other, packing.INNER) and not (other.manual_fields or {}).get('packing_parent')
    audit = {entry.business_id: entry.after_data for entry in db.scalars(select(AuditLog).where(
        AuditLog.business_type == 'sku', AuditLog.operator_id == user.id,
    ))}
    assert set(audit) == {chosen.id, *ids}
    assert audit[chosen.id]['packing_copy_from'] == source.sku_code

    source.bulk_length = 730
    db.commit()
    assert not await packing.dependents(session, source)
    assert packing.values(await packing.view(session, chosen), packing.INNER) == DIMENSIONS
    assert (await packing.view(session, peer)).bulk_length == (710 if link_peer else None)
    assert (await packing.view(session, other)).bulk_length is None


async def test_http_preview_legacy_guard_and_versioned_copies(styles):
    db, session, source, peer, chosen, other = styles
    path = f'/skus/{source.id}/packing-batch'
    body = proposal(source, dict(zip(packing.INNER, DIMENSIONS)))
    async with _client(session) as client:
        app = client._transport.app
        register_exception_handlers(app)
        app.dependency_overrides[get_current_user] = lambda: make_user()
        assert (await client.post(path, json=body)).status_code == 403
        app.dependency_overrides[get_current_user] = lambda: user
        preview = (await client.post(path, json=body)).json()['data']
        assert (await client.post(f'/skus/{source.id}/packing-links', json=[peer.id])).status_code == 409
        assert (await client.post(path, json={**body, 'targets': []})).status_code == 400
        body['baseline'] = preview['source']['version']
        assert (await client.post(path, json={**body, 'targets': [{'id': chosen.id}]})).status_code == 400
        body['targets'] = [target(preview, peer), target(preview, chosen)]
        assert (await client.post(path, json=body)).json()['data']['count'] == 3
        assert (await client.post(path, json=body)).status_code == 409
    db.expire_all()
    assert packing.values(peer, packing.INNER) == DIMENSIONS and not peer.manual_fields.get('packing_parent')
    assert packing.values(chosen, packing.INNER) == DIMENSIONS and packing.vacant(other, packing.INNER)


async def test_cleared_copy_reenters_preview_and_requires_fresh_confirmation(styles):
    db, session, source, _, chosen, other = styles
    preview = await links(session, source)
    await confirm(session, source, preview, chosen)
    cleared = SkuUpdate(**dict.fromkeys(packing.INNER),
                        expected_fields=dict(zip(packing.INNER, map(str, DIMENSIONS))))
    await edit_packaging(chosen.id, cleared, request, user, session)
    renewed = await links(session, source)
    assert target(renewed, chosen)['version'] != target(preview, chosen)['version']
    with pytest.raises(AppError) as error:
        await confirm(session, source, preview, chosen)
    assert error.value.http_status == 409
    db.rollback()
    await edit_packaging(source.id, SkuUpdate(bulk_length=730, expected_fields={'bulk_length': '710'}),
                         request, user, session)
    db.expire_all()
    assert packing.values(await packing.view(session, chosen), packing.INNER) == (None,) * 3
    latest = await links(session, source)
    assert [row['id'] for row in latest['copy_items']] == [chosen.id, other.id]
    assert await confirm(session, source, latest, chosen) == 2
    assert chosen.bulk_length == 730 and not chosen.manual_fields.get('packing_parent')


async def test_wrong_version_rejects_entire_batch(styles):
    db, session, source, peer, chosen, other = styles
    preview = await links(session, source)
    wrong = {'id': other.id, 'version': '0' * 64}
    with pytest.raises(AppError) as error:
        await confirm(session, source, preview, peer, chosen, wrong)
    assert error.value.http_status == 409
    db.rollback()
    for sku in (peer, chosen, other):
        assert packing.vacant(sku, packing.INNER) and not (sku.manual_fields or {}).get('packing_parent')


@pytest.mark.parametrize('field,value', [
    ('product_category_code', 'other'), ('style_category_code', 'other'),
    ('style_category_code', None), ('jst_style_code', None), ('jst_style_code', 'style-a'),
])
async def test_missing_style_or_different_classification_excludes_copies(styles, field, value):
    db, session, source, peer, chosen, _ = styles
    setattr(db.get(Product, chosen.product_id), field, value)
    db.commit()
    preview = await links(session, source)
    assert not preview['copy_items']
    assert [item['id'] for item in preview['items']] == [peer.id]


@pytest.mark.parametrize('protected', [
    {'bulk_length': DIMENSIONS[0]}, {'jst_bundle_code': 'KIT-4'},
    {'package_type': '压缩袋'}, {'standard_package': '加盖款'}, {'height': 880},
    {'material_attributes': {'fabric_gsm': 600}},
    {'manual_fields': {'packing_parent': 3}}, {'manual_fields': {'packing_hold': {'bulk': ['710', '105', '720']}}},
    {'carton_length': 500, 'carton_width': 500, 'carton_height': 500},
])
async def test_skip_protected_item_without_losing_valid_candidate(styles, protected):
    db, session, source, _, chosen, other = styles
    for key, value in protected.items():
        setattr(other, key, value)
    db.commit()
    assert [row['id'] for row in (await links(session, source))['copy_items']] == [chosen.id]


@pytest.mark.parametrize('change', ['edit', 'clear', 'disable', 'conflict', 'source', 'photo'])
async def test_recheck_after_preview_before_writing_either_group(styles, change):
    db, session, source, peer, chosen, other = styles
    preview = await links(session, source)
    db.commit()
    with Session(db.get_bind()) as colleague:
        target = colleague.get(Sku, chosen.id)
        if change == 'edit':
            target.bulk_width = 99
        elif change == 'clear':
            mark_manual_override(target, 'bulk_width', user_id=2)
        elif change == 'disable':
            target.jst_enabled = 0
        elif change == 'photo':
            target.source_image_url = 'https://example.org/new-photo.jpg'
        elif change == 'conflict':
            sibling = colleague.get(Sku, other.id)
            sibling.bulk_length, sibling.bulk_width, sibling.bulk_height = 630, 100, 620
        else:
            colleague.get(Sku, source.id).bulk_length = 690
        colleague.commit()
    with pytest.raises(AppError) as error:
        await confirm(session, source, preview, peer, chosen)
    assert error.value.http_status == 409
    db.rollback()
    assert not (peer.manual_fields or {}).get('packing_parent')
    assert packing.values(chosen, packing.INNER) == (None, 99 if change == 'edit' else None, None)
    if change not in ('source', 'photo'):
        refreshed = {item['id'] for item in (await links(session, source))['copy_items']}
        assert (chosen.id in refreshed) == (change == 'clear')
