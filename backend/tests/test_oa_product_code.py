from hashlib import sha256
from io import BytesIO
from unittest.mock import AsyncMock

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from fastapi import UploadFile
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
@pytest.mark.parametrize("suggest", [False, True])
async def test_application(local, monkeypatch, suggest):
    db, session, _ = local
    inquiry = CustomInquiry(id=333, title="泳池", customer_id=1, created_by=1)
    db.add(inquiry)
    db.commit()
    sheets = [(await pc.download_template(kind, ACTOR)).body for kind in ("basic", "basic", "combo")]
    assert sha256(sheets[0]).hexdigest() == "f1718211e4df74f5760a17be2ab85dd29dd26874702129cf801be754e9740a42"
    assert sha256(sheets[2]).hexdigest() == "80d7cff191040a458b3d7c7544619645663a89b91cfa86e2138939849aa342d7"
    form = pc.Application(code_type="基础+组合编码", purpose="销售发货用", sales_customer="客户",
        basic_items=[dict(product_name=name, customized="是", size="2*2*2", weight=2) for name in ["红色", "蓝色"]],
        combo_items=[dict(primary_product_code="001")])

    if suggest:
        from app.modules.oa.product_code_sheet import Suggestion
        sku = db.get(Sku, 1)
        sku.jst_id, sku.jst_enabled = "QA-1", 1
        db.commit()
        sheets[1] = (await pc.download_template("basic", ACTOR, "QA-009", session)).body
        form.basic_items[1].suggestion = Suggestion(reference_id=1, reference_code="QA-1", code="QA-009")

    async def submit():
        files = [UploadFile(filename=f"资料{i}.xlsx", file=BytesIO(data)) for i, data in enumerate(sheets)]
        return await pc.submit(333, files, form.model_dump_json(), ACTOR, session)

    monkeypatch.setattr(pc.client, "configured", lambda: True)
    monkeypatch.setattr(pc.client, "resolve_applicant", AsyncMock(return_value="abc"))
    monkeypatch.setattr(pc.client, "list_templates", AsyncMock(return_value=[
        dict(id="template", version=1, code=pc.CODE, applicant=dict(id="u", department_id="d"))]))
    upload = AsyncMock(side_effect=[{"id": str(i)} for i in range(3)] * 2)
    monkeypatch.setattr(pc.client, "upload_file", upload)
    async def create(body):
        assert ("基础商品第2行 QA-009" in body["reason"]) == suggest
        assert "suggestion" not in str(body["fields"])
        assert body["fields"]["basic_items"][1]["files"] == ["1"]
        assert body["fields"]["combo_items"][0]["details"] == ["2"]
        assert body["attachment_ids"] == ["0", "1", "2"]
        return dict(id="approval"+body["external_ref"][-1], external_ref=body["external_ref"], template_code=pc.CODE, status="pending")
    monkeypatch.setattr(pc.client, "create_approval", create)
    from fastapi import FastAPI
    import httpx
    from app.core.deps import get_current_user
    app = FastAPI()
    app.include_router(pc.router)
    app.dependency_overrides[pc.get_db] = lambda: session
    app.dependency_overrides[get_current_user] = lambda: ACTOR
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://isolated") as http:
        path = "/product-code-applications"
        assert (await http.get(path + "/templates/combo")).content == sheets[2]
        response = await http.post(path + "/333", data={"metadata": form.model_dump_json()},
            files=[("files", (f"资料{i}.xlsx", data, pc.MIME)) for i, data in enumerate(sheets)])
        response.raise_for_status()
        result = response.json()["data"]
    assert result["status"] == "pending"
    assert bool(result["suggestions"]) == suggest
    assert ("QA-009" in await pc.code_suggestion.taken_codes(session)) == suggest
    for i, call in enumerate(upload.await_args_list):
        assert call.args[1:] == (f"资料{i}.xlsx", sheets[i], pc.MIME)
    with pytest.raises(AppError):
        await submit()
    row = db.get(OaInstance, result["id"])
    with pytest.raises(AppError):
        await service.apply_adopted_receipt(session, row, {**row.result, "external_ref": "wrong", "status": "approved"})
    assert row.status == "pending"
    monkeypatch.setattr(pc.client, "withdraw_approval", AsyncMock(return_value={**row.result, "status": "withdrawn"}))
    await service.withdraw_self_oa_row(session, row, "撤回")
    assert row.status == "withdrawn"
    again = (await submit())["data"]
    assert again["round"] == 2 and again["id"] != row.id
    row = db.get(OaInstance, again["id"])
    monkeypatch.setattr(pc.client, "get_approval", AsyncMock(return_value={**row.result, "status": "approved"}))
    await service.sync_self_oa_row(session, row)
    assert row.status == "approved" and inquiry.status == "open"
    assert (await pc.records(1, ACTOR, session))["data"]["total"] == 2
    first = (await pc.current(333, ACTOR, session, result["id"]))["data"]["latest"]
    assert first["round"] == 1 and first["status"] == "withdrawn"
    with pytest.raises(AppError):
        await pc.current(333, ACTOR, session, -1)
    assert (await pc.current(333, ACTOR, session))["data"]["latest"]["round"] == 2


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
        "order_id": "55", "status": "WaitPay", "shop_id": "123", "online_order_no": "CRM-72836195",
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
                    delivery_method="现付+送货上门", confirm_unpaid=True, fingerprint=data["fingerprint"])
        for _ in range(2):
            assert (await http.post(path, json=body)).json()["data"]["order_id"] == "55"
    upload.assert_awaited_once()
    order = upload.await_args.args[1][0]
    assert order["pay_amount"] == 32
    assert [(r["sku_id"], r["qty"]) for r in order["items"]] == [("QA-1", 2), ("QA-2", 1)]


