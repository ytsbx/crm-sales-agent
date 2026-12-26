"""Submit a confirmed offline quote to JST without creating a second sales ledger."""

import asyncio
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
import json
import os
import re
import secrets
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import String, select, text
from app.modules.order.jst_order_read import payment_digest

from app.core.data_scope import scoped_owner_ids
from app.modules.shipment.model import JstBuyerLink, JstShipment, JstSalesLink
from app.core.audit import AuditLog, write_audit
from app.core.config import settings
from app.core.errors import AppError, ErrorCode
from app.core.jsonio import exact_json_dumps
from app.core.money import jst_line_matches, line_amount
from app.core.timebase import BUSINESS_TZ
from app.modules.order.jst_order_store import JstOrder, read_page
from app.modules.customer.model import Customer
from app.modules.user.model import User
from .tax import goods_tax, inclusive_price
from app.modules.product.stocks import WAREHOUSES
from .jst_quote_upload import WAREHOUSE_IDS, CARRIERS, QUICK_ACCOUNT, MANUAL_METHODS, ORDER_REFERENCE, validate_manual
from . import service
from .model import QuoteVersion

RESERVED = "jst_order_submission_reserved"
REVIEW = "jst_order_submission_review"
VERIFIED = "jst_order_submission_verified"
ACTIVE_STATUSES = ("WaitPay", "WaitConfirm", "WaitFConfirm", "Confirmed", "WaitSend",
                   "WaitOuterSent", "Delivering", "Sent", "OuterSent", "Finished")
STATUS_LABELS = {
    "Question": "聚水潭订单异常", "Archive": "订单已归档",
    "Cancelled": "订单已取消", "SentCancelled": "订单已取消", "Delete": "订单已删除",
    "Split": "已拆单 · 关联待核对", "Merged": "已合单 · 关联待核对",
}
CANCELLED = "jst_order_submission_cancelled"
CANCEL = "/open/jushuitan/orders/cancel"
CANCEL_STATUSES = {"Cancelled", "Delete"}
UPLOAD = "/open/jushuitan/orders/upload"


def _staff_label(name, display):
    # Older clients prepend the CRM label when it differs from the JST account.
    if display and re.split(r"[（(]", name, maxsplit=1)[0].strip() == display.strip():
        return name
    return display


class OrderInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    lc_id: str | None = Field(default=None, max_length=32)
    buyer_account: str | None = Field(default=None, min_length=1, max_length=50)
    buyer_message: str = Field(default="", max_length=150)
    seller_note: str = Field(default="", max_length=150)
    landline: str = Field(default="", pattern=r"^$|^[0-9() +-]{7,24}$")
    receiver_zip: str = Field(default="", pattern=r"^$|^[0-9]{6}$")
    offline_note: str = Field(default="", max_length=150)
    kind: str | None = Field(default=None, pattern=r"^(offline_bulk|custom)$")
    shop_id: str = Field(pattern=r"^[1-9][0-9]{0,17}$")
    receiver_name: str = Field(min_length=1, max_length=50)
    receiver_phone: str = Field(pattern=r"^[0-9+() -]{7,24}$")
    province: str = Field(min_length=1, max_length=50)
    city: str = Field(min_length=1, max_length=50)
    district: str = Field(min_length=1, max_length=50)
    address: str = Field(min_length=1, max_length=200)


class ManualPayment(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    payment: str
    outer_pay_id: str = Field(min_length=1, max_length=50)
    buyer_account: str = Field(min_length=1, max_length=200)
    seller_account: str = Field(min_length=1, max_length=50)
    pay_date: str = Field(min_length=19, max_length=19)
    amount: Decimal = Field(gt=0, max_digits=16, decimal_places=2, allow_inf_nan=False)


class ConfirmOrder(OrderInput):
    delivery_method: Literal["现付+送货上门", "现付自提", "到付送货上门", "到付自提"]
    wms_co_id: str | None = Field(default=None, pattern=r"^[1-9][0-9]{0,17}$")
    manual_payment: ManualPayment | None = None
    confirm_manual: bool = False
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    confirm_unpaid: bool
    confirm_quick: bool = False
    monthly: bool = False
    staff_name: str | None = Field(default=None, min_length=1, max_length=128)


def require(ok, message):
    if not ok:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, message, 422)


def configured_shops():
    return {key.strip() for key in settings.jst_quote_write_shop_ids.split(",") if key.strip()}


async def gateway(path, payload):
    process = await asyncio.create_subprocess_exec(
        settings.jst_quote_writer_python, str(Path(__file__).with_name("jst_quote_upload.py")),
        settings.jst_product_bridge_root, path,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        env={k: v for k, v in os.environ.items() if k in ("PATH", "LANG", "LC_ALL", "TZ")},
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(exact_json_dumps(payload).encode()), timeout=25)
        if process.returncode or len(output) > 2_000_000:
            raise ValueError
        result = json.loads(output)
        if not isinstance(result, dict) or str(result.get("code")) != "0":
            raise ValueError
    except (TimeoutError, ValueError):
        raise AppError(ErrorCode.EXTERNAL_ERROR, "聚水潭未返回可确认的结果", 502) from None
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    return result


async def history(session, quote_id, action):
    return await session.scalar(select(AuditLog.after_data).where(
        AuditLog.business_type == "quote", AuditLog.business_id == quote_id, AuditLog.action == action,
    ).order_by(AuditLog.id.desc()).limit(1))


async def cancelled_orders(session, quote_id, version_id):
    rows = await session.execute(select(AuditLog.action, AuditLog.created_at, AuditLog.after_data).where(
        AuditLog.business_type == "quote", AuditLog.business_id == quote_id,
        AuditLog.action.in_((RESERVED, CANCELLED)),
    ).order_by(AuditLog.id.desc()))
    history = {}
    submissions = {}
    for action, timestamp, record in rows:
        if not record or record.get("version_id") != version_id:
            continue
        ref = record.get("so_id")
        if action == RESERVED and ref:
            submissions.setdefault(ref, timestamp)
        elif action == CANCELLED and record.get("order_id"):
            history.setdefault(str(record["order_id"]), (ref, timestamp))
    return [{"order_id": oid, "submitted_at": submissions.get(ref), "cancelled_at": timestamp}
            for oid, (ref, timestamp) in history.items()]


async def submission_records(session, quote_versions):
    if not quote_versions:
        return {}
    rows = await session.execute(select(AuditLog.business_id, AuditLog.action, AuditLog.after_data).where(
        AuditLog.business_type == "quote", AuditLog.business_id.in_(quote_versions),
        AuditLog.action.in_((RESERVED, REVIEW, VERIFIED, CANCELLED)),
    ).order_by(AuditLog.id.desc()))
    records = {}
    for qid, action, record in rows:
        if record and record.get("version_id") == quote_versions[qid] and (action in (RESERVED, REVIEW) or record.get("order_id")):
            records.setdefault(qid, (action, record))
    return records


