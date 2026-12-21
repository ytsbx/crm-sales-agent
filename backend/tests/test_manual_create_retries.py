"""新建入口的请求回放和旧表单编辑校验，使用隔离 SQLite。"""
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request

from app.core.audit import AuditLog
from app.core.errors import AppError, ErrorCode
from app.modules.cases import router as cases
from app.modules.cases.model import SalesCase
from app.modules.cases.schema import CaseCreate, CaseUpdate
from app.modules.inquiry import router as inquiry
from app.modules.inquiry.model import CustomInquiry
from app.modules.inquiry.schema import CustomInquiryCreate, CustomInquiryUpdate
from app.modules.product import router as product
from app.modules.product.model import Product, Sku
from app.modules.product.schema import ProductCreate, SkuCreate, SkuStandaloneCreate
from app.modules.product_insight import router as insight
from app.modules.product_insight.model import ProductInsight
from app.modules.product_insight.schema import InsightCreate
from app.modules.task import router as task
from app.modules.task.model import Task
from app.modules.task.schema import TaskCreate
from tests.conftest import make_user
from tests.test_user_offboarding import accounts  # noqa: F401


REQUEST = Request({"type": "http", "headers": []})
ACTOR = make_user(1, roles=("admin",), data_scope="all")


@pytest.fixture(autouse=True)
def isolated_inquiry_number(monkeypatch):
    # SQLite fixture loads tables without the production numbering index.
    monkeypatch.setattr(inquiry.svc, "generate_inquiry_no", AsyncMock(return_value="INQ-FIXTURE"))


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["task", "case", "inquiry", "insight", "product", "sku"])
async def test_manual_create_replays_original_record(accounts, kind):
    raw, session = accounts
    from app.modules.settings.model import DictionaryItem
    DictionaryItem.__table__.create(raw.get_bind(), checkfirst=True)
    raw.add(DictionaryItem(type="product_category", code="bath", label="浴桶"))
    raw.flush()
    key = {"request_key": "original-submit"}
    entries = {
        "task": (task.create_task, TaskCreate(title="待办", **key), Task),
        "case": (cases.create_case, CaseCreate(title="案例", **key), SalesCase),
        "inquiry": (inquiry.create_inquiry, CustomInquiryCreate(title="询价", **key), CustomInquiry),
        "insight": (insight.create_insight, InsightCreate(title="洞察", **key), ProductInsight),
        "product": (product.create_product, ProductCreate(name="产品", product_category_code="bath", **key), Product),
        "sku": (product.create_standalone_sku, SkuStandaloneCreate(product_id=901, name="SKU", **key), Sku),
    }
    raw.add(Product(id=901, name="SKU 父产品"))
    raw.commit()
    create, payload, model = entries[kind]
    before = raw.query(model).count()
    first = await create(payload, REQUEST, ACTOR, session)
    replay = await create(payload, REQUEST, ACTOR, session)
    assert first["data"]["id"] == replay["data"]["id"]
    assert raw.query(model).count() == before + 1
    if kind == "sku":
        other_path = await product.create_sku(901, SkuCreate(name="SKU", **key), REQUEST, ACTOR, session)
        assert other_path["data"]["id"] == first["data"]["id"]
    changed = payload.model_copy(update={
        "name" if kind in ("product", "sku") else "title": "不同内容",
    })
    with pytest.raises(AppError) as error:
        await create(changed, REQUEST, ACTOR, session)
    assert error.value.code == ErrorCode.VERSION_CONFLICT
    assert raw.query(model).count() == before + 1


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["case", "inquiry"])
async def test_stale_draft_editor_cannot_overwrite_newer_content(accounts, kind):
    raw, session = accounts
    if kind == "case":
        create, create_payload, edit, edit_schema, model = cases.create_case, CaseCreate, cases.update_case, CaseUpdate, SalesCase
    else:
        create, create_payload, edit, edit_schema, model = inquiry.create_inquiry, CustomInquiryCreate, inquiry.update_inquiry, CustomInquiryUpdate, CustomInquiry
    first = await create(create_payload(title="原草稿"), REQUEST, ACTOR, session)
    record_id = first["data"]["id"]
    version = first["data"]["updated_at"] or first["data"]["created_at"]
    await edit(record_id, edit_schema(title="同事已保存", expected_updated_at=version), REQUEST, ACTOR, session)
    with pytest.raises(AppError) as error:
        await edit(record_id, edit_schema(title="旧表单", expected_updated_at=version), REQUEST, ACTOR, session)
    assert error.value.code == ErrorCode.VERSION_CONFLICT
    assert raw.get(model, record_id).title == "同事已保存"


@pytest.mark.anyio
async def test_inquiry_update_audits_changed_price_and_quantity(accounts):
    raw, session = accounts
    created = await inquiry.create_inquiry(
        CustomInquiryCreate(title="询价", target_price="12.34", quantity="2.125"),
        REQUEST, ACTOR, session,
    )
    record_id = created["data"]["id"]
    await inquiry.update_inquiry(
        record_id, CustomInquiryUpdate(target_price="15.67", quantity=None),
        REQUEST, ACTOR, session,
    )
    await inquiry.update_inquiry(
        record_id, CustomInquiryUpdate(title="改标题", target_price="15.67"),
        REQUEST, ACTOR, session,
    )
    changed, unchanged = raw.query(AuditLog).filter_by(
        business_type="custom_inquiry", business_id=record_id, action="update",
    ).order_by(AuditLog.id).all()
    assert {name: Decimal(value) for name, value in changed.before_data.items()} == {
        "target_price": Decimal("12.34"), "quantity": Decimal("2.125"),
    }
    assert Decimal(changed.after_data["target_price"]) == Decimal("15.67")
    assert changed.after_data["quantity"] is None
    assert unchanged.before_data is None