@pytest.mark.parametrize("name, content", [("图片.png", b"data"), ("资料.xlsx", b"PKbadzip"), ("空.xlsx", b"")])
def test_invalid_attachment(name, content):
    with pytest.raises(AppError):
        pc.validate_excel(name, content)


@pytest.mark.anyio
async def test_customer_and_oa_choices(local, monkeypatch):
    from fastapi import Response
    from app.modules.customer.model import Customer
    db, session, _ = local
    inquiry = CustomInquiry(id=333, title="泳池", customer_id=1, created_by=1)
    db.add_all([inquiry, Customer(id=81, name="新客户", owner_id=1)])
    db.commit()
    monkeypatch.setattr(pc.client, "configured", lambda: True)
    monkeypatch.setattr(pc.client, "resolve_applicant", AsyncMock(return_value="actor"))
    template = dict(id="t", code=pc.CODE, version=1,
                    applicant=dict(id="a", name="本人", department_id="d", department_name="业务部"),
                    people=[dict(id="b"), dict(id="c")])
    monkeypatch.setattr(pc.client, "list_templates", AsyncMock(return_value=[template]))
    directory = dict(departments=[dict(id="e", name="运营部"), dict(id="f", name="隐藏", restricted=True)],
                     users=[dict(id="b", name="同事", department_id="e", employee_number="private"),
                            dict(id="c", name="隐藏", department_id="f")])
    monkeypatch.setattr(pc.client, "list_directory", AsyncMock(return_value=directory))
    choices = (await pc.options(333, Response(), ACTOR, session))["data"]
    assert choices["applicant"] == "a" and choices["department"] == "d"
    assert "private" not in str(choices) and "隐藏" not in str(choices)
    assert (await pc.current(333, ACTOR, session))["data"]["customer_id"] == 1
    form = pc.Application(code_type="基础商品编码", purpose="销售发货用", customer_id=81,
                          sales_customer="不能以此为准", applicant="b", department="d",
                          basic_items=[dict(product_name="泳池", customized="是", size="1*1*1", weight=1)])
    content = (await pc.download_template("basic", ACTOR)).body
    upload = AsyncMock(return_value={"id": "file"})
    monkeypatch.setattr(pc.client, "upload_file", upload)

    async def send(**changes):
        files = [UploadFile(filename="表格.xlsx", file=BytesIO(content))]
        metadata = form.model_copy(update=changes).model_dump_json()
        return await pc.submit(333, files, metadata, ACTOR, session)

    for changes in (dict(applicant="c"), dict(department="f"), dict(customer_id=99999), dict(customer_id=None)):
        with pytest.raises(AppError):
            await send(**changes)
    upload.assert_not_awaited()

    async def create(body):
        assert body["applicant_dingtalk_user_id"] == "actor"
        fields = body["fields"]
        assert (fields["applicant"], fields["department"], fields["sales_customer"]) == ("b", "d", "新客户")
        assert "customer_id" not in fields
        return dict(id="approved-1", external_ref=body["external_ref"], template_code=pc.CODE, status="pending")
    monkeypatch.setattr(pc.client, "create_approval", create)
    row = db.get(OaInstance, (await send())["data"]["id"])
    assert row.customer_id == 81 and inquiry.customer_id == 1 and row.originator_user_id == "actor"