async def confirmed_order_ids(session, quote_versions):
    records = await submission_records(session, quote_versions)
    return {qid: str(r["order_id"]) for qid, (action, r) in records.items() if action == VERIFIED}


async def _snapshot_reviews(session, receipts):
    """Check already verified receipts against later JST changes without contacting JST."""
    ids = set(receipts)
    ids.update(int(child) for r in receipts.values() for child in r.get("related_ids", []))
    states = dict((await session.execute(select(JstOrder.order_id, JstOrder.q_status).where(
        JstOrder.order_id.in_(ids), JstOrder.q_status.in_(tuple(STATUS_LABELS))
    ))).all())
    reviews = {}
    for oid, receipt in receipts.items():
        status = states.get(oid)
        if status and receipt.get("relation") != status:
            reviews[oid] = STATUS_LABELS[status]
        elif any(int(child) in states for child in receipt.get("related_ids", [])):
            reviews[oid] = "关联订单状态已变 · 待核对"
    return reviews


async def order_progress(session, quote_versions):
    """Batch read local receipts and confirmed shipments. Never submit or reconcile on a page read."""
    from collections import defaultdict
    from app.modules.order.jst_order_store import shipment_order_key, confirmed_outbound_filters
    from app.modules.shipment.model import JstShipmentItem as Line

    records = await submission_records(session, quote_versions)
    result = {}
    active = {}
    for qid, (action, record) in records.items():
        if action == RESERVED:
            result[qid] = (None, "下单结果待确认")
        elif action == REVIEW:
            result[qid] = (None, f'{record["review_status"]} · {record["observed_order_id"]}')
        elif action == CANCELLED:
            result[qid] = (None, "订单已取消")
        else:
            oid = str(record["order_id"])
            state = {"Sent": "已发货 · 待同步出库", "OuterSent": "外仓已发货 · 待同步出库",
                     "Finished": "订单已完成"}.get(record.get("jst_status"), "已下单 · 待出库")
            result[qid] = (oid, state)
            if oid.isdecimal():
                active[int(oid)] = qid
    remaining = {vid: qid for qid, vid in quote_versions.items() if qid not in records}
    if remaining:
        for vid in await session.scalars(select(JstOrder.quote_version_id).where(
                JstOrder.quote_version_id.in_(remaining)).distinct()):
            result[remaining[vid]] = (None, "已关联订单")
    if not active:
        return result
    reviews = await _snapshot_reviews(session, {oid: records[qid][1] for oid, qid in active.items()})
    for oid, label in reviews.items():
        result[active.pop(oid)] = (None, f"{label} · {oid}")
    children = {int(child): oid for oid, qid in active.items()
                for child in records[qid][1].get("related_ids", [])}
    root = shipment_order_key()
    lines = (select(root, JstShipment.o_id, Line.sku_id, Line.qty)
             .select_from(JstShipment).outerjoin(JstOrder, JstOrder.order_id == JstShipment.o_id)
             .outerjoin(Line, Line.shipment_id == JstShipment.id)
             .where(root.in_(active.keys() | children.keys()), *confirmed_outbound_filters()))
    shipped = defaultdict(Counter)
    incomplete = set()
    for root_id, source_id, sku, qty in await session.execute(lines):
        oid = children.get(source_id, root_id)
        if oid not in active:
            continue
        if root_id not in (source_id, oid) or (records[active[oid]][1].get("related_ids")
                                              and children.get(source_id) != oid):
            incomplete.add(oid)
        actual = shipped[oid]
        if not sku or not qty or qty < 0:
            incomplete.add(oid)
        else:
            actual[sku] += qty
    for oid, actual in shipped.items():
        qid = active[oid]
        expected = Counter()
        receipt = records[qid][1]
        for item in receipt.get("fulfillment_items") or receipt.get("items") or []:
            if not item.get("sku_id") or not str(item.get("qty")).isdecimal() or int(item["qty"]) <= 0:
                incomplete.add(oid)
                break
            expected[item["sku_id"]] += int(item["qty"])
        state = "出库数量待核对"
        if expected and oid not in incomplete and actual <= expected:
            state = "已出库" if actual == expected else "部分出库"
        result[qid] = (str(oid), state)
    return result


async def receipt_for_order(session, user, order_id):
    if not user.has("quote:view"):
        return None
    match = (await session.execute(select(AuditLog.business_id, AuditLog.after_data).where(
        AuditLog.business_type == "quote",
        AuditLog.action == VERIFIED,
        AuditLog.after_data["order_id"].as_string() == str(order_id),
    ).order_by(AuditLog.id.desc()).limit(1))).one_or_none()
    if match is None:
        return None
    quote_id, record = match
    version = await service.get_visible_version(session, user, record["version_id"])
    if version.quote_id != quote_id:
        return None
    cancelled = await cancelled_receipt(session, quote_id, order_id)
    can_cancel = (not cancelled and settings.jst_quote_cancel_enabled
                  and await permitted_to_cancel(session, user, quote_id, record))
    return {**record, "quote_id": quote_id, "cancelled": bool(cancelled), "can_cancel": bool(can_cancel)}


async def cancelled_receipt(session, quote_id, order_id):
    return await session.scalar(select(AuditLog.id).where(
        AuditLog.business_type == "quote", AuditLog.business_id == quote_id,
        AuditLog.action == CANCELLED, AuditLog.after_data["order_id"].as_string() == str(order_id),
    ).limit(1))


async def permitted_to_cancel(session, user, quote_id, receipt):
    # Quote visibility is checked before evaluating this permission.
    if set(user.roles).intersection({"sales_manager", "admin"}):
        return True
    if receipt.get("staff_name"):
        owner_id = await session.scalar(select(JstSalesLink.user_id).where(
            JstSalesLink.jst_name == receipt["staff_name"],
        ))
    else:
        owner_id = await session.scalar(select(AuditLog.operator_id).where(
            AuditLog.business_type == "quote", AuditLog.business_id == quote_id, AuditLog.action == RESERVED,
            AuditLog.after_data["so_id"].as_string() == receipt["so_id"],
        ).order_by(AuditLog.id.desc()).limit(1))
    return owner_id == user.id


