"""Opt-in synthetic quotes only. There is deliberately no production transport."""
from datetime import datetime
from decimal import Decimal
import hashlib
import time
from uuid import uuid4
from zoneinfo import ZoneInfo

import asyncio
import json
from urllib.parse import urlencode
from urllib.request import Request, ProxyHandler, build_opener
from http.client import HTTPException
from app.modules.payment.jst_legacy_sandbox import _NoRedirect
from sqlalchemy import select

from app.core.audit import AuditLog, write_audit
from app.core.config import settings
from app.core.errors import AppError, ErrorCode
from app.core.jsonio import exact_json_dumps
from app.core.money import line_amount
from . import service
from .model import QuoteVersion

SHOP = 10411427
URL = "https://c.jushuitan.com/api/open/query.aspx"
ACTION = "sandbox_order_reserved"


def enabled(quote):
    return bool(settings.jst_sandbox_quote_no and quote.quote_no == settings.jst_sandbox_quote_no
                and settings.jst_legacy_sandbox_partner_id and settings.jst_legacy_sandbox_token.get_secret_value()
                and settings.jst_legacy_sandbox_partner_key.get_secret_value())


def require(condition, message):
    if not condition:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, message, 422)


async def gateway(method, body):
    partner = settings.jst_legacy_sandbox_partner_id
    token = settings.jst_legacy_sandbox_token.get_secret_value()
    key = settings.jst_legacy_sandbox_partner_key.get_secret_value()
    ts = str(int(time.time()))
    sign = hashlib.md5(f"{method}{partner}token{token}ts{ts}{key}".encode()).hexdigest()
    params = dict(method=method, partnerid=partner, token=token, ts=ts, sign=sign)
    def post():
        request = Request(URL + "?" + urlencode(params), data=exact_json_dumps(body).encode(),
                          headers={"Content-Type": "application/json"})
        with build_opener(ProxyHandler({}), _NoRedirect()).open(request, timeout=8) as response:
            return json.loads(response.read(2_000_000), parse_float=Decimal)
    try:
        result = await asyncio.to_thread(post)
    except (OSError, HTTPException, ValueError):
        raise AppError(ErrorCode.EXTERNAL_ERROR, "沙箱未返回有效结果，请重新核对原单", 502) from None
    if not isinstance(result, dict) or str(result.get("code")) != "0":
        raise AppError(ErrorCode.EXTERNAL_ERROR, "沙箱接口未成功，请核对测试授权和单据", 502)
    return result


async def prepare(db, user, quote_id, version_id):
    quote = await service.get_visible_quote(db, user, quote_id, for_update=True)
    require(enabled(quote), "仅允许指定的沙箱测试报价")
    require(quote.status == "accepted" and not quote.in_archive and quote.current_version_id == version_id,
            "请选择未归档且客户已接受的最新报价")
    v = await db.get(QuoteVersion, version_id)
    require(v and v.quote_id == quote_id and v.approval_status == "approved" and v.sent_at
            and v.accepted_at and not v.declined_at, "报价缺少审批、发送或接受记录")
    require(not v.distribution_pricing, "分销报价仅用于核价，不能从 CRM 下单")
    require(v.currency == "CNY", "仅支持人民币")
    require(not v.invoice_tax_amount and not v.discount_amount and not v.other_charge_amount,
            "沙箱暂不支持额外税费、折扣或其他费用，请勿拆改原报价")
    freight = Decimal(0)
    for c in await service.version_charges(db, version_id):
        payer = service.quote_charge_freight_payer(c)
        require(c.currency == "CNY" and payer in ("customer", "company") and c.amount >= 0
                and (payer == "customer" or not c.amount), "运费未确认或存在不支持的费用")
        freight += c.amount
    items = []
    for line in await service.version_items(db, version_id):
        code = line.sku_code_snapshot if line.sku_id else line.fulfillment_sku_code
        require(code and (line.sku_id or (line.inquiry_id and line.fulfillment_sku_id)),
                "定制商品须先具有聚水潭商品编码")
        if line.sku_id is None:
            from .jst_order_submit import validate_fulfillment
            await validate_fulfillment(db, line.fulfillment_sku_id, code)
        require(line.quoted_price > 0 and line.quantity > 0 and line.quantity == int(line.quantity),
                "沙箱要求正整数数量和正单价")
        amount = line_amount(line.quantity, line.quoted_price)
        require(amount > 0, "商品金额必须大于零")
        items.append(dict(sku_id=code, qty=int(line.quantity),
                          price=line.quoted_price, amount=amount))
    require(items and sum(i["amount"] for i in items) + freight == v.total_amount, "商品与运费合计不符")
    info = dict(shop_id=SHOP, version_id=version_id, items=items, freight=freight, pay_amount=v.total_amount)
    info["fingerprint"] = hashlib.sha256(exact_json_dumps(info).encode()).hexdigest()
    return info


async def previous(db, quote_id):
    return await db.scalar(select(AuditLog.after_data).where(
        AuditLog.business_type == "quote", AuditLog.business_id == quote_id,
        AuditLog.action == ACTION).order_by(AuditLog.id.desc()).limit(1))