@pytest.mark.parametrize("reference", ["DZ0061011NL", "DZ3343Q-12", "800605", "N0999", "N999",
                                         "QA-1", "3344MX-12", "蓝色", "99003020108"])
def test_no_sequence_from_format_alone(reference):
    result = pc.code_suggestion.series_hint(reference, False, [], {}, {"99610840901"}, [])
    assert result["code"] is None and result["reason"]


@pytest.mark.anyio
async def test_suggest_known_and_duplicate_codes(local):
    db, session, calls = local
    sku = db.get(Sku, 1)
    sku.jst_id, sku.jst_enabled, sku.sku_code = "DZ0100", 1, "DZ0100"
    db.add(CustomInquiry(id=333, title="泳池", customer_id=1, created_by=1))
    db.add(Sku(id=2, product_id=1, sku_code="dz0101", status="disabled"))
    db.add(Sku(id=3, product_id=1, sku_code="DZ0102", jst_bundle_code="DZ0102", jst_enabled=1))
    db.commit()
    assert (await pc.recommend(333, 1, "basic", ACTOR, session))["data"]["code"] is None
    assert (await pc.recommend(333, 3, "combo", ACTOR, session))["data"]["code"] is None
    assert [s["id"] for s in (await router.fulfillment_skus("DZ", ACTOR, session, "combo"))["data"]] == [3]
    with pytest.raises(AppError):
        await pc.recommend(333, 3, "basic", ACTOR, session)
    def form(*codes):
        return pc.Application(code_type="基础商品编码", purpose="大货生产用", basic_items=[
            dict(product_name="泳池", customized="是", size="3m", weight=1,
                 suggestion=dict(reference_id=1, reference_code="DZ0100", code=code)) for code in codes])
    for codes in [("DZ0101",), ("DZ0103", "dz0103")]:
        with pytest.raises(AppError, match="已存在或重复"):
            await pc.code_suggestion.check_suggestions(session, form(*codes))
    with pytest.raises(ValueError):
        form("A\nB")
    assert not calls


@pytest.mark.anyio
async def test_archived_order_codes_and_gaps_are_not_recommended(local):
    from datetime import datetime, UTC
    from app.modules.order.jst_order_store import JstOrder
    from app.modules.product.model import SkuIdentitySource
    db, session, _ = local
    now = datetime.now(UTC)
    db.add(JstOrder(order_id=8888, ordered_at=now, synced_at=now,
                    payload={"items": [{"sku":"dz0120-B", "bundle":"DZ0150-B"}]}))
    db.add(SkuIdentitySource(external_code="DZ0090-B", system_type="JST", superseded_by_code="DZ0100-B",
                             first_seen_at=now, last_seen_at=now))
    db.commit()
    codes = await pc.code_suggestion.taken_codes(session)
    assert {"DZ0120-B", "DZ0150-B", "DZ0090-B", "DZ0100-B"} <= codes
    assert pc.code_suggestion.series_hint("DZ0100-B", False, [], {}, codes, [])["code"] is None
    with pytest.raises(AppError, match="编码已被使用"):
        await pc.download_template("basic", ACTOR, "dz0150-b", session)


@pytest.mark.parametrize("kind", ["basic", "combo"])
def test_excel_hint_roundtrip(kind):
    from openpyxl import load_workbook
    from app.modules.oa.product_code_sheet import TEMPLATES, suggested_copy, verify_sheet_hint
    original = (TEMPLATES / (kind + ".xlsx")).read_bytes()
    verify_sheet_hint(original, None)
    copy = suggested_copy(original, "000123")
    verify_sheet_hint(copy, "000123")
    workbook = load_workbook(BytesIO(copy))
    sheet = workbook.active
    assert sheet["C8"].value == "000123" and sheet["C8"].number_format == "@"
    assert sheet["C3"].value == ("商品名称" if kind == "basic" else "主商品编码")
    for content, expected in [(original, "000123"), (copy, None), (copy, "000124")]:
        with pytest.raises(AppError):
            verify_sheet_hint(content, expected)
    for code in ("DZ0200", "=1+1"):
        sheet["C8"] = code
        edited = BytesIO()
        workbook.save(edited)
        with pytest.raises(AppError):
            verify_sheet_hint(edited.getvalue(), "000123")
        if code == "DZ0200":
            verify_sheet_hint(edited.getvalue(), code)