async def latest_submission(session, quote_id):
    event = (await session.execute(select(AuditLog.action, AuditLog.after_data).where(
        AuditLog.business_type == "quote", AuditLog.business_id == quote_id,
        AuditLog.action.in_((RESERVED, REVIEW, VERIFIED, CANCELLED)),
    ).order_by(AuditLog.id.desc()).limit(1))).one_or_none()
    return event if event is not None else (None, None)


async def cancellation_source(receipt):
    try:
        page = await read_page({"so_ids": [receipt["so_id"]], "page_index": 1, "page_size": 20})
    except (ValueError, OSError, TimeoutError):
        raise AppError(ErrorCode.EXTERNAL_ERROR, "聚水潭订单状态暂不可核对，请稍后再查", 502) from None
    rows = [row for row in page["items"] if str(row.get("shop_id")) == str(receipt["shop_id"])
            and row.get("online_order_no") == receipt["so_id"]]
    require(not page["has_next"] and len(rows) == 1
            and str(rows[0].get("order_id")) == str(receipt["order_id"]),
            "聚水潭原单关系尚未核实，请查看原单")
    return rows[0]


async def cancel_order(session, user, order_id):
    require(settings.jst_quote_cancel_enabled, "聚水潭订单取消尚未启用")
    receipt = await receipt_for_order(session, user, order_id)
    if not receipt:
        raise AppError(ErrorCode.NOT_FOUND, "未找到可见的 CRM 下单回执", 404)
    quote_id = receipt["quote_id"]
    await service.get_visible_quote(session, user, quote_id, for_update=True)
    if not await permitted_to_cancel(session, user, quote_id, receipt):
        raise AppError(ErrorCode.DATA_SCOPE_DENIED, "仅该单业务员或管理范围内的主管可取消", 403)
    if await cancelled_receipt(session, quote_id, order_id):
        return {"order_id": str(order_id), "status": "Cancelled"}
    action, active = await latest_submission(session, quote_id)
    require(action == VERIFIED and active and str(active["order_id"]) == str(order_id),
            "此订单已不是当前有效订单，请回查原单")
    require(str(receipt["shop_id"]) in configured_shops(), "此店铺未授权取消")
    require(not await session.scalar(select(JstShipment.id).where(
        (JstShipment.o_id == order_id) | (JstShipment.so_id == receipt["so_id"]),
        JstShipment.status == "Confirmed",
    ).limit(1)), "订单已有确认出库记录，请在聚水潭处理")
    row = await cancellation_source(receipt)
    require(not row.get("is_split") and not row.get("is_merge") and not row.get("original_order_id"),
            "拆合单请在聚水潭处理")
    if row.get("status") not in CANCEL_STATUSES:
        require(row.get("status") == "WaitPay" and row.get("paid_amount") is not None
                and Decimal(row["paid_amount"]) == 0 and not row.get("paid_at")
                and not row.get("invalid_payment_fields") and not row.get("unsupported_currency"),
                "仅可取消未收款、未出库的待付款订单")
        try:
            await gateway(CANCEL, [{"shop_id": int(receipt["shop_id"]), "so_id": receipt["so_id"]}])
        except (AppError, OSError):
            pass
        row = await cancellation_source(receipt)
    require(row.get("status") in CANCEL_STATUSES, "聚水潭尚未确认取消，请回查原单")
    await write_audit(session, operator_id=user.id, action=CANCELLED, business_type="quote",
                      business_id=quote_id, after={"order_id": str(order_id), "version_id": receipt["version_id"],
                                                  "so_id": receipt["so_id"], "status": row.get("status"),
                                                  "paid_amount": row.get("paid_amount"), "paid_at": row.get("paid_at"),
                                                  "source": "crm"})
    await session.commit()
    return {"order_id": str(order_id), "status": row["status"]}


async def _order_source(session, user, quote_id, version_id):
    """锁定当前版。登记发送、客户答复和下单是不同事实，不在这里代填。"""
    quote = await service.get_visible_quote(session, user, quote_id, for_update=True)
    require(quote.current_version_id == version_id and not quote.in_archive,
            "请在未归档报价的最新版本操作")
    version = await session.scalar(select(QuoteVersion).where(
        QuoteVersion.id == version_id, QuoteVersion.quote_id == quote_id,
    ).with_for_update().execution_options(populate_existing=True))
    require(version and version.currency == "CNY", "仅可使用当前报价的人民币版本")
    require(not version.distribution_pricing, "分销报价仅用于核价，不能从 CRM 下单")
    require(quote.status in ("approved", "sent", "accepted") and version.approval_status == "approved"
            and version.declined_at is None, "请先确认报价并完成所需审批")
    action, record = await latest_submission(session, quote_id)
    if quote.status == "accepted":
        require(version.sent_at and version.accepted_at, "客户接受记录不完整，请核对报价")
    else:
        require(not version.accepted_at, "报价状态已变化，请刷新页面")
        # 首次直下及取消后重新下单，保留原先在正式发送时执行的校验。
        # 同版已提交时只回查原单，防止报价到期后无法核对已提交的结果。
        if action == CANCELLED or not record or record.get("version_id") != version_id:
            require(not service.quote_is_expired(quote.valid_until), "报价已过有效期，请新建版本后下单")
            await service.ensure_items_cost_complete(session, version_id=version_id)
            await service.ensure_items_master_confirmed(session, version_id=version_id)
    return quote, version, action, record


async def prepare(session, user, quote_id, version_id):
    quote, version, _, _ = await _order_source(session, user, quote_id, version_id)
    return quote, await _order_data(session, version)


