from base64 import b64encode
from io import BytesIO
from unittest.mock import AsyncMock

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from openpyxl import load_workbook
from PIL import Image
from sqlalchemy import create_engine, inspect

from app.core.errors import AppError
from app.modules.dingtalk.model import OaInstance
from app.modules.inquiry.model import CustomInquiry
from app.modules.oa import product_code as pc, service
from app.modules.product.model import Sku
from app.modules.quote import jst_order_submit as jst, router
from app.modules.quote.model import QuoteItem
from tests.test_quote_sandbox_order import local, source_case, accounts, ACTOR  # noqa: F401


def test_upgrade():
    migration = ScriptDirectory("alembic").get_revision("121dec20a001").module
    with create_engine("sqlite://").begin() as conn:
        conn.exec_driver_sql("CREATE TABLE quote_items (id INTEGER PRIMARY KEY)")
        conn.exec_driver_sql("INSERT INTO quote_items VALUES (1)")
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()
            assert conn.exec_driver_sql("SELECT * FROM quote_items").one() == (1, None, None)
            migration.downgrade()
            assert len(inspect(conn).get_columns("quote_items")) == 1


@pytest.mark.anyio
async def test_binding(local):
    db, session, calls = local
    item = db.get(QuoteItem, 20)
    item.sku_id = None
    item.sku_code_snapshot = "XQ-333"
    item.inquiry_id = 333
    sku = db.get(Sku, 1)
    sku.jst_enabled = 1
    db.commit()
    choice = jst.FulfillmentSelection(sku_id=1, sku_code="QA-1", previous_sku_id=None)
    with pytest.raises(AppError):
        await jst.bind_fulfillment(session, ACTOR, 20, 20, 20, choice)
    sku.jst_id = "01"
    db.commit()
    assert (await router.fulfillment_skus("QA", ACTOR, session))["data"][0]["id"] == 1
    await jst.bind_fulfillment(session, ACTOR, 20, 20, 20, choice)
    from sqlalchemy import select
    from app.modules.order.jst_quotes import _match_code
    assert item.sku_id is None and item.sku_code_snapshot == "XQ-333"
    assert db.scalar(select(_match_code()).where(QuoteItem.id == 20)) == "QA-1"
    preview = await jst.preview(session, ACTOR, 20, 20)
    assert preview["items"][0]["sku_id"] == "QA-1" and preview["pay_amount"] == 32
    with pytest.raises(AppError):
        await jst.bind_fulfillment(session, ACTOR, 20, 20, 20, choice)
    sku.jst_enabled = 0
    db.commit()
    with pytest.raises(AppError):
        await jst.preview(session, ACTOR, 20, 20)
    assert not calls


@pytest.mark.anyio
async def test_application(local, monkeypatch):
    db, session, _ = local
    inquiry = CustomInquiry(id=333, title="泳池", customer_id=1, created_by=1)
    db.add(inquiry)
    db.commit()
    stream = BytesIO()
    Image.new("RGB", (10, 10)).save(stream, "PNG")
    photo = b64encode(stream.getvalue()).decode()
    form = pc.Application(code_type="基础+组合编码", purpose="销售发货用", sales_customer="客户",
        basic_items=[dict(photo=photo, product_name=name, customized="是", size="2*2*2", weight=2,
                          material="PVC", packing="10*10*10") for name in ["=2+1", "蓝色"]],
        combo_items=[dict(photo=photo, primary_product_code="001", parts=[dict(name="盖", code="002")])])
    monkeypatch.setattr(pc.client, "configured", lambda: True)
    monkeypatch.setattr(pc.client, "resolve_applicant", AsyncMock(return_value="abc"))
    monkeypatch.setattr(pc.client, "list_templates", AsyncMock(return_value=[
        dict(id="template", version=1, code=pc.CODE, applicant=dict(id="u", department_id="d"))]))
    upload = AsyncMock(side_effect=[{"id": str(i)} for i in range(3)] * 2)
    monkeypatch.setattr(pc.client, "upload_file", upload)
    async def create(body):
        assert body["fields"]["basic_items"][1]["files"] == ["1"]
        assert body["fields"]["combo_items"][0]["details"] == ["2"]
        assert body["attachment_ids"] == ["0", "1", "2"]
        return dict(id="approval"+body["external_ref"][-1], external_ref=body["external_ref"], template_code=pc.CODE, status="pending")
    monkeypatch.setattr(pc.client, "create_approval", create)
    result = (await pc.submit(333, form, ACTOR, session))["data"]
    assert result["status"] == "pending"
    ws = load_workbook(BytesIO(upload.await_args_list[0].args[2])).active
    assert ws["C4"].data_type == "s" and ws["C4"].value == "=2+1" and len(ws._images) == 1
    with pytest.raises(AppError):
        await pc.submit(333, form, ACTOR, session)
    row = db.get(OaInstance, result["id"])
    with pytest.raises(AppError):
        await service.apply_adopted_receipt(session, row, {**row.result, "external_ref": "wrong", "status": "approved"})
    assert row.status == "pending"
    monkeypatch.setattr(pc.client, "withdraw_approval", AsyncMock(return_value={**row.result, "status": "withdrawn"}))
    await service.withdraw_self_oa_row(session, row, "撤回")
    assert row.status == "withdrawn"
    again = (await pc.submit(333, form, ACTOR, session))["data"]
    assert again["round"] == 2 and again["id"] != row.id
    row = db.get(OaInstance, again["id"])
    monkeypatch.setattr(pc.client, "get_approval", AsyncMock(return_value={**row.result, "status": "approved"}))
    await service.sync_self_oa_row(session, row)
    assert row.status == "approved" and inquiry.status == "open"
    assert (await pc.records(1, ACTOR, session))["data"]["total"] == 2


