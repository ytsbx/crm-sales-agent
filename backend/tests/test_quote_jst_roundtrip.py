"""Drive the real quote submission and JST response parser without network I/O."""
import sys
from decimal import Decimal

import pytest

from app.core.errors import AppError
from app.core.jsonio import exact_json_dumps
from app.modules.order.jst_order_read import parse_page
from app.modules.quote import jst_order_submit as formal
from app.modules.quote.jst_quote_upload import validate
from app.modules.quote.model import QuoteVersion, QuoteItem, QuoteCharge
from tests.test_quote_sandbox_order import local, source_case, accounts, ACTOR  # noqa: F401


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["offline_bulk", "custom"])
@pytest.mark.parametrize("scenario", [
    "ordinary", "warehouse_match", "warehouse_mismatch", "warehouse_missing", "decimal", "discount", "company_freight", "monthly", "multi", "duplicate",
    "wrong_buyer", "wrong_shop", "wrong_reference", "changed_quantity", "changed_sku",
    "changed_price", "changed_amount", "changed_freight", "foreign", "missing_freight",
    "later_split", "later_merge", "later_cancel", "Question", "Archive", "unknown", "Cancelled", "Delete", "SentCancelled", "Split", "Merged", "split_ok", "merge_ok",
    "split_wrong_qty", "merge_other", "kit_ok", "kit_bad_price", "kit_bad_qty", "recover_split",
    "expanded_kit", "split", "timeout", "stale", "fractional", "not_approved", "invalid_currency",
    "delayed", "empty", "unpaged", "missing_line", "unapproved_shop", "changed_monthly",
    "missing_amount", "incomplete_address", "discount_lost", "offline_rejected",
])
async def test_real_parser_roundtrip(local, monkeypatch, kind, scenario):
    db, session, _ = local
    monkeypatch.setattr(formal.settings, "jst_quote_writer_python", sys.executable)
    monkeypatch.setattr(formal.settings, "jst_quote_write_shop_ids", "123")
    sent = []

    async def upload(action, orders):
        assert action == formal.UPLOAD
        validate(exact_json_dumps(orders), {"123"})
        sent.extend(orders)
        if scenario == "timeout":
            raise TimeoutError()

    reads = []

    async def read(params):
        reads.append(params)
        order, = sent
        assert params["so_ids"] == [order["so_id"]]
        lines = [dict(i) for i in reversed(order["items"])]
        row = dict(order, o_id=12345, status="WaitConfirm", currency="CNY", items=lines)
        if scenario.startswith("warehouse_"):
            assert order["wms_co_id"] == 13708115 and order["lc_id"] == "ZTO"
            row["wms_co_id"] = {"warehouse_match": "13708115", "warehouse_mismatch": 13673110, "warehouse_missing": 0}[scenario]
        if scenario == "wrong_buyer":
            row["shop_buyer_id"] = "CRM000002"
        if scenario == "wrong_shop":
            row["shop_id"] = 124
        if scenario == "wrong_reference":
            row["so_id"] += "-R1"
        if scenario == "changed_quantity":
            lines[0]["qty"] += 1
        if scenario == "changed_price":
            lines[0]["price"] += Decimal("0.0001")
        if scenario == "changed_sku":
            lines[0]["sku_id"] = "OTHER"
        if scenario == "changed_amount":
            row["pay_amount"] += Decimal("0.01")
        if scenario == "changed_freight":
            row["freight"] += Decimal("0.01")
        if scenario == "missing_freight":
            del row["freight"]
        if scenario == "missing_amount":
            del row["pay_amount"]
        if scenario == "changed_monthly":
            row["labels"] = "月结（业务用）"
        if scenario == "discount_lost":
            row["pay_amount"] = 32
        if scenario == "missing_line":
            lines.clear()
        if scenario == "offline_rejected":
            raise OSError("connection unavailable")
        if scenario == "foreign":
            row["currency"] = "USD"
        if scenario == "expanded_kit":
            lines[0].update(src_combine_sku_id=lines[0]["sku_id"], sku_id="PART")
        rows = [row]
        if scenario in formal.STATUS_LABELS or scenario == "unknown":
            row["status"] = scenario
        if scenario.startswith("kit_"):
            lines[0].update(src_combine_sku_id=lines[0]["sku_id"], sku_id="PART",
                            qty=5 if scenario == "kit_bad_qty" else 6,
                            price=4 if scenario == "kit_bad_price" else 5)
        if scenario == "later_cancel" and len(reads) > 1:
            row["status"] = "Cancelled"
        if scenario in ("split_ok", "split_wrong_qty", "recover_split", "merge_ok", "merge_other") or (
                scenario in ("later_split", "later_merge") and len(reads) > 1):
            split = "merge" not in scenario
            row["status"] = "Split" if split else "Merged"
            if scenario != "recover_split" or len(reads) > 1:
                for index, qty in enumerate([1, 2] if split else [3]):
                    child = dict(lines[0], qty=qty, amount=qty * lines[0]["price"], raw_so_id="OTHER" if scenario == "merge_other" else row["so_id"])
                    if scenario == "split_wrong_qty":
                        child["qty"] += 1
                    rows.append(dict(row, o_id=12346+index, status="WaitConfirm", is_split=split,
                                     is_merge=not split, items=[child], freight=0 if index else 2,
                                     pay_amount=qty*10 + (0 if index else 2)))
        if scenario == "empty" or (scenario == "delayed" and len(reads) == 1):
            rows.clear()
        if scenario == "duplicate":
            rows.append(dict(row, o_id=12346))
        if scenario == "split":
            row["status"] = "Split"
            rows.append(dict(row, o_id=12346, status="WaitConfirm", is_split=True))
        return parse_page(dict(code=0, page_index=1, has_next=scenario == "unpaged", orders=rows), 1)

    monkeypatch.setattr(formal, "gateway", upload)
    monkeypatch.setattr(formal, "read_page", read)
    v = db.get(QuoteVersion, 20)
    line = db.get(QuoteItem, 20)
    if scenario.startswith("kit_"):
        from app.modules.product.model import Sku, SkuBundleComponent
        sku = db.get(Sku, line.sku_id)
        sku.sku_code = sku.jst_bundle_code = line.sku_code_snapshot
        db.add(SkuBundleComponent(bundle_sku_id=sku.id, component_code="PART", quantity=2))
    if scenario == "decimal":
        line.quoted_price = Decimal("1.2345")
        v.subtotal_amount, v.total_amount = Decimal("3.70"), Decimal("5.70")
    if scenario in {"discount", "discount_lost"}:
        v.discount_amount, v.total_amount = Decimal("-1.25"), Decimal("30.75")
    if scenario == "company_freight":
        charge = db.query(QuoteCharge).filter_by(quote_version_id=20).one()
        charge.freight_payer, charge.company_freight, charge.amount = "company", Decimal("2"), Decimal("0")
        v.charge_amount = v.logistics_amount = Decimal("0")
        v.total_amount = Decimal("30")
    if scenario == "multi":
        db.add(QuoteItem(quote_version_id=20, sku_code_snapshot="SECOND", sku_id=line.sku_id,
                         quantity=2, quoted_price=Decimal("5")))
        v.subtotal_amount, v.total_amount = Decimal("40"), Decimal("42")
    if scenario == "fractional":
        line.quantity = Decimal("1.5")
    if scenario == "not_approved":
        v.approval_status = "pending"
    if scenario == "invalid_currency":
        v.currency = "USD"
    db.commit()
    if scenario in {"fractional", "not_approved", "invalid_currency"}:
        with pytest.raises(AppError):
            await formal.preview(session, ACTOR, 20, 20)
        assert not sent
        return
    draft = await formal.preview(session, ACTOR, 20, 20)
    form = formal.ConfirmOrder(kind=kind, shop_id="123", receiver_name="模拟", receiver_phone="13800000000",
        province="浙江省", city="金华市", district="义乌市", address="隔离测试",
        fingerprint="0"*64 if scenario == "stale" else draft["fingerprint"],
        delivery_method="现付+送货上门", confirm_unpaid=True, monthly=scenario == "monthly")
    if scenario.startswith("warehouse_"):
        assert draft["warehouses"]["13708115"] == "金华天初仓库"
        with pytest.raises(AppError, match="发货仓库"):
            await formal.submit(session, ACTOR, 20, 20, form.model_copy(update={"wms_co_id":"999"}))
        assert not sent
        form.wms_co_id = "13708115"
        form.lc_id = "ZTO"
    if scenario == "incomplete_address":
        with pytest.raises(ValueError):
            formal.ConfirmOrder(**{**form.model_dump(), "address": " "})
        assert not sent
        return
    if scenario == "unapproved_shop":
        form.shop_id = "124"
    if scenario.startswith("later_"):
        from datetime import UTC, datetime
        from tests.test_quote_sandbox_order import client
        receipt = await formal.submit(session, ACTOR, 20, 20, form)
        assert receipt["order_id"] == "12345"
        now = datetime.now(UTC)
        status = {"later_cancel": "Cancelled", "later_split": "Split", "later_merge": "Merged"}[scenario]
        snapshot = db.get(formal.JstOrder, 12345)
        assert snapshot is not None  # 下单核实成功后已经立即保留订单快照
        snapshot.synced_at = now
        snapshot.payload = {"status": status}
        db.commit()
        assert (await formal.order_progress(session, {20: 20}))[20] == (
            None, formal.STATUS_LABELS[status] + " · 12345")
        path = "/quotes/20/versions/20/jst-order-submission"
        async with client(session) as http:
            pending = (await http.get(path)).json()["data"]["record"]
            assert pending["observed_order_id"] == "12345" and not pending.get("order_id")
            assert len(reads) == 1
            checked = (await http.post(path + "/recheck", json={})).json()["data"]
        assert len(reads) == 2 and len(sent) == 1
        if status == "Cancelled":
            assert checked["review_status"] == "订单已取消" and not checked.get("order_id")
            assert await formal.verified_link(session, "CRM-72836195", "123", 12345) is None
        else:
            assert checked["relation"] == status and checked["related_ids"]
            assert (await formal.order_progress(session, {20: 20}))[20][0] == "12345"
        return
    for attempt in range(2):
        if (scenario in formal.STATUS_LABELS or scenario in {"unknown", "split", "split_wrong_qty", "merge_other"}
                or (scenario == "recover_split" and attempt == 0)):
            receipt = await formal.submit(session, ACTOR, 20, 20, form)
            assert receipt["observed_order_id"] == "12345" and not receipt.get("order_id")
            assert not await formal.confirmed_order_ids(session, {20: 20})
            assert await formal.verified_link(session, "CRM-72836195", "123", 12345) is None
            state = (await formal.order_progress(session, {20: 20}))[20]
            assert state == (None, receipt["review_status"] + " · 12345")
            assert "待出库" not in state[1]
        elif scenario in {"split_ok", "merge_ok", "kit_ok", "recover_split", "ordinary", "warehouse_match", "warehouse_mismatch", "warehouse_missing", "decimal", "discount", "company_freight", "multi", "monthly", "timeout"} or (
                scenario == "delayed" and attempt == 1):
            receipt = await formal.submit(session, ACTOR, 20, 20, form)
            assert receipt["order_id"] == "12345"
            assert Decimal(receipt["pay_amount"]) == v.total_amount
            if scenario.startswith("warehouse_"):
                assert receipt["warehouse_status"] == {"warehouse_match":"matched", "warehouse_mismatch":"mismatch", "warehouse_missing":"pending"}[scenario]
                assert (await formal.recheck_warehouse(receipt))["warehouse_status"] == receipt["warehouse_status"]
                assert len(sent) == 1
                with pytest.raises(ValueError, match="Invalid warehouse"):
                    validate(exact_json_dumps([{**sent[0],"wms_co_id":999}]), {"123"})
            assert "review_status" not in receipt
            if scenario == "kit_ok":
                assert receipt["fulfillment_items"] == [{"sku_id": "PART", "qty": 6}]
            if scenario in ("split_ok", "recover_split", "merge_ok"):
                assert receipt["related_ids"] == (["12346"] if scenario == "merge_ok" else ["12346", "12347"])
        else:
            with pytest.raises(AppError):
                await formal.submit(session, ACTOR, 20, 20, form)
            assert await formal.verified_link(session, "CRM-72836195", "123", 12345) is None
    if scenario in ("split_ok", "merge_ok", "kit_ok"):
        from datetime import UTC, datetime
        from app.modules.shipment.model import JstShipment, JstShipmentItem
        now = datetime.now(UTC)
        for n, oid in enumerate(receipt.get("related_ids", ["12345"]), 1):
            batch = JstShipment(io_id=n, o_id=int(oid), shop_id="123", io_date=now, status="Confirmed")
            db.add(batch)
            db.flush()
            db.add(JstShipmentItem(shipment_id=batch.id, ioi_id=n,
                                   sku_id="PART" if scenario == "kit_ok" else line.sku_code_snapshot,
                                   qty=n if scenario == "split_ok" else (6 if scenario == "kit_ok" else 3)))
            db.flush()
            expected = "部分出库" if scenario == "split_ok" and n == 1 else "已出库"
            assert (await formal.order_progress(session, {20: 20}))[20] == ("12345", expected)
        if scenario != "kit_ok":
            db.add(formal.JstOrder(order_id=12346, ordered_at=now, synced_at=now, payload={"status": "Cancelled"}))
            db.flush()
            assert "待核对" in (await formal.order_progress(session, {20: 20}))[20][1]
    assert len(sent) == (0 if scenario in {"stale", "unapproved_shop"} else 1)

def test_split_warehouse_requires_every_child():
    check = formal.warehouse_check
    row = {"wms_co_id": "13673110"}
    assert check("13673110", [row, row])["warehouse_status"] == "matched"
    assert check("13673110", [row, {}])["warehouse_status"] == "pending"
    assert check("13673110", [row, {"wms_co_id": "13708115"}])["warehouse_status"] == "mismatch"