async def _order_data(session, version, *, existing_receipt=False):
    version_id = version.id
    tax = version.invoice_tax_amount or Decimal(0)
    rate = version.invoice_tax_rate or Decimal(0)
    extra_tax = Decimal(0) if version.price_includes_tax else tax
    require((version.other_charge_amount or 0) == extra_tax,
            "报价含税费以外的附加费用，请先核对费用明细")
    charges = await service.version_charges(session, version_id)
    # 历史回执只能回查原单，不因新规则要求补录；取消后重下仍是新单。
    if not existing_receipt:
        reason = service.order_freight_reason(charges)
        if reason:
            raise AppError(ErrorCode.STATUS_NOT_ALLOWED, reason, 422)
    freight = sum((charge.amount for charge in charges
                   if service.quote_charge_freight_payer(charge) == "customer"), Decimal(0))
    specs = []
    goods = []
    for line in await service.version_items(session, version_id):
        code = line.sku_code_snapshot if line.sku_id else line.fulfillment_sku_code
        require(code and (line.sku_id or (line.inquiry_id and line.fulfillment_sku_id)), "请先为报价商品关联聚水潭商品编码")
        require(line.quantity > 0 and line.quantity == int(line.quantity) and line.quoted_price > 0,
                "下单商品数量须为正整数，单价须大于零")
        specs.append(getattr(line, "spec_snapshot", None))
        goods.append({"sku_id": code, "qty": int(line.quantity), "price": line.quoted_price,
                      "amount": line_amount(line.quantity, line.quoted_price),
                      "name": line.sku_name_snapshot or code})
    subtotal = sum((item["amount"] for item in goods), Decimal(0))
    discount = version.discount_amount or Decimal(0)
    payable = subtotal + freight + discount
    require(goods and payable > 0 and payable + extra_tax == version.total_amount,
            "商品、运费、优惠和税费与报价总额不一致")
    require(rate >= 0 and tax == goods_tax(subtotal, rate, included=version.price_includes_tax),
            "税额与报价税率不一致，请核对开票设置")
    data = dict(specs=specs, items=goods, freight=freight, pay_amount=payable,
                freight_info=service.internal_freight_info(charges))
    if version.price_includes_tax:
        require(version.invoice_type in ("normal", "special"), "请核对开票类型")
        data["tax_in_price"] = True
    elif tax:
        require(version.invoice_type in ("normal", "special"), "请核对开票类型")
        # 聚水潭单价保留四位，行金额独立保留到分。先沿用能对平的旧报价。
        net = [item["amount"] for item in goods]
        for item in goods:
            item["price"] = inclusive_price(item["price"], rate)
            item["amount"] = line_amount(item["qty"], item["price"])
        if sum(item["amount"] for item in goods) != subtotal + tax:
            data["tax_allocated"] = True
            # 按整单税额分配，余数大的行优先补分，同余数按原行顺序。
            shares = [value * rate for value in net]  # 税额，单位分
            cents = [int(value) for value in shares]
            remaining = int(tax * 100) - sum(cents)
            require(0 <= remaining <= len(goods), "开票税额无法分配，请核对报价")
            for index in sorted(range(len(goods)), key=lambda i: shares[i] - cents[i], reverse=True)[:remaining]:
                cents[index] += 1
            for item, value, share in zip(goods, net, cents):
                item["amount"] = value + Decimal(share) / 100
            require(sum(item["amount"] for item in goods) == subtotal + tax, "含税商品金额与报价不一致")
        data.update(tax_in_price=True, pay_amount=version.total_amount)
    return data


def customer_account(customer_id: int) -> str:
    require(type(customer_id) is int and customer_id > 0, "报价客户编号无效")
    return f"CRM{customer_id:06d}"


async def buyer_accounts(session, user, customer_id, shops):
    if not shops or not user.has("order:view"):
        return {}
    stmt = (select(JstShipment.shop_id, JstShipment.shop_buyer_id)
            .join(JstBuyerLink, JstBuyerLink.buyer_id == JstShipment.buyer_id)
            .where(JstBuyerLink.customer_id == customer_id, JstBuyerLink.confirmed_by.is_not(None),
                   JstShipment.customer_id == customer_id, JstShipment.shop_id.in_(shops),
                   JstShipment.status == "Confirmed", JstShipment.shop_buyer_id.is_not(None)))
    owners = await scoped_owner_ids(session, user)
    if owners is not None:
        stmt = stmt.where(JstShipment.sales_owner_id.in_(owners))
    choices = {}
    for shop, account in (await session.execute(stmt.distinct().order_by(JstShipment.shop_buyer_id))).all():
        if (account.strip() == account and 0 < len(account) <= 50 and account.isprintable()
                and "*" not in account and not account.startswith("CRM-Q") and not re.fullmatch(ORDER_REFERENCE, account)):
            choices.setdefault(shop, []).append(account)
    return choices


async def check_order_codes(session, items):
    """Lock current SKU identities until reservation. Existing receipts remain queryable."""
    from app.modules.product.model import Sku
    ids = {line.sku_id or line.fulfillment_sku_id for line in items}
    rows = (await session.scalars(select(Sku).where(Sku.id.in_(ids))
            .order_by(Sku.id).with_for_update().execution_options(populate_existing=True))).all()
    for sku in rows:
        require(sku.crm_code, f"「{sku.name or sku.sku_code}」商品编码未维护，无法下单")


async def preview(session, user, quote_id, version_id):
    quote, version, action, record = await _order_source(session, user, quote_id, version_id)
    cancelled_order_id = record["order_id"] if action == CANCELLED else None
    data = await _order_data(session, version, existing_receipt=bool(record) and action != CANCELLED)
    if cancelled_order_id:
        record = None
    elif action == VERIFIED and record and str(record.get("order_id")).isdecimal():
        oid = int(record["order_id"])
        reviews = await _snapshot_reviews(session, {oid: record})
        if oid in reviews:
            # Reuse only the original upload evidence. Never replay a previous verification.
            original = await session.scalar(select(AuditLog.after_data).where(
                AuditLog.business_type == "quote", AuditLog.business_id == quote_id,
                AuditLog.action == RESERVED, AuditLog.after_data["so_id"].as_string() == record["so_id"],
            ).order_by(AuditLog.id.desc()).limit(1))
            require(original and original.get("version_id") == record["version_id"],
                    "未找到原始提交记录，请在聚水潭核对原单")
            record = {**original, "observed_order_id": str(oid), "review_status": reviews[oid]}
    bundles = {}
    if not record:
        from app.modules.product.model import SkuBundleComponent
        from app.modules.product.service import require_available_sku
        items = await service.version_items(session, version_id)
        await check_order_codes(session, items)
        for item in items:
            if item.sku_id is None:
                sku = await validate_fulfillment(session, item.fulfillment_sku_id, item.fulfillment_sku_code)
            else:
                sku = await require_available_sku(session, item.sku_id)
            if item.sku_id and (sku.jst_id or sku.jst_bundle_code):
                require(sku.sku_code == item.sku_code_snapshot, "商品编码已变更，请重新核对报价")
            if sku.jst_bundle_code:
                parts = (await session.scalars(select(SkuBundleComponent).where(
                    SkuBundleComponent.bundle_sku_id == sku.id))).all()
                if parts and all(p.quantity > 0 and p.quantity == int(p.quantity) for p in parts):
                    bundles[sku.sku_code] = {p.component_code: int(p.quantity) for p in parts}
    if bundles:
        data["bundle_parts"] = bundles
    shops = [
        {"id": key, "name": settings.jst_quote_write_shop_names.get(key, "").strip() or None}
        for key in sorted(configured_shops())
    ] if settings.jst_quote_writer_python else []
    buyers = await buyer_accounts(session, user, quote.customer_id, [x["id"] for x in shops])
    bindings = (await session.execute(
        select(JstSalesLink.jst_name, User.id, User.name)
        .join(User, User.id == JstSalesLink.user_id)
        .where(User.status == "active").order_by(JstSalesLink.jst_name)
    )).all()
    official_names = set(settings.jst_quote_formal_staff_names)
    staff = {name: (uid, display) for name, uid, display in bindings if name in official_names
             and name.strip() == name and name.isprintable() and 0 < len(name) <= 128}
    owner_names = [name for name, (uid, _) in staff.items() if uid == quote.owner_id]
    return {**data, "manual_methods": list(MANUAL_METHODS) if settings.jst_quote_manual_pay_enabled else [],
            "quick_enabled": settings.jst_quote_quick_pay_enabled,
            "buyer_account": customer_account(quote.customer_id), "linked_shop_ids": list(buyers), "sales_names": list(staff),
            "staff_display": {name: _staff_label(name, display) for name, (_, display) in staff.items()},
            "default_staff_name": owner_names[0] if len(owner_names) == 1 else None,
            "warehouses": {str(k): WAREHOUSES[str(k)] for k in WAREHOUSE_IDS},
            "carriers": CARRIERS, "shops": shops, "record": record, "customer_id": quote.customer_id,
            "cancelled_order_id": cancelled_order_id,
            "fingerprint": sha256(exact_json_dumps({
                "quote_id": quote.id, "version_id": version_id, "customer_id": quote.customer_id,
                "owner": quote.owner_id, "staff": staff, "cancelled_order_id": cancelled_order_id, **data,
            }).encode()).hexdigest()}