@pytest.mark.anyio
async def test_auto_reference_by_name_size_and_availability(local):
    db, session, calls = local
    db.add(CustomInquiry(id=333, title="儿童泳池", customer_id=1, created_by=1))
    for key, code, title, spec, enabled in [
        (2, "DZ0030-B", "儿童泳池", "150×90×50", 1),
        (3, "DZ0020-R", "儿童泳池", "180*90*50", 1),
        (4, "DZ0040-B", "儿童泳池", "150×90×50", 0),
        (5, "DZ0090-G", "儿童泳池", "150×90×50", 1),
        (6, "DZ0820", "折叠椅", "150×90×50", 1),
    ]:
        db.add(Sku(id=key, product_id=1, name=title, specification=spec, sku_code=code,
                   jst_enabled=enabled, jst_id=code if key != 5 else None,
                   jst_bundle_code=code if key == 5 else None))
    from app.modules.product.model import Product
    product = db.get(Product, 1)
    product.source_image_url = "https://example.com/product.jpg"
    product.jst_style_image_url = "https://example.com/style.jpg"
    db.get(Sku, 2).source_image_url = "https://example.com/sku.jpg"
    db.commit()

    async def match(name, size, **kw):
        form = pc.AutoReference(name=name, size=size, customized=True, **kw)
        return (await pc.auto_recommend(333, form, ACTOR, session))["data"]

    result = await match("儿童泳池", "１５０ x ９０ x ５０", exclude=["DZ0041-B"])
    assert result["id"] == 2 and result["suggested"] is None and result["reason"]
    assert result["source_image_url"] == "https://example.com/sku.jpg"
    assert result["reference_images"] == ["https://example.com/style.jpg", "https://example.com/product.jpg"]
    combo = (await router.fulfillment_skus("DZ0090", ACTOR, session, "combo"))["data"][0]
    assert not combo["source_image_url"] and combo["reference_images"] == result["reference_images"]
    assert (await match("加厚儿童泳池", "180 × 90 × 50"))["id"] == 3
    assert await match("浴室拖鞋", "150×90×50") is None
    assert await match("儿童泳池", " ") is None
    with pytest.raises(AppError):
        await pc.auto_recommend(999, pc.AutoReference(name="泳池", size="150", customized=True), ACTOR, session)
    assert not calls


def test_code_progress_only_reports_summary():
    from types import SimpleNamespace
    info = dict(owner_name="小李", submitted_at="2026-12-19T09:00:00+08:00",
                pending_assignees=[{"id": 5, "name": "小周"}, {"id": 7, "name": "小王"}, {"id": 5, "name": "小周"}],
                updated_at="2026-12-19T10:30:00+08:00", assignee_name="小周")
    row = SimpleNamespace(status="pending", synced_at=None, result=info)
    view = pc.approval_progress(row)
    assert view["owner"] == "小李" and view["submitted_at"].hour == 1
    assert view["pending"] == ["小周", "小王"]
    info.update(pending_assignees=None, events=[dict(kind="approve", note="内部信息")])
    view = pc.approval_progress(row)
    assert view["pending"] == ["小周"] and "events" not in view and "内部信息" not in str(view)
    row.status = "approved"
    assert pc.approval_progress(row)["pending"] == []


