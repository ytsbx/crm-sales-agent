"""聚水潭改名待确认回归。

核心口径：同步发现改名只登记、不覆盖；管理员点“采用聚水潭”才改本地名，
点“保留 CRM”后同名不再重复提醒。通知按产品聚合，没有收件人时保留未通知状态。
"""

from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from app.modules.notification import service as notification_service
from app.modules.product import name_changes as svc
from app.modules.product.model import Product, ProductNameChange, Sku
from test_jst_product_sync import catalog


def _product(db, name="猫窝坐垫"):
    product = Product(name=name, jst_style_code=f"STYLE-{name}")
    db.add(product)
    db.flush()
    return product


@pytest.mark.anyio
async def test_record_name_change_updates_one_pending_and_supersedes_when_matched(catalog):
    db, session = catalog
    product = _product(db)
    first, changed = await svc.record_name_change(
        session, entity_type="product", entity_id=product.id, product_id=product.id,
        local_name="猫窝坐垫", external_name="聚水潭新名",
    )
    assert changed is True and first.status == "pending"

    same, changed = await svc.record_name_change(
        session, entity_type="product", entity_id=product.id, product_id=product.id,
        local_name="猫窝坐垫", external_name="聚水潭新名",
    )
    assert changed is False and same.id == first.id
    assert db.scalars(select(ProductNameChange)).all() == [first]

    first.notified_at = datetime.now(UTC)
    changed_name, changed = await svc.record_name_change(
        session, entity_type="product", entity_id=product.id, product_id=product.id,
        local_name="猫窝坐垫", external_name="聚水潭又改名",
    )
    assert changed is True and changed_name.id == first.id
    assert changed_name.external_name == "聚水潭又改名"
    assert changed_name.notified_at is None

    matched, changed = await svc.record_name_change(
        session, entity_type="product", entity_id=product.id, product_id=product.id,
        local_name="聚水潭又改名", external_name="聚水潭又改名",
    )
    assert matched is None and changed is False
    assert first.status == svc.SUPERSEDED and first.resolution == "matched"


@pytest.mark.anyio
async def test_resolve_use_external_and_keep_local(catalog):
    db, session = catalog
    product = _product(db)

    change, _ = await svc.record_name_change(
        session, entity_type="product", entity_id=product.id, product_id=product.id,
        local_name=product.name, external_name="聚水潭正式名",
    )
    applied, before = await svc.resolve_name_change(
        session, change_id=change.id, resolution="use_external", note="按聚水潭统一", user_id=101,
    )
    assert product.name == "聚水潭正式名"
    assert applied.status == "applied" and applied.resolution == "use_external"
    assert applied.resolved_by == 101 and applied.note == "按聚水潭统一"
    assert before["local_name"] == "猫窝坐垫"

    second, _ = await svc.record_name_change(
        session, entity_type="product", entity_id=product.id, product_id=product.id,
        local_name=product.name, external_name="聚水潭第二版",
    )
    kept, _ = await svc.resolve_name_change(
        session, change_id=second.id, resolution="keep_local", note=None, user_id=102,
    )
    assert product.name == "聚水潭正式名"
    assert kept.status == "kept" and kept.resolution == "keep_local"

    # 保留后聚水潭再报同一个名字，不再弹一条新的。
    repeated, changed = await svc.record_name_change(
        session, entity_type="product", entity_id=product.id, product_id=product.id,
        local_name=product.name, external_name="聚水潭第二版",
    )
    assert repeated is None and changed is False

    # 聚水潭第三次改名，仍要重新问。
    third, changed = await svc.record_name_change(
        session, entity_type="product", entity_id=product.id, product_id=product.id,
        local_name=product.name, external_name="聚水潭第三版",
    )
    assert changed is True and third.status == "pending"


@pytest.mark.anyio
async def test_notify_groups_by_product_and_retries_without_recipient(catalog, monkeypatch):
    db, session = catalog
    product = _product(db)
    sku = Sku(product_id=product.id, sku_code="SKU-NAME-1", name="橙色坐垫", unit="件")
    db.add(sku)
    db.flush()
    await svc.record_name_change(
        session, entity_type="product", entity_id=product.id, product_id=product.id,
        local_name=product.name, external_name="聚水潭产品名",
    )
    await svc.record_name_change(
        session, entity_type="sku", entity_id=sku.id, product_id=product.id,
        local_name=sku.name, external_name="橙色坐垫新版",
    )

    calls: list[dict] = []

    async def no_recipient(session_, **kwargs):
        calls.append(kwargs)
        return 0

    monkeypatch.setattr(notification_service, "notify_approvers", no_recipient)
    assert await svc.notify_pending_name_changes(session, {product.id}) == 0
    assert len(calls) == 1
    assert calls[0]["permission_code"] == "product:manage"
    assert calls[0]["type_"] == "product_field_change"
    assert calls[0]["business_type"] == "product_field_change"
    assert calls[0]["business_id"] > 0
    assert "2 个字段" in calls[0]["content"]
    assert "产品名称「猫窝坐垫」→「聚水潭产品名」" in calls[0]["content"]
    assert "SKU 名称「橙色坐垫」→「橙色坐垫新版」" in calls[0]["content"]
    assert all(row.notified_at is None for row in db.scalars(select(ProductNameChange)).all())

    async def has_recipient(session_, **kwargs):
        calls.append(kwargs)
        return 1

    monkeypatch.setattr(notification_service, "notify_approvers", has_recipient)
    assert await svc.notify_pending_name_changes(session, {product.id}) == 1
    assert all(row.notified_at is not None for row in db.scalars(select(ProductNameChange)).all())
    # 已经通知过的不再重复发。
    assert await svc.notify_pending_name_changes(session, {product.id}) == 0


@pytest.mark.anyio
async def test_list_and_count_include_product_name_and_sku_code(catalog):
    db, session = catalog
    product = _product(db)
    sku = Sku(product_id=product.id, sku_code="SKU-LIST-1", name="旧 SKU 名", unit="件")
    db.add(sku)
    db.flush()
    await svc.record_name_change(
        session, entity_type="product", entity_id=product.id, product_id=product.id,
        local_name=product.name, external_name="新产品质量名",
    )
    await svc.record_name_change(
        session, entity_type="sku", entity_id=sku.id, product_id=product.id,
        local_name=sku.name, external_name="新 SKU 名",
    )
    page = await svc.list_name_changes(session, page=1, page_size=20)
    assert page["total"] == 2 and len(page["items"]) == 2
    assert {item["product_name"] for item in page["items"]} == {"猫窝坐垫"}
    sku_item = next(item for item in page["items"] if item["entity_type"] == "sku")
    assert sku_item["entity_code"] == "SKU-LIST-1"
    assert await svc.count_pending_name_changes(session) == 2