def _matching_lines(reservation, lines, *, grouped=False):
    """Prove exact quantities and prices, allowing only a frozen, fully expanded kit."""
    expected, actual = Counter(), Counter()
    expanded = {line["bundle"] for line in lines if line.get("bundle")}
    for item in reservation["items"]:
        code = item["sku_id"]
        if code in expanded:
            continue
        quantity = int(item["qty"])
        expected[code, Decimal(item["price"]), None if grouped else quantity] += quantity
    for line in lines:
        qty = Decimal(line.get("quantity") or 0)
        if (qty <= 0 or qty != int(qty) or line.get("price") is None
                or Decimal(line["price"]) < 0 or line.get("gift")):
            return False
        if not line.get("bundle"):
            actual[line.get("sku"), Decimal(line["price"]), None if grouped else int(qty)] += int(qty)
    if actual != expected:
        return False
    # 明示金额必须逐行核实。旧回执仅在普通无尾差且未拆单时可按单价反算。
    needs_amount = grouped or any(
        Decimal(i["amount"]) != line_amount(i["qty"], Decimal(i["price"]))
        for i in reservation["items"] if "amount" in i
    )
    if needs_amount or any(line.get("amount") is not None for line in lines):
        if any(line.get("amount") is None or Decimal(line["amount"]) < 0 for line in lines):
            return False
        if any(i.get("amount") is None for i in reservation["items"]):
            return False
        if grouped:
            # 对照同编码、同单价的原始金额比例，保留拆分到分的余数。
            bounds = {}
            for item in reservation["items"]:
                key = (item["sku_id"], Decimal(item["price"]))
                unit = Fraction(Decimal(item["amount"])) / int(item["qty"])
                low, high = bounds.get(key, (unit, unit))
                bounds[key] = min(low, unit), max(high, unit)
            for line in lines:
                if line.get("bundle"):
                    continue
                low, high = bounds[line["sku"], Decimal(line["price"])]
                value, qty = Fraction(Decimal(line["amount"])), int(Decimal(line["quantity"]))
                if value <= low * qty - Fraction(1, 100) or value >= high * qty + Fraction(1, 100):
                    return False

        def amounts(rows, sku, qty):
            totals = Counter()
            for row in rows:
                if row.get("bundle") or row[sku] in expanded:
                    continue
                key = (row[sku], Decimal(row["price"]))
                value = Decimal(row["amount"])
                if grouped:
                    totals[key] += value
                else:
                    totals[key + (Decimal(row[qty]), value)] += 1
            return totals
        if amounts(reservation["items"], "sku_id", "qty") != amounts(lines, "sku", "quantity"):
            return False
    for code in expanded:
        parts = reservation.get("bundle_parts", {}).get(code)
        kits = [i for i in reservation["items"] if i["sku_id"] == code]
        if not parts or len(kits) != 1:
            return False
        quantities = Counter()
        amount = Decimal(0)
        for line in lines:
            if line.get("bundle") == code:
                qty = Decimal(line["quantity"])
                quantities[line.get("sku")] += int(qty)
                price = Decimal(line["price"])
                if line.get("amount") is None:
                    amount += line_amount(qty, price)
                else:
                    value = Decimal(line["amount"])
                    if not jst_line_matches(qty, price, value):
                        return False
                    amount += value
        if quantities != {k: n * kits[0]["qty"] for k, n in parts.items()} or amount != Decimal(kits[0]["amount"]):
            return False
    return True


def _related_orders(reservation, parent, children):
    """A mixed-source merge cannot prove how much belongs to this quote."""
    split = parent["status"] == "Split"
    if (split and len(children) < 2) or (not split and len(children) != 1):
        return False
    if parent.get("is_split") or (split and parent.get("is_merge")):
        return False
    source = sha256(json.dumps([reservation["shop_id"], reservation["so_id"]]).encode()).hexdigest()
    if len({row.get("order_id") for row in [parent, *children]}) != len(children) + 1:
        return False
    for row in children:
        if (not row.get("order_id") or row.get("source_group") != source
                or row.get("status") not in ACTIVE_STATUSES
                or bool(row.get("is_split")) != split or bool(row.get("is_merge")) == split
                or not reservation.get("customer_account") or row.get("shop_buyer_id") != reservation["customer_account"]
                or row.get("source_payment_id") != parent.get("source_payment_id")
                or not row.get("items") or row.get("unsupported_currency")):
            return False
    for field, key in (("amount", "pay_amount"), ("freight", "freight")):
        if any(r.get(field) is None or Decimal(r[field]) < 0 for r in children):
            return False
        if sum(Decimal(r[field]) for r in children) != Decimal(reservation[key]):
            return False
    # 无整单优惠时，每张子单本身也要对平，不能相互抵消。
    if all(i.get("amount") is not None for i in reservation["items"]) and (
        sum(Decimal(i["amount"]) for i in reservation["items"]) + Decimal(reservation["freight"])
        == Decimal(reservation["pay_amount"])
    ):
        for row in children:
            if any(i.get("amount") is None for i in row["items"]):
                return False
            if sum(Decimal(i["amount"]) for i in row["items"]) + Decimal(row["freight"]) != Decimal(row["amount"]):
                return False
    return _matching_lines(reservation, [line for row in children for line in row["items"]], grouped=True)