async def preview(db, user, quote_id, version_id):
    info = await prepare(db, user, quote_id, version_id)
    prior = await previous(db, quote_id)
    if not prior:
        from .jst_order_submit import check_order_codes
        await check_order_codes(db, await service.version_items(db, version_id))
    require(not prior or prior["fingerprint"] == info["fingerprint"], "此报价已有其他版本的沙箱记录，请核对")
    return {
        **info,
        "so_id": prior["so_id"] if prior else None,
        "payment_mode": prior.get("payment_mode", "unpaid") if prior else None,
    }


async def verify(db, user_id, quote_id, info):
    so_id = info["so_id"]
    result = await gateway("orders.single.query", dict(so_ids=[so_id], page_index=1, page_size=10))
    rows = [row for row in result.get("orders", []) if row.get("so_id") == so_id and row.get("shop_id") == SHOP]
    if len(rows) != 1:
        raise AppError(ErrorCode.EXTERNAL_ERROR, f"沙箱单号 {so_id} 待核对，再次点击只回查，不重复建单", 502)
    row = rows[0]
    paid_in_full = info["payment_mode"] == "paid_in_full"
    expected_status = "WaitConfirm" if paid_in_full else "WaitPay"
    expected_paid = info["pay_amount"] if paid_in_full else 0
    if paid_in_full:
        payments = [payment for payment in row.get("pays") or []
                    if payment.get("status") == "Confirmed" and payment.get("is_order_pay") is True]
        require(len(payments) == 1 and payments[0].get("amount") == expected_paid,
                "沙箱未返回预期的全款记录，请核对原单")

    def lines(items):
        return sorted((str(x.get("sku_id")), x.get("qty"), x.get("price"), x.get("amount")) for x in items)
    require(row.get("o_id") and row.get("pay_amount") == info["pay_amount"]
            and row.get("freight") == info["freight"] and row.get("paid_amount") == expected_paid
            and row.get("status") == expected_status and lines(row.get("items", [])) == lines(info["items"]),
            "沙箱返回的金额、状态或商品不一致，请人工核对原单")
    receipt = dict(so_id=so_id, o_id=row["o_id"], version_id=info["version_id"], shop_id=SHOP,
                   pay_amount=info["pay_amount"], paid_amount=expected_paid, status=expected_status)
    await write_audit(db, operator_id=user_id, action="sandbox_order_verified",
                      business_type="quote", business_id=quote_id, after=receipt)
    await db.commit()
    return receipt


async def submit(db, user, quote_id, version_id, fingerprint, payment_mode):
    uid = user.id
    info = await preview(db, user, quote_id, version_id)
    require(fingerprint == info["fingerprint"], "报价信息发生变化，请重新预览")
    require(info["payment_mode"] in (None, payment_mode),
            "付款状态已随原单提交，请按原付款状态回查")
    info["payment_mode"] = payment_mode
    if not info["so_id"]:
        shops = await gateway("shops.query", dict(page_index=1, page_size=100))
        require(any(s.get("shop_id") == SHOP and s.get("shop_site") == "线下店铺" and s.get("enabled")
                    for s in shops["datas"]), "测试店铺不可用")
        codes = {item["sku_id"] for item in info["items"]}
        require(len(codes) <= 50 and all("," not in code for code in codes), "请检查沙箱商品编码和种类数")
        skus = await gateway("sku.query", dict(sku_ids=",".join(sorted(codes)), page_index=1, page_size=50))
        require(codes <= {s["sku_id"] for s in skus["datas"] if s.get("enabled") == 1}, "商品在沙箱中不存在或未启用")
        so_id = "CRMSB" + uuid4().hex[:18]
        info["so_id"] = so_id
        # Commit the reservation under the quote lock BEFORE the external request.
        await write_audit(db, operator_id=uid, action=ACTION, business_type="quote", business_id=quote_id,
                          after=dict(so_id=so_id, version_id=version_id, fingerprint=fingerprint,
                                     payment_mode=payment_mode))
        await db.commit()
        stamp = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")
        order = dict(shop_id=SHOP, so_id=so_id, order_date=stamp, shop_modified=stamp,
                     shop_status="WAIT_BUYER_PAY", shop_buyer_id=so_id,
                     receiver_state="浙江省", receiver_city="金华市", receiver_district="义乌市",
                     receiver_address="沙箱模拟地址禁止发货", receiver_name="沙箱测试",
                     receiver_phone="13800000000", remark="沙箱接口验证 禁止审核发货",
                     pay_amount=info["pay_amount"], freight=info["freight"],
                     items=[dict(**x, base_price=x["price"], shop_sku_id=x["sku_id"],
                                 name="沙箱测试商品", outer_oi_id=f"{so_id}{n:03}")
                            for n, x in enumerate(info["items"], 1)])
        if payment_mode == "paid_in_full":
            order["shop_status"] = "WAIT_SELLER_SEND_GOODS"
            order["pay"] = dict(outer_pay_id=f"{so_id}-PAY", pay_date=stamp, payment="银行转账",
                                seller_account="CRM-SANDBOX-SELLER", buyer_account=so_id,
                                amount=info["pay_amount"])
        try:
            await gateway("jushuitan.orders.upload", [order])
        except AppError:
            # A timeout may have occurred after acceptance. Only read back.
            pass
    return await verify(db, uid, quote_id, info)