@pytest.mark.anyio
async def test_combo_series_requires_consistent_bundle_evidence(local):
    db, session, _ = local
    db.add(CustomInquiry(id=333, title="浴桶", customer_id=1, created_by=1))
    from app.modules.product.model import Product, SkuBundleComponent
    product = db.get(Product, 1)
    product.jst_style_code = "308"
    product.product_category_code = "folding_bath"
    db.add(Sku(id=19, product_id=1, sku_code="3083WS", jst_id="3083WS", jst_enabled=1))
    for i in range(1, 9):
        db.add_all([SkuBundleComponent(bundle_sku_id=20+i, component_code=c, quantity=1)
                    for c in ("3083WS", f"PART-{i}")])
        code = f"993083WS{i:02d}"
        db.add(Sku(id=20+i, product_id=1, sku_code=code, jst_bundle_code=code,
                   name=f"折叠浴桶70#白色+配件{chr(64+i)}", jst_enabled=1))
    db.commit()

    async def suggest(exclude=""):
        return (await pc.recommend(333, 21, "combo", ACTOR, session, exclude))["data"]["code"]

    assert await suggest() == "993083WS09"
    auto = await pc.auto_combo(333, pc.ComboReference(main_code="3083ws"), ACTOR, session)
    assert auto["data"] == dict(id=21, code="993083WS01", suggested="993083WS09")
    assert await pc.code_suggestion.automatic_combo(session, "3083WS", ["993083WS09"]) == dict(
        id=21, code="993083WS01", suggested="993083WS10")
    assert await pc.code_suggestion.automatic_combo(session, "0030201", []) is None
    assert (await pc.code_available(333, "993083ws01", ACTOR, session))["data"]["available"] is False
    assert (await pc.code_available(333, "993083ws09", ACTOR, session))["data"]["available"] is True
    assert await suggest("993083ws09,993083MX15") == "993083WS10"
    assert await suggest("993083WS99") is None
    assert await suggest("993083WS11") is None
    for i in range(1, 9):
        db.get(Sku, 20+i).name = f"折叠浴桶70#白色+浴袋*{i}"
    db.commit()
    assert await suggest() is None
    db.get(Sku, 24).name = "另一款+配件"
    db.commit()
    assert await suggest() is None
    db.get(Sku, 24).jst_bundle_code = None
    db.commit()
    assert await suggest() is None
    for code in ("993083WS-12", "993083PCS02", "993083X03", "993083WS1", "993083WS02A"):
        assert (await pc.code_suggestion.recommend_series(session, code, True, []))["code"] is None


@pytest.mark.anyio
async def test_bath_bag_cannot_increment_unrelated_pool_and_cleared_ref_is_blocked(local):
    from app.modules.product.model import Product
    db, session, _ = local
    db.add(CustomInquiry(id=333, title="浴袋", customer_id=1, created_by=1))
    p = db.get(Product, 1)
    p.product_category_code, p.jst_style_code = 'daily_goods', '00302'
    for key, code in enumerate(('99003020108', '99003020111', '99610840901'), 10):
        db.add(Sku(id=key, name='浴袋' if key < 12 else '泳池', product_id=1,
                   sku_code=code, jst_bundle_code=code, jst_enabled=1))
    db.commit()
    result = (await pc.recommend(333, 10, 'combo', ACTOR, session))['data']
    assert result['code'] is None and '连续' in result['reason']
    db.get(Sku, 10).manual_fields = {'crm_code': None}
    db.commit()
    with pytest.raises(AppError):
        await pc.recommend(333, 10, 'combo', ACTOR, session)
    assert '99003020108' in await pc.code_suggestion.taken_codes(session)


@pytest.mark.anyio
async def test_basic_series_auto_and_manual_require_matching_evidence(local):
    from app.modules.product.model import Product
    db, session, _ = local
    db.add(CustomInquiry(id=333, title="泳池", customer_id=1, created_by=1))
    p = db.get(Product, 1)
    p.product_category_code, p.jst_style_code = 'outdoor_pool', 'DZ123'
    for n, color in enumerate(('蓝','红','绿','紫'), 1):
        db.add(Sku(id=20+n, product_id=1, name=f'儿童充气泳池【{color}色】',
                   sku_code=f'DZ1230{n}', specification='150*90', jst_id=str(n), jst_enabled=1))
    db.commit()
    async def suggest():
        return (await pc.recommend(333, 21, 'basic', ACTOR, session))['data']
    result = await suggest()
    assert result['code'] == 'DZ12305' and 'DZ12304' in result['reason']
    auto = pc.code_suggestion.automatic_reference
    assert (await auto(session, '儿童充气泳池', '150*90', True, []))['suggested'] == 'DZ12305'
    assert await auto(session, '儿童充气泳池', '150*90', False, []) is None
    assert await auto(session, '儿童充气泳池', '150*80', True, []) is None
    db.get(Sku, 22).manual_fields = {'crm_code': None}
    db.commit()
    assert (await suggest())['code'] is None
    db.get(Sku, 22).manual_fields = {}
    for i in range(1, 5):
        db.get(Sku, 20+i).name = '分体式充气沙发【' + ('黑' if i < 3 else '棕') + '】' + ('脚蹬' if i%2 else '主体')
    db.commit()
    assert (await suggest())['code'] is None