def warehouse_check(expected, rows):
    # 拆合单按实际执行的子单逐一核对，不能仅凭原单或任一子单通过。
    codes = {str(row.get("wms_co_id") or "") for row in rows}
    known = sorted(c for c in codes if c.isdecimal() and int(c) > 0)
    status = "mismatch" if any(c != expected for c in known) else (
        "matched" if codes == {expected} else "pending")
    return {"warehouse_status": status, "actual_warehouses": known}


async def recheck_warehouse(record):
    if not record.get("wms_co_id"):
        return record
    try:
        page = await read_page({"so_ids": [record["so_id"]], "page_index": 1, "page_size": 20})
    except (ValueError, OSError, TimeoutError):
        raise AppError(ErrorCode.EXTERNAL_ERROR, "仓库回查失败，请稍后再查，无需重新下单", 502)
    ids = set(record.get("related_ids") or [record["order_id"]])
    rows = [r for r in page["items"] if r["online_order_no"] == record["so_id"]
            and r["shop_id"] == record["shop_id"]]
    actual = [r for r in rows if r["order_id"] in ids and r.get("status") in ACTIVE_STATUSES]
    require(not page["has_next"] and len(actual) == len(ids) and {r["order_id"] for r in actual} == ids
            and all(r["order_id"] in ids or r["order_id"] == record["order_id"] for r in rows),
            "聚水潭原单状态或拆合单关系有变化，请核对原单，无需重新下单")
    return {**record, **warehouse_check(record["wms_co_id"], actual)}


async def reconcile(session, user_id, quote_id, reservation):
    so_id = reservation["so_id"]
    try:
        page = await read_page({"so_ids": [so_id], "page_index": 1, "page_size": 20})
    except (ValueError, OSError, TimeoutError):
        page = {"items": [], "has_next": False}
    rows = [row for row in page["items"] if row["online_order_no"] == so_id
            and row["shop_id"] == reservation["shop_id"]]
    parents = [r for r in rows if r.get("status") in ("Split", "Merged")]
    if page["has_next"] or not rows or (len(rows) != 1 and len(parents) != 1):
        raise AppError(ErrorCode.EXTERNAL_ERROR, "聚水潭订单待核对，请回查原单号，系统不会重复提交", 502)
    row = (parents or rows)[0]
    require(row.get("order_id") and not row.get("unsupported_currency"), "请核对聚水潭原单号及人民币币种")
    if "customer_account" in reservation:
        require(row.get("shop_buyer_id") == reservation["customer_account"],
                "聚水潭买家账号与报价客户编号不一致，请核对原单")
    require(not reservation.get("observed_order_id") or row["order_id"] == reservation["observed_order_id"],
            "回查单号发生变化，请核对聚水潭原单")
    status = row.get("status")
    children = [r for r in rows if r is not row]
    related = bool(parents) and _related_orders(reservation, row, children)
    label = STATUS_LABELS.get(status)
    if not label and status not in ACTIVE_STATUSES:
        label = "订单状态待核对"
    if not label and (row.get("is_merge") or row.get("is_split")):
        label = STATUS_LABELS["Merged" if row.get("is_merge") else "Split"]
    if label and not related:
        pending = {**reservation, "review_status": label, "observed_order_id": row["order_id"]}
        if pending != reservation or (await latest_submission(session, quote_id))[0] == VERIFIED:
            await write_audit(session, operator_id=user_id, action=REVIEW, business_type="quote",
                              business_id=quote_id, after=pending)
            await session.commit()
        return pending
    reservation = {k: v for k, v in reservation.items() if k not in ("review_status", "observed_order_id")}
    require(row.get("amount") is not None and Decimal(row["amount"]) == Decimal(reservation["pay_amount"])
            and row.get("freight") is not None and Decimal(row["freight"]) == Decimal(reservation["freight"])
            and _matching_lines(reservation, row.get("items") or []), "聚水潭商品、价格或费用与报价不一致，请核对原单")
    if reservation.get("tax_note"):
        require(row.get("crm_tax_note") == reservation["tax_note"],
                "聚水潭订单已存在，含税便签未核对通过，请回查原单")
    if reservation.get("manual_digest"):
        require(row.get("manual_digest") == reservation["manual_digest"] and row.get("paid_amount") is not None
                and Decimal(row["paid_amount"]) == Decimal(reservation["manual_amount"]),
                "聚水潭支付信息与提交内容不一致，请回查原单，勿重复登记")
    if reservation.get("quick"):
        require(row.get("quick_confirmed") is True and row.get("paid_amount") is not None
                and Decimal(row["paid_amount"]) == Decimal(reservation["pay_amount"]),
                "快速支付记录未核对通过，请回查原单，勿重复支付")
    if "monthly" in reservation:
        labels = {v.strip() for v in str(row.get("labels") or "").replace("，", ",").split(",")}
        require(("月结（业务用）" in labels) == reservation["monthly"],
                "原单月结标签与提交不一致，请核对聚水潭原单")
    receipt = {**reservation, "order_id": row["order_id"], "jst_status": status}
    if reservation.get("crm_label") and "CRM" not in labels:
        receipt["crm_label_missing"] = True
    if related:
        receipt.update(relation=status, related_ids=[r["order_id"] for r in children])
    lines = [line for r in children or [row] for line in r["items"]]
    if any(line.get("bundle") for line in lines):
        receipt["fulfillment_items"] = [{"sku_id": i["sku"], "qty": int(Decimal(i["quantity"]))} for i in lines]
    if reservation.get("staff_name"):
        require(row.get("creator_name") == reservation["staff_name"],
                "聚水潭创建人未核对通过，请回查原单")
        # 2137 上传称创建人，2125 查询称业务员。订单回读不证明出库业绩归属。
        receipt["order_name_verified"] = True
        receipt["staff_verified"] = row.get("sales_staff_name") == reservation["staff_name"]
        if row.get("sales_staff_name") and not receipt["staff_verified"]:
            receipt["staff_mismatch"] = True
    if reservation.get("wms_co_id"):
        receipt.update(warehouse_check(reservation["wms_co_id"], children or [row]))
    if reservation.get("lc_id") and row.get("lc_id") != reservation["lc_id"]:
        receipt["carrier_mismatch"] = True
    await write_audit(session, operator_id=user_id, action=VERIFIED, business_type="quote", business_id=quote_id,
                      after=receipt)
    await session.commit()
    # 核实成功后立刻保留订单快照；未出库的 CRM 单也要在后续聚水潭状态同步时有本地状态可比对。
    try:
        from app.modules.order.jst_order_store import import_shipped_orders
        shops = {item.strip() for item in settings.jst_order_offline_shop_ids.split(",") if item.strip()}
        await import_shipped_orders(session, [row], captured_at=datetime.now(UTC), offline_shop_ids=shops)
        await session.commit()
    except Exception:
        import logging
        logging.getLogger(__name__).exception("聚水潭下单快照写入失败，留给定时补查：%s", row.get("order_id"))
    return receipt