@pytest.mark.anyio
async def test_linked_order_blocks_replacement(local):
    from datetime import UTC, datetime
    db, session, _ = local
    item = db.get(QuoteItem, 20)
    item.sku_id = None
    item.sku_code_snapshot = "XQ-333"
    item.inquiry_id = 333
    now = datetime.now(UTC)
    db.add(jst.JstOrder(order_id=77, quote_version_id=20, ordered_at=now, synced_at=now, payload={}))
    db.commit()
    choice = jst.FulfillmentSelection(sku_id=1, sku_code="QA-1", previous_sku_id=None)
    with pytest.raises(AppError) as exc:
        await jst.bind_fulfillment(session, ACTOR, 20, 20, 20, choice)
    assert "已关联聚水潭订单" in exc.value.message
    assert item.fulfillment_sku_id is None


@pytest.mark.anyio
async def test_two_custom_styles_sent_once(local, monkeypatch):
    import sys
    from tests.test_quote_sandbox_order import client
    db, session, _ = local
    first = db.get(QuoteItem, 20)
    first.sku_id = None
    first.inquiry_id, first.sku_code_snapshot, first.quantity = 333, "XQ-333", 2
    db.add(QuoteItem(id=21, quote_version_id=20, inquiry_id=333, sku_code_snapshot="XQ-333",
                     sku_name_snapshot="蓝色", quantity=1, quoted_price=10))
    first_sku = db.get(Sku, 1)
    first_sku.jst_id, first_sku.jst_enabled = "001", 1
    db.add(Sku(id=2, product_id=1, sku_code="QA-2", jst_id="002", jst_enabled=1, name="蓝色"))
    db.commit()
    monkeypatch.setattr(jst.settings, "jst_quote_writer_python", sys.executable)
    monkeypatch.setattr(jst.settings, "jst_quote_write_shop_ids", "123")
    monkeypatch.setattr(jst, "gateway", upload := AsyncMock(return_value={"code": 0}))
    monkeypatch.setattr(jst, "read_page", AsyncMock(return_value={"items": [{
        "order_id": "55", "status": "WaitPay", "shop_id": "123", "online_order_no": "CRM-Q20-V20",
        "shop_buyer_id": "CRM000001", "amount": "32", "freight": "2",
        "items": [{"sku": "QA-1", "quantity": "2", "price": "10"},
                  {"sku": "QA-2", "quantity": "1", "price": "10"}],
    }], "has_next": False}))
    prefix = "/quotes/20/versions/20"
    path = prefix + "/jst-order-submission"
    async with client(session) as http:
        for key in (1, 2):
            res = await http.post(f"{prefix}/items/{19+key}/fulfillment-sku", json={
                "sku_id": key, "sku_code": f"QA-{key}", "previous_sku_id": None})
            assert res.status_code == 200
        data = (await http.get(path)).json()["data"]
        body = dict(kind="custom", shop_id="123", receiver_name="模拟收件人", receiver_phone="13800000000",
                    province="浙江省", city="金华市", district="义乌市", address="模拟地址",
                    confirm_unpaid=True, fingerprint=data["fingerprint"])
        for _ in range(2):
            assert (await http.post(path, json=body)).json()["data"]["order_id"] == "55"
    upload.assert_awaited_once()
    order = upload.await_args.args[1][0]
    assert order["pay_amount"] == 32
    assert [(r["sku_id"], r["qty"]) for r in order["items"]] == [("QA-1", 2), ("QA-2", 1)]