def _new_reference():
    return f"CRM-{10_000_000 + secrets.randbelow(90_000_000)}"


async def allocate_order_reference(session):
    # Keep the number locked until the reservation commits, including across workers.
    for _ in range(16):
        ref = _new_reference()
        if session.get_bind().dialect.name == "postgresql":
            if not await session.scalar(text("SELECT pg_try_advisory_xact_lock(724601, :number)"),
                                        {"number": int(ref[4:])}):
                continue
        taken = await session.scalar(select(AuditLog.id).where(
            AuditLog.business_type == "quote", AuditLog.action.in_((RESERVED, VERIFIED, REVIEW, CANCELLED)),
            AuditLog.after_data["so_id"].as_string() == ref,
        ).limit(1))
        if taken is not None:
            continue
        if await session.scalar(select(JstOrder.order_id).where(JstOrder.online_order_no == ref).limit(1)) is not None:
            continue
        if await session.scalar(select(JstShipment.id).where(JstShipment.so_id == ref).limit(1)) is None:
            return ref
    raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "暂时无法生成唯一线上订单号，请稍后重试", 422)


async def submit(session, user, quote_id, version_id, form):
    data = await preview(session, user, quote_id, version_id)
    if data["record"]:
        require(data["record"]["version_id"] == version_id, "该报价曾用其他版本下单，请查看原单")
        if data["record"].get("order_id"):
            return data["record"]
        return await reconcile(session, user.id, quote_id, data["record"])
    require(form.fingerprint == data["fingerprint"], "报价有变化，请重新打开下单页面")
    require(settings.jst_quote_writer_python and form.shop_id in configured_shops(),
            "该店铺的正式写单授权尚未验收")
    require(sum((form.confirm_unpaid, form.confirm_quick, form.confirm_manual)) == 1
            and form.confirm_manual == (form.manual_payment is not None), "请确认一种付款方式")
    if form.confirm_quick:
        require(settings.jst_quote_quick_pay_enabled, "快速支付尚未启用")
    await require_unlinked(session, quote_id, version_id)
    require(os.access(settings.jst_quote_writer_python, os.X_OK), "聚水潭写单服务尚未就绪")
    so_id = await allocate_order_reference(session)
    stamp = datetime.now(BUSINESS_TZ).strftime("%Y-%m-%d %H:%M:%S")
    region = form.province + (form.city if form.city != form.province else "") + form.district
    remark = (f"收件人：{form.receiver_name}｜地址：{region}{form.address}｜电话：{form.receiver_phone}"
              f"｜配送方式：{form.delivery_method}")
    require(remark.isprintable(), "收件信息含有换行或不可见字符，请核对后再提交")
    order = dict(so_id=so_id, shop_id=int(form.shop_id), order_date=stamp, shop_modified=stamp,
                 shop_status="WAIT_BUYER_PAY",
                 receiver_name=form.receiver_name, receiver_phone=form.receiver_phone,
                 receiver_state=form.province, receiver_city=form.city, receiver_district=form.district,
                 receiver_address=form.address, remark=remark,
                 freight=data["freight"], pay_amount=data["pay_amount"],
                 items=[dict(**item, base_price=item["price"], shop_sku_id=item["sku_id"],
                             outer_oi_id=f"{so_id}-{n}") for n, item in enumerate(data["items"], 1)])
    reservation = dict(so_id=so_id, version_id=version_id, shop_id=form.shop_id,
                       pay_amount=str(data["pay_amount"]), freight=str(data["freight"]),
                       customer_id=data["customer_id"],
                       items=[{**item, "price": str(item["price"]), "amount": str(item["amount"])}
                              for item in data["items"]])
    if data.get("bundle_parts"):
        reservation["bundle_parts"] = data["bundle_parts"]
    account = customer_account(data["customer_id"])
    require(form.buyer_account in (None, account), "买家账号须与报价客户编号一致，请刷新页面")
    order["shop_buyer_id"] = reservation["customer_account"] = account
    if form.staff_name:
        require(form.staff_name in data.get("sales_names", []), "请选择已绑定的在职业务员")
        order["creator_name"] = reservation["staff_name"] = form.staff_name
    reservation["delivery_method"] = form.delivery_method
    reservation["monthly"] = form.monthly
    reservation["crm_label"] = True
    order["labels"] = "CRM,月结（业务用）" if form.monthly else "CRM"
    if form.confirm_quick:
        reservation["quick"] = True
        order["shop_status"] = "WAIT_SELLER_SEND_GOODS"
        order["pay"] = dict(outer_pay_id=f"{so_id}-PAY", pay_date=stamp, payment="快速支付",
                            seller_account=QUICK_ACCOUNT, buyer_account=QUICK_ACCOUNT, amount=data["pay_amount"])
    if form.manual_payment:
        require(settings.jst_quote_manual_pay_enabled, "手工支付尚未启用")
        pay = form.manual_payment.model_dump()
        try:
            validate_manual(pay, data["pay_amount"], stamp)
        except ValueError:
            raise AppError(ErrorCode.PARAM_ERROR, "请核对支付方式、金额、账号和付款时间", 422) from None
        ref = sha256(pay["outer_pay_id"].encode()).hexdigest()
        if session.get_bind().dialect.name == "postgresql":
            await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": int(ref[:15], 16)})
        require(not await session.scalar(select(AuditLog.id).where(
            AuditLog.business_type == "quote", AuditLog.action == RESERVED,
            AuditLog.after_data["manual_reference"].as_string() == ref).limit(1)),
            "该支付流水号已用于其他报价，请核对原单")
        order["shop_status"] = "WAIT_SELLER_SEND_GOODS"
        order["pay"] = pay
        reservation.update(manual_digest=payment_digest(pay), manual_reference=ref,
                           manual_amount=str(pay["amount"]), manual_method=pay["payment"])
    if form.landline:
        require(sum(c.isdigit() for c in form.landline) >= 7, "请核对固话号码")
    require(sum(c.isdigit() for c in form.receiver_phone) >= 7, "请核对手机号码")
    order["receiver_mobile"] = form.receiver_phone
    order["receiver_phone"] = form.landline or form.receiver_phone
    if form.receiver_zip:
        order["receiver_zip"] = form.receiver_zip
    require(all(not v or v.isprintable() for v in (form.buyer_message, form.seller_note)),
            "留言和备注请使用单行文本")
    if form.buyer_message:
        order["buyer_message"] = form.buyer_message
    if form.seller_note:
        order["remark"] += "｜备注：" + form.seller_note
    if form.offline_note:
        require(form.offline_note.isprintable() and not form.offline_note.startswith("CRM报价"),
                "线下备注请填写单行文本，不可使用系统报价标识")
        order["node"] = form.offline_note
    if form.wms_co_id is not None:
        require(form.wms_co_id in data.get("warehouses", {}), "请选择有效的发货仓库")
        order["wms_co_id"] = int(form.wms_co_id)
        reservation["wms_co_id"] = form.wms_co_id
    if form.lc_id is not None:
        require(form.lc_id in CARRIERS, "请选择有效的快递公司")
        order["lc_id"] = reservation["lc_id"] = form.lc_id
    if data.get("tax_in_price"):
        reservation["tax_in_price"] = True
    uid = user.id
    await write_audit(session, operator_id=uid, action=RESERVED, business_type="quote", business_id=quote_id,
                      after=reservation)
    await session.commit()
    try:
        await gateway(UPLOAD, [order])
    except (AppError, OSError):
        # A request can reach JST even if the caller sees a timeout.
        pass
    return await reconcile(session, uid, quote_id, reservation)

async def verified_link(session, so_id, shop_id, order_id):
    """Match only the exact returned order, shop and CRM reference."""
    match = re.fullmatch(ORDER_REFERENCE, str(so_id or ""))
    if not match:
        return None
    stmt = select(AuditLog.business_id, AuditLog.after_data).where(
        AuditLog.business_type == "quote", AuditLog.action.in_((VERIFIED, REVIEW)),
        AuditLog.after_data["so_id"].as_string() == so_id,
    )
    if match[1]:
        stmt = stmt.where(AuditLog.business_id == int(match[1]))
    row = (await session.execute(stmt.order_by(AuditLog.id.desc()).limit(1))).first()
    if not row:
        return None
    quote_id, record = row
    if not match[1] and not await session.scalar(select(QuoteVersion.id).where(
            QuoteVersion.id == record.get("version_id"), QuoteVersion.quote_id == quote_id)):
        return None
    if (record.get("so_id") != so_id or (match[2] and record.get("version_id") != int(match[2]))
            or str(record["shop_id"]) != str(shop_id) or not record.get("order_id") or str(record["order_id"]) != str(order_id)):
        return None
    customer = await session.scalar(select(Customer.id).where(
        Customer.id == record["customer_id"], Customer.deleted_at.is_(None)))
    return {**record, "quote_id": quote_id} if customer else None


async def sync_external_cancellation(session, receipt, row):
    """聚水潭侧已经取消的 CRM 单，自动写入取消留痕并保留付款信息，让报价可重新下单。"""
    if (row.get("status") not in CANCEL_STATUSES or row.get("is_split") or row.get("is_merge")
            or row.get("original_order_id")):
        return False
    quote_id = receipt.get("quote_id")
    if not quote_id:
        return False
    order_id = str(receipt["order_id"])
    action, active = await latest_submission(session, quote_id)
    if action != VERIFIED or not active or str(active.get("order_id")) != order_id:
        return False
    if await cancelled_receipt(session, quote_id, order_id):
        return False
    if await session.scalar(select(JstShipment.id).where(
        (JstShipment.o_id == int(order_id)) | (JstShipment.so_id == receipt["so_id"]),
        JstShipment.status == "Confirmed",
    ).limit(1)):
        return False
    snapshot = (await session.execute(select(JstOrder.q_status, JstOrder.payload).where(
        JstOrder.order_id == int(order_id)))).first()
    if snapshot is None or snapshot[0] not in CANCEL_STATUSES:
        return False
    status, payload = snapshot[0], snapshot[1] or {}
    await write_audit(
        session, operator_id=None, action=CANCELLED, business_type="quote", business_id=quote_id,
        source="SYSTEM", after={
            "order_id": order_id, "version_id": receipt["version_id"], "so_id": receipt["so_id"],
            "status": status, "paid_amount": payload.get("paid_amount"),
            "paid_at": payload.get("paid_at"), "source": "jst_sync",
        },
    )
    return True


async def require_unlinked(session, quote_id, version_id):
    linked_order = await session.scalar(select(JstOrder.order_id).where(
        JstOrder.quote_version_id == version_id,
        ~JstOrder.order_id.cast(String).in_(select(AuditLog.after_data["order_id"].as_string()).where(
            AuditLog.business_type == "quote", AuditLog.business_id == quote_id, AuditLog.action == CANCELLED,
        )),
    ).limit(1))
    require(linked_order is None, "当前报价已关联聚水潭订单")


class FulfillmentSelection(BaseModel):
    sku_id: int
    sku_code: str
    previous_sku_id: int | None


async def validate_fulfillment(session, sku_id, code):
    from app.modules.product.service import require_sku_for_new_business

    sku = await require_sku_for_new_business(session, sku_id)
    require(sku.crm_code, "商品编码未维护，请重新选择")
    require((sku.jst_id or sku.jst_bundle_code) and sku.jst_enabled == 1 and sku.sku_code == code,
            "商品编码已变更或未在聚水潭启用，请重新选择")
    return sku


async def bind_fulfillment(session, user, quote_id, version_id, item_id, choice):
    from app.modules.quote.model import QuoteItem

    _, _, action, record = await _order_source(session, user, quote_id, version_id)
    item = await session.get(QuoteItem, item_id)
    require(item and item.quote_version_id == version_id and item.inquiry_id and item.sku_id is None,
            "请选择该报价的定制明细")
    require(item.fulfillment_sku_id == choice.previous_sku_id, "商品已由他人更新，请刷新报价")
    require(not record or action == CANCELLED, "已提交或待回查的订单不允许更换商品")
    await require_unlinked(session, quote_id, version_id)
    sku = await validate_fulfillment(session, choice.sku_id, choice.sku_code)
    await write_audit(session, operator_id=user.id, action="bind_quote_sku", business_type="quote",
                      business_id=quote_id, before={"sku_code": item.fulfillment_sku_code},
                      after={"item_id": item_id, "version_id": version_id, "sku_id": sku.id, "sku_code": sku.sku_code})
    item.fulfillment_sku_id = sku.id
    item.fulfillment_sku_code = sku.sku_code
    await session.commit()
