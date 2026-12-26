"""聚水潭 read-only order payload and attribution helpers."""
import contextlib
import hashlib
import re

from sqlalchemy import distinct, func, or_, select
from decimal import Decimal, InvalidOperation
from datetime import datetime
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time


def _decimal(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        return None
    return str(result) if result.is_finite() else None


def _timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    if stamp.year >= 2000:
        return stamp.isoformat(sep=" ", timespec="seconds")
    return None


SERVICE_TYPES = ("换货订单", "补发订单")

# 供销订单网页补查（只读）：正式订单接口查不到时，由同步任务通过已登录浏览器补快照。
SUPPLY_BROWSER_MAX_IDS = 300
SUPPLY_BROWSER_SCRIPT = Path(__file__).with_name("jst_supply_browser.cjs")
SUPPLY_BROWSER_LOCK = Path("/var/lib/crm-jst-paid-retry/writer.lock")
SUPPLY_BROWSER_LOGIN_MARKER = Path("/var/lib/crm-jst-paid-retry/login-required")
SUPPLY_BROWSER_GUARD = Path("/opt/crm-jst-browser-login/resource_guard.py")
SUPPLY_BROWSER_USER = "crm-jst-browser"

# 普通订单网页补查（只读）：标准订单接口不返回的拼多多/天猫等订单，由同步任务走订单页兜底。
ORDER_WEB_BROWSER_MAX_IDS = 50
ORDER_WEB_BROWSER_SCRIPT = Path(__file__).with_name("jst_order_web_browser.cjs")


def _positive_int(value):
    text = str(value if value is not None else "").strip()
    if text.isascii() and text.isdecimal():
        number = int(text)
        if 0 < number < 2**63:
            return number
    return None


def _supply_labels(raw):
    labels = raw.get("labels")
    if isinstance(labels, list):
        return ",".join(str(item).strip() for item in labels if str(item).strip()) or None
    if isinstance(labels, str):
        return labels or None
    return None


def parse_supply_rows(raw_rows):
    """把供销订单网页接口的原始行转成现有订单快照结构，绝不补造缺失字段。"""
    if not isinstance(raw_rows, list) or len(raw_rows) > SUPPLY_BROWSER_MAX_IDS:
        raise ValueError("供销订单网页返回行数不合法")
    official_rows = []
    split_flags = []
    seen = set()
    for raw in raw_rows:
        if not isinstance(raw, dict):
            raise ValueError("供销订单网页返回格式错误")
        oid = _positive_int(raw.get("oid"))
        if not oid or oid in seen:
            raise ValueError("供销订单网页单号不合法或重复")
        seen.add(oid)
        ordered_at = _timestamp(raw.get("orderTime"))
        if not ordered_at:
            raise ValueError("供销订单缺少下单时间")
        currency = str(raw.get("currency") or "").strip().upper()
        if currency not in ("", "CNY", "RMB"):
            raise ValueError("供销订单不是人民币，拒绝导入")
        shop_id = _positive_int(raw.get("shopId"))
        if not shop_id:
            raise ValueError("供销订单缺少店铺编号")
        raw_so_id = str(raw.get("rawSoId") or "").strip()
        items = []
        for item in raw.get("disInnerOrderGoodsViewList") or []:
            if not isinstance(item, dict):
                raise ValueError("供销订单商品行格式错误")
            oi_id = _positive_int(item.get("oiId"))
            items.append({
                "sku_id": item.get("itemCode"),
                "name": item.get("itemName"),
                "qty": item.get("itemCount"),
                "price": item.get("price") if item.get("price") is not None else item.get("drpPrice"),
                "amount": item.get("totalPrice"),
                "src_combine_sku_id": None,
                "is_gift": bool(item.get("isGift")),
                "sku_type": item.get("skuType") or "normal",
                **({"raw_so_id": raw_so_id} if raw_so_id else {}),
                **({"oi_id": oi_id} if oi_id else {}),
            })
        distributor_id = _positive_int(raw.get("topDrpCoIdFrom")) or _positive_int(raw.get("channelCoId"))
        buyer_id = _positive_int(raw.get("buyerId")) or _positive_int(raw.get("buyer_id"))
        official_rows.append({
            "o_id": str(oid),
            "so_id": raw.get("soId"),
            "shop_name": raw.get("shopName"),
            "shop_id": str(shop_id),
            "order_date": ordered_at,
            "status": raw.get("orderStatus"),
            "type": raw.get("orderType"),
            "labels": _supply_labels(raw),
            "currency": "CNY",
            "pay_amount": raw.get("payAmount"),
            "freight": raw.get("freight"),
            "free_amount": raw.get("freeAmount"),
            "shop_free_amount": raw.get("shopFreeAmount"),
            "platform_free_amount": raw.get("platformFreeAmount"),
            "paid_amount": raw.get("paidAmount"),
            "pay_date": raw.get("payTime"),
            "buyer_id": buyer_id,
            "drp_co_id_from": distributor_id,
            "drp_from": raw.get("channelName"),
            "order_staff_name": None,
            "is_split": raw.get("isSplit") is True,
            "is_merge": raw.get("isMerge") is True,
            "wms_co_id": raw.get("wmsCoId"),
            "items": items,
        })
        split_flags.append(raw.get("isSplit") is not True)
    parsed = []
    for offset in range(0, len(official_rows), 100):
        chunk = official_rows[offset:offset + 100]
        parsed.extend(parse_page({
            "code": 0,
            "data": {"page_index": 1, "has_next": False, "orders": chunk},
        }, 1)["items"])
    for row, unsplit in zip(parsed, split_flags):
        if unsplit:
            # 供销原始行明确标了 isSplit=false；不伪造父子关系，只记录“非拆单已核对”。
            row["split_checked"] = True
    return {"items": parsed, "has_next": False}


def parse_web_order_rows(raw_rows):
    """把已登录订单页的原始行转换为现有订单快照结构，不补造任何缺失字段。"""
    if not isinstance(raw_rows, list) or len(raw_rows) > ORDER_WEB_BROWSER_MAX_IDS:
        raise ValueError("网页订单返回行数不合法")
    official_rows = []
    seen = set()
    for raw in raw_rows:
        if not isinstance(raw, dict):
            raise ValueError("网页订单返回格式错误")
        oid = _positive_int(raw.get("o_id"))
        if not oid or oid in seen:
            raise ValueError("网页订单单号不合法或重复")
        seen.add(oid)
        ordered_at = _timestamp(raw.get("order_date"))
        if not ordered_at:
            raise ValueError("网页订单缺少下单时间")
        currency = str(raw.get("currency") or "").strip().upper()
        if currency not in ("", "CNY", "RMB"):
            raise ValueError("网页订单不是人民币，拒绝导入")
        shop_id = _positive_int(raw.get("shop_id"))
        if not shop_id:
            raise ValueError("网页订单缺少店铺编号")
        status = str(raw.get("src_status") or "").strip()
        if not status:
            raise ValueError("网页订单缺少原始状态")
        raw_items = raw.get("items")
        if not isinstance(raw_items, list):
            raise ValueError("网页订单缺少商品明细字段")
        items = []
        for item in raw_items:
            if not isinstance(item, dict):
                raise ValueError("网页订单商品行格式错误")
            oi_id = _positive_int(item.get("oi_id"))
            items.append({
                "sku_id": item.get("sku_id"),
                "name": item.get("name"),
                "qty": item.get("qty"),
                "price": item.get("price"),
                "amount": item.get("amount"),
                "src_combine_sku_id": item.get("src_combine_sku_id"),
                "is_gift": item.get("is_gift") is True,
                "sku_type": item.get("sku_type") or "normal",
                **({"raw_so_id": item["raw_so_id"]} if item.get("raw_so_id") else {}),
                **({"oi_id": oi_id} if oi_id else {}),
            })
        official_rows.append({
            "o_id": str(oid),
            "so_id": raw.get("so_id"),
            "shop_name": raw.get("shop_name"),
            "shop_id": str(shop_id),
            "order_date": ordered_at,
            "status": status,
            "type": raw.get("type"),
            "labels": _supply_labels(raw),
            "currency": currency or "CNY",
            "pay_amount": raw.get("pay_amount"),
            "freight": raw.get("freight"),
            "free_amount": raw.get("free_amount"),
            "shop_free_amount": raw.get("shop_free_amount"),
            "platform_free_amount": raw.get("platform_free_amount"),
            "paid_amount": raw.get("paid_amount"),
            "pay_date": raw.get("pay_date"),
            "buyer_id": _positive_int(raw.get("buyer_id")),
            "drp_co_id_from": _positive_int(raw.get("drp_co_id_from")),
            "drp_from": raw.get("drp_from"),
            "order_staff_name": raw.get("order_staff_name"),
            "is_split": raw.get("is_split") is True,
            "is_merge": raw.get("is_merge") is True,
            "wms_co_id": raw.get("wms_co_id"),
            "outer_pay_id": raw.get("outer_pay_id"),
            "node": raw.get("node"),
            "link_o_id": raw.get("link_o_id"),
            "as_id": raw.get("as_id"),
            "items": items,
        })
    parsed = []
    for offset in range(0, len(official_rows), 100):
        chunk = official_rows[offset:offset + 100]
        parsed.extend(parse_page({
            "code": 0,
            "data": {"page_index": 1, "has_next": False, "orders": chunk},
        }, 1)["items"])
    return {"items": parsed, "has_next": False}


def _supply_deferred(reason):
    return {"items": [], "has_next": False, "deferred": reason}


def _supply_browser_fetch(oid_list):
    """在受限临时 systemd 单元里启动已登录浏览器，读取供销订单原始行并规范化。"""
    if not isinstance(oid_list, list) or not 1 <= len(oid_list) <= SUPPLY_BROWSER_MAX_IDS:
        raise ValueError("供销网页补查单号数量不合法")
    ids = []
    for value in oid_list:
        oid = _positive_int(value)
        if not oid:
            raise ValueError("供销网页补查单号不合法")
        ids.append(str(oid))
    if len(set(ids)) != len(ids):
        raise ValueError("供销网页补查单号重复")
    if not Path("/usr/bin/systemd-run").exists() or not Path("/run/systemd/system").is_dir():
        return _supply_deferred("browser_unavailable")
    import fcntl
    if not SUPPLY_BROWSER_SCRIPT.is_file():
        raise RuntimeError("供销订单网页读取脚本缺失")
    if SUPPLY_BROWSER_LOGIN_MARKER.exists():
        return _supply_deferred("login_required")
    if SUPPLY_BROWSER_GUARD.is_file():
        try:
            import importlib.util
            spec = importlib.util.spec_from_file_location("_crm_jst_resource_guard", SUPPLY_BROWSER_GUARD)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            module.check_capacity(browser=False)
        except Exception as exc:
            if exc.__class__.__name__ in ("HighLoad", "RuntimeError"):
                return _supply_deferred("capacity")
            raise
    SUPPLY_BROWSER_LOCK.parent.mkdir(parents=True, exist_ok=True)
    with SUPPLY_BROWSER_LOCK.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return _supply_deferred("browser_busy")
        if SUPPLY_BROWSER_LOGIN_MARKER.exists():
            return _supply_deferred("login_required")
        unit = f"crm-jst-supply-read-{os.getpid()}-{int(time.time() * 1000)}"
        argv = [
            "/usr/bin/systemd-run", f"--unit={unit}", "--collect", "--wait", "--pipe", "--quiet",
            "--property=Type=oneshot", "--property=MemoryMax=2G",
            "--property=TimeoutStartSec=42", "--property=RuntimeMaxSec=45",
            "--property=WorkingDirectory=/opt/crm-jst-browser-login",
            "/usr/sbin/runuser", "-u", SUPPLY_BROWSER_USER, "--",
            "/usr/bin/env", "HOME=/var/lib/crm-jst-browser",
            "CRM_JST_PLAYWRIGHT=/opt/crm-jst-browser-login/playwright",
            "CRM_JST_PROFILE=/var/lib/crm-jst-browser/profile",
            "PATH=/usr/local/bin:/usr/bin:/bin", "LANG=C.UTF-8", "TZ=Asia/Shanghai",
            "/usr/bin/node", str(SUPPLY_BROWSER_SCRIPT),
        ]
        try:
            completed = subprocess.run(
                argv, input=json.dumps({"oid_list": ids}, ensure_ascii=False),
                capture_output=True, text=True, timeout=47,
            )
        except subprocess.TimeoutExpired:
            return _supply_deferred("timeout")
        stderr = (completed.stderr or "").strip()
        if "CRM_PROFILE_BUSY" in stderr:
            return _supply_deferred("browser_busy")
        if "CRM_LOGIN_REQUIRED" in stderr:
            return _supply_deferred("login_required")
        if completed.returncode != 0:
            detail = stderr.splitlines()[-1] if stderr else f"exit {completed.returncode}"
            return {"items": [], "has_next": False, "error": detail[:300]}
        try:
            payload = json.loads(completed.stdout)
        except (TypeError, ValueError):
            return {"items": [], "has_next": False, "error": "供销订单网页返回不是 JSON"}
        if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
            return {"items": [], "has_next": False, "error": "供销订单网页返回格式错误"}
        raw_items = payload["items"]
        if len(raw_items) > len(ids):
            return {"items": [], "has_next": False, "error": "供销订单网页返回数量异常"}
        if any(not isinstance(item, dict) or str(item.get("oid")) not in set(ids) for item in raw_items):
            return {"items": [], "has_next": False, "error": "供销订单网页返回了未请求的单号"}
        return parse_supply_rows(raw_items)


def _order_web_browser_fetch(oid_list):
    """在受限临时 systemd 单元里启动已登录浏览器，读取普通订单页原始行并规范化。"""
    if not isinstance(oid_list, list) or not 1 <= len(oid_list) <= ORDER_WEB_BROWSER_MAX_IDS:
        raise ValueError("网页订单补查单号数量不合法")
    ids = []
    for value in oid_list:
        oid = _positive_int(value)
        if not oid:
            raise ValueError("网页订单补查单号不合法")
        ids.append(str(oid))
    if len(set(ids)) != len(ids):
        raise ValueError("网页订单补查单号重复")
    if not Path("/usr/bin/systemd-run").exists() or not Path("/run/systemd/system").is_dir():
        return _supply_deferred("browser_unavailable")
    import fcntl
    if not ORDER_WEB_BROWSER_SCRIPT.is_file():
        raise RuntimeError("网页订单读取脚本缺失")
    if SUPPLY_BROWSER_LOGIN_MARKER.exists():
        return _supply_deferred("login_required")
    if SUPPLY_BROWSER_GUARD.is_file():
        try:
            import importlib.util
            spec = importlib.util.spec_from_file_location("_crm_jst_resource_guard", SUPPLY_BROWSER_GUARD)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            module.check_capacity(browser=False)
        except Exception as exc:
            if exc.__class__.__name__ in ("HighLoad", "RuntimeError"):
                return _supply_deferred("capacity")
            raise
    SUPPLY_BROWSER_LOCK.parent.mkdir(parents=True, exist_ok=True)
    with SUPPLY_BROWSER_LOCK.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return _supply_deferred("browser_busy")
        if SUPPLY_BROWSER_LOGIN_MARKER.exists():
            return _supply_deferred("login_required")
        unit = f"crm-jst-order-web-read-{os.getpid()}-{int(time.time() * 1000)}"
        argv = [
            "/usr/bin/systemd-run", f"--unit={unit}", "--collect", "--wait", "--pipe", "--quiet",
            "--property=Type=oneshot", "--property=MemoryMax=2G",
            "--property=TimeoutStartSec=75", "--property=RuntimeMaxSec=80",
            "--property=WorkingDirectory=/opt/crm-jst-browser-login",
            "/usr/sbin/runuser", "-u", SUPPLY_BROWSER_USER, "--",
            "/usr/bin/env", "HOME=/var/lib/crm-jst-browser",
            "CRM_JST_PLAYWRIGHT=/opt/crm-jst-browser-login/playwright",
            "CRM_JST_PROFILE=/var/lib/crm-jst-browser/profile",
            "PATH=/usr/local/bin:/usr/bin:/bin", "LANG=C.UTF-8", "TZ=Asia/Shanghai",
            "/usr/bin/node", str(ORDER_WEB_BROWSER_SCRIPT),
        ]
        try:
            completed = subprocess.run(
                argv, input=json.dumps({"oid_list": ids}, ensure_ascii=False),
                capture_output=True, text=True, timeout=82,
            )
        except subprocess.TimeoutExpired:
            return _supply_deferred("timeout")
        stderr = (completed.stderr or "").strip()
        if "CRM_PROFILE_BUSY" in stderr:
            return _supply_deferred("browser_busy")
        if "CRM_LOGIN_REQUIRED" in stderr:
            return _supply_deferred("login_required")
        if completed.returncode != 0:
            detail = stderr.splitlines()[-1] if stderr else f"exit {completed.returncode}"
            return {"items": [], "has_next": False, "error": detail[:300]}
        try:
            payload = json.loads(completed.stdout)
        except (TypeError, ValueError):
            return {"items": [], "has_next": False, "error": "网页订单返回不是 JSON"}
        if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
            return {"items": [], "has_next": False, "error": "网页订单返回格式错误"}
        raw_items = payload["items"]
        if len(raw_items) > len(ids):
            return {"items": [], "has_next": False, "error": "网页订单返回数量异常"}
        if any(not isinstance(item, dict) or str(item.get("o_id")) not in set(ids) for item in raw_items):
            return {"items": [], "has_next": False, "error": "网页订单返回了未请求的单号"}
        try:
            return parse_web_order_rows(raw_items)
        except ValueError as exc:
            return {"items": [], "has_next": False, "error": str(exc)[:300]}


def service_order_filter(column):
    types = "," + func.replace(func.coalesce(column, ""), " ", "") + ","
    return or_(*(types.contains(f",{kind},") for kind in SERVICE_TYPES))


def service_kind(value):
    types = {part.strip() for part in str(value or "").split(",")}
    kinds = types.intersection(SERVICE_TYPES)
    return next(iter(kinds)) if len(kinds) == 1 else None


def service_link(row):
    # Keep separate from split-order grouping: this is a new physical order.
    if not service_kind(row.get("type")):
        return {}
    ids = [str(row.get(k) or "") for k in ("link_o_id", "as_id")]
    if not all(v.isascii() and v.isdecimal() and len(v) <= 19 and 0 < int(v) < 2**63 for v in ids):
        return {}
    if int(ids[0]) == int(row["o_id"]):
        return {}
    return {"service_parent_id": str(int(ids[0])), "service_case_id": str(int(ids[1]))}


def replacement_only(row):
    """An explicitly linked free replacement with a negative discount artefact."""
    if (service_kind(row.get("type")) != "补发订单" or not service_link(row)
            or row.get("status") != "Sent" or row.get("is_merge") or row.get("is_split")
            or row.get("pays") or not row.get("items")
            or str(row.get("currency") or "").strip().upper() not in ("", "CNY", "RMB")):
        return False
    values = [_decimal(v) for v in [row.get("pay_amount"), row.get("free_amount"),
              row.get("paid_amount"), 0 if row.get("freight") is None else row["freight"],
              *(i.get("amount") for i in row["items"])]]
    if None in values:
        return False
    due, discount, *rest = map(Decimal, values)
    return due < 0 and -due == discount and all(v == 0 for v in rest)


def split_evidence(row):
    """Keep non-reversible identifiers only. A split flag alone proves no allocation."""
    shop = str(row.get("shop_id") or "")
    items = row.get("items") or []
    raw = {str(i.get("raw_so_id") or "") for i in items}
    if not shop or shop == "0" or len(raw) != 1 or "" in raw:
        return {}
    key = hashlib.sha256(json.dumps([shop, raw.pop()]).encode()).hexdigest()
    result = {"source_group": key}
    pays = row.get("pays") or []
    merged = row.get("is_merge") is True
    if merged:
        if {s.strip() for s in str(row.get("type") or "").split(",")} != {"普通订单", "供销Plus"}:
            return result
        result["merged_split"] = True
    if (row.get("is_split") is not True or row.get("status") not in ("Sent", "Delivering")
            or (row.get("is_merge") and not merged) or len(pays) not in (1, 3, 5) or not row.get("l_id")
            or str(row.get("currency") or "").strip().upper() not in ("", "CNY", "RMB")):
        return result
    if any(not pay.get("pay_id") or pay.get("status") != "Confirmed"
           or pay.get("is_order_pay") is not True or str(pay.get("o_id")) != str(row["o_id"])
           for pay in pays):
        return result
    if len({str(pay["pay_id"]) for pay in pays}) != len(pays):
        return result
    # Only exact consecutive reversal pairs may precede the last positive payment.
    if len(pays) > 1:
        entries = [_decimal(pay.get("amount")) for pay in pays]
        if None in entries or any(Decimal(entries[i]) <= 0 or Decimal(entries[i]) != -Decimal(entries[i+1])
                                  for i in range(0, len(entries)-1, 2)):
            return result
        dates = [_timestamp(pay.get("pay_date")) for pay in pays]
        if None in dates or dates != sorted(dates):
            return result
    pay = pays[-1]
    values = [_decimal(v) for v in [row.get("pay_amount"), row.get("paid_amount"),
              pay.get("amount"), 0 if row.get("freight") is None else row["freight"],
              *(i.get("amount") for i in items)]]
    if None in values:
        return result
    due, paid, payment, freight, *lines = map(Decimal, values)
    if due > 0 and due == paid == payment == sum(lines) + freight and min(freight, *lines) >= 0:
        receipt = hashlib.sha256(str(pay["pay_id"]).encode()).hexdigest()
        if row.get("status") == "Delivering":
            # 只给待出库榜单核验使用，不生成正式收款或已发货凭证。
            if not merged:
                result["pending_receipt"] = receipt
                result["pending_tracking"] = str(row["l_id"])
            return result
        result["split_receipt"] = receipt
        result["split_tracking"] = str(row["l_id"])
    return result


def sales_review(row):
    # A note identifies a correction, but does not establish the accounting amount.
    note = str(row.get("node") or "")
    if "胜算" not in note or not any(word in note for word in ("修改", "调账", "调整")):
        return {}
    raw = {str(i.get("raw_so_id") or "").strip() for i in row.get("items") or []}
    ref = next(iter(raw)) if len(raw) == 1 else ""
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", ref):
        ref = ""
    version = hashlib.sha256(json.dumps([row.get(k) for k in (
        "o_id", "shop_id", "modified", "pay_amount", "status", "currency", "items", "node"
    )], sort_keys=True, default=str).encode()).hexdigest()
    return {"sales_review": {"ref": ref, "version": version}}


def payment_digest(pay):
    # Compare all six fields without returning payment accounts in API or audit records.
    values = [pay.get(k) for k in ("payment", "outer_pay_id", "pay_date", "buyer_account", "seller_account")]
    amount = _decimal(pay.get("amount"))
    if not amount or not all(isinstance(v, str) and v for v in values):
        return None
    value = Decimal(amount)
    if not 0 < value < 10**14 or value != value.quantize(Decimal(".01")):
        return None
    return hashlib.sha256(json.dumps([*values, format(value, ".2f")]).encode()).hexdigest()


def parse_page(result, page):
    data = result.get("data") if isinstance(result.get("data"), dict) else result
    rows = data.get("orders")
    if (str(result.get("code")) != "0" or data.get("page_index") != page
            or type(data.get("has_next")) is not bool or not isinstance(rows, list)
            or len(rows) > 100 or (data["has_next"] and not rows)):
        raise ValueError("Invalid order page")
    orders = []
    for row in rows:
        order_id = str(row.get("o_id") or "")
        if not order_id.isascii() or not order_id.isdecimal():
            raise ValueError("Invalid ERP order id")
        currency = str(row.get("currency") or "").strip().upper()
        cny = currency in ("", "CNY", "RMB")
        paid_amount = _decimal(row.get("paid_amount")) if cny else None
        # Only retain the standardized CRM line, never unrelated staff notes.
        tax_notes = [line.strip() for line in str(row.get("node") or "").splitlines()
                     if re.fullmatch(r"CRM报价 [A-Za-z0-9_-]+｜货款 [0-9.]+｜运费 [0-9.]+｜优惠 -?[0-9.]+"
                                     r"｜税率 [0-9.]+%｜税额 [0-9.]+｜含税应收 [0-9.]+", line.strip())]
        payment_rows = row.get("pays")
        zero_payment = False
        quick = False
        manual_digest = None
        if cny and isinstance(payment_rows, list) and len(payment_rows) == 1 and isinstance(payment_rows[0], dict):
            pay = payment_rows[0]
            zero_payment = (not row.get("is_merge") and pay.get("status") == "Confirmed"
                            and pay.get("is_order_pay") is True and pay.get("currency") in (None, "", "CNY", "RMB")
                            and _decimal(pay.get("amount")) is not None and Decimal(str(pay["amount"])) == 0)
            if (pay.get("status") == "Confirmed" and pay.get("is_order_pay") is True
                    and pay.get("payment") != "快速支付" and re.fullmatch(r"(?:CRM-[0-9]{8}|CRM-Q[0-9]+-V[0-9]+(?:-R[0-9]+)?)", str(row.get("so_id")))):
                manual_digest = payment_digest(pay)
            quick = bool(pay.get("payment") == "快速支付" and pay.get("status") == "Confirmed"
                         and pay.get("is_order_pay") is True and pay.get("outer_pay_id") == f"{row.get('so_id')}-PAY"
                         and paid_amount is not None and _decimal(pay.get("amount")) is not None
                         and Decimal(_decimal(pay["amount"])) == Decimal(paid_amount) > 0)
        orders.append({
            **({"manual_digest": manual_digest} if manual_digest else {}),
            **({"quick_confirmed": True} if quick else {}),
            **({"creator_name": row["creator_name"]} if row.get("creator_name") else {}),
            **({"crm_tax_note": tax_notes[0]} if len(tax_notes) == 1 and cny else {}),
            **({"wms_co_id": str(row["wms_co_id"])} if re.fullmatch(r"[1-9][0-9]{0,17}", str(row.get("wms_co_id"))) else {}),
            **({"lc_id": row["lc_id"]} if isinstance(row.get("lc_id"), str) else {}),
            **service_link(row),
            **({"confirmed_zero_payment": True} if zero_payment else {}),
            **({"has_merge_or_payment": True} if row.get("is_merge") or row.get("pays") else {}),
            **({"replacement_only": True} if replacement_only(row) else {}),
            **split_evidence(row),
            **sales_review(row),
            **({"shop_buyer_id": row["shop_buyer_id"]} if
               re.fullmatch(r"(?:CRM-[0-9]{8}|CRM-Q[0-9]+-V[0-9]+(?:-R[0-9]+)?)", str(row.get("so_id"))) and
               re.fullmatch(r"CRM[0-9]{6,}", str(row.get("shop_buyer_id"))) else {}),
            "order_id": order_id, "online_order_no": row.get("so_id"),
            "shop": row.get("shop_name"), "ordered_at": row.get("order_date"),
            "shop_id": str(row.get("shop_id") or "0"), "labels": row.get("labels"),
            "distributor_id": row.get("drp_co_id_from"), "buyer_id": row.get("buyer_id"),
            # 分销商名字只在订单接口上有（出库单只有 drp_co_id_from 一串编号）。
            # 2026-12-10 主人定的口径：分销商一律按单带出来，不另建客户档案。
            "distributor_name": (str(row.get("drp_from") or "").strip() or None),
            "sales_staff_name": row.get("order_staff_name"),
            "status": row.get("status"), "order_type": row.get("type"),
            "is_split": row.get("is_split") is True,
            # Used only while verifying a complete source lookup. Never stored or returned by CRM.
            "source_payment_id": str(row.get("outer_pay_id") or "").strip() or None,
            "amount": _decimal(row.get("pay_amount")) if cny else None,
            "freight": _decimal(row.get("freight")) if cny else None,
            **{k: _decimal(row.get(k)) if cny else None
               for k in ("free_amount", "shop_free_amount", "platform_free_amount")},
            **({"invalid_payment_fields": True} if any(
                row.get(field) not in (None, "") and _decimal(row[field]) is None
                for field in ("pay_amount", "paid_amount")
            ) else {}),
            "paid_amount": paid_amount,
            "paid_at": _timestamp(row.get("pay_date")) if paid_amount is not None and Decimal(paid_amount) > 0 else None,
            "unsupported_currency": not cny,
            **({"verification_lines": [
                {"sku": i.get("sku_id"), "type": i.get("sku_type"), "qty": _decimal(i.get("qty")),
                 "price": _decimal(i.get("price")), "amount": _decimal(i.get("amount"))}
                for i in row["items"]
            ]} if cny and any(i.get("sku_type") == "no_deliver" for i in row.get("items") or []) else {}),
            **({"is_merge": True} if row.get("is_merge") else {}),
            **({"fulfillment_lines": [
                {"oi_id": item.get("oi_id"), "unit": item.get("unit"),
                 "sku": item.get("sku_id"), "quantity": _decimal(item.get("qty")),
                 "type": item.get("sku_type")}
                for item in row["items"]
            ]} if any(item.get("oi_id") for item in row.get("items") or []) else {}),
            "items": [
                {"sku": item.get("sku_id"), "name": item.get("name"),
                 "quantity": _decimal(item.get("qty")), "price": _decimal(item.get("price")) if cny else None,
                 **({"amount": _decimal(item["amount"])} if cny and item.get("amount") is not None else {}),
                 "bundle": item.get("src_combine_sku_id"), "gift": item.get("is_gift")}
                for item in row.get("items") or []
            ],
        })
    return {"items": orders, "has_next": data["has_next"]}


def with_original_orders(records):
    """Resolve split children only against a unique original in a complete source lookup."""
    originals = {}
    for row in records:
        key = (row.get("shop_id"), row.get("online_order_no"), row.get("source_payment_id"))
        if all(key) and key[0] != "0" and row.get("status") == "Split" and not row.get("is_split"):
            originals.setdefault(key, set()).add(int(row["order_id"]))
    result = []
    for row in records:
        key = (row.get("shop_id"), row.get("online_order_no"), row.get("source_payment_id"))
        parents = originals.get(key, set())
        if row.get("is_split") and len(parents) == 1:
            row = {**row, "original_order_id": next(iter(parents))}
        result.append({**row, "split_checked": True})
    return result


def parse_after_sale_page(result, page):
    data = result.get("data") if isinstance(result.get("data"), dict) else result
    rows = next((data[key] for key in ("datas", "refunds") if isinstance(data.get(key), list)), None)
    if (str(result.get("code")) != "0" or data.get("page_index") != page
            or type(data.get("has_next")) is not bool or not isinstance(rows, list)
            or len(rows) > 100 or (data["has_next"] and not rows)):
        raise ValueError("Invalid after-sale page")
    cases = []
    for row in rows:
        order_id = str(row.get("o_id") or "")
        case_id = str(row.get("as_id") or "")
        if not all(value.isascii() and value.isdecimal() and 0 < int(value) < 2**63
                   for value in (order_id, case_id)):
            continue
        cny = str(row.get("currency") or "").strip().upper() in ("", "CNY", "RMB")
        cases.append({
            "order_id": str(int(order_id)),
            "case_id": str(int(case_id)),
            "type": row.get("type"),
            "status": row.get("status"),
            "platform_status": row.get("shop_status"),
            "goods_status": row.get("good_status"),
            **({"labels": row["labels"]} if row.get("labels") else {}),
            "return_lines": [
                {"sku": str(item.get("sku_id") or "").strip(),
                 "received": _decimal(item.get("r_qty")),
                 "defective": _decimal(item.get("defective_qty")),
                 "bundle": item.get("combine_sku_id")}
                for item in row["items"]
            ] if cny and isinstance(row.get("items"), list) else None,
            **({"unsupported_currency": True} if not cny else {}),
            "refund_amount": _decimal(row.get("refund")) if cny else None,
            "buyer_received_refund": _decimal(row.get("buyer_receive_refund")) if cny else None,
            "modified_at": _timestamp(row.get("modified")),
        })
    return {"items": cases, "has_next": data["has_next"]}


def business_channel(row: dict, offline_shop_ids: set[str]) -> str | None:
    types = {value.strip() for value in str(row.get("order_type") or "").split(",")}
    labels = {value.strip() for value in str(row.get("labels") or "").split(",")}
    if "供销Plus" in types:
        return "供销分销"
    if str(row.get("shop") or "").strip().startswith("线下批发"):
        return "线下批发"
    if row.get("shop_id") in offline_shop_ids or (row.get("shop_id") == "0" and row.get("shop") == "{线下}"):
        return "线下批发"
    if "月结（业务用）" in labels:
        return "业务月结"
    return None


def order_owners_stmt():
    """只有一位可确认业务员的订单才可按个人或部门授权查看。"""
    from app.modules.shipment.model import JstShipment
    from app.modules.shipment.service import VOID_STATUSES

    owner = JstShipment.sales_owner_id
    return (
        select(JstShipment.o_id, func.min(owner).label("owner_id"))
        .where(JstShipment.o_id.is_not(None), JstShipment.status.notin_(VOID_STATUSES), owner.is_not(None))
        .group_by(JstShipment.o_id)
        .having(func.count(distinct(owner)) == 1)
    )


def assigned_orders_stmt(owner_ids: list[int], *, candidates=None):
    stmt = order_owners_stmt()
    if candidates is not None:
        from app.modules.shipment.model import JstShipment

        # 仅限制候选订单号，归属判定仍覆盖该单全部有效批次。
        stmt = stmt.where(JstShipment.o_id.in_(candidates))
    owners = stmt.subquery()
    return select(owners.c.o_id).where(owners.c.owner_id.in_(owner_ids))


def verify_single_orders(client, ids):
    """Reuse the same read-only client for a bounded set of individual checks."""
    if not isinstance(ids, list) or not 1 <= len(ids) <= 10 or any(
            type(k) is not int or not 0 < k < 2**63 for k in ids) or len(set(ids)) != len(ids):
        raise ValueError("Invalid verification batch")
    items = []
    for oid in ids:
        data = client._signed_request("POST", "/open/orders/single/query",
            {"o_id": oid, "page_index": 1, "page_size": 100}, log_to_db=False)
        page = parse_page(data, 1)
        if page["has_next"] or any(int(x["order_id"]) != oid for x in page["items"]):
            raise ValueError("Incomplete single order check")
        items.extend(page["items"])
    return {"items": items, "has_next": False, "checked_ids": ids}


if __name__ == "__main__":
    bridge_root = Path(sys.argv[1]).resolve()
    params = json.loads(sys.argv[2])
    if "supply_browser_o_ids" in params:
        try:
            page = _supply_browser_fetch(params["supply_browser_o_ids"])
        except Exception as exc:
            page = {"items": [], "has_next": False, "error": (str(exc) or "供销网页补查失败")[:300]}
        print(json.dumps(page, ensure_ascii=False, default=str))
        raise SystemExit(0)
    if "order_web_o_ids" in params:
        try:
            page = _order_web_browser_fetch(params["order_web_o_ids"])
        except Exception as exc:
            page = {"items": [], "has_next": False, "error": (str(exc) or "网页订单补查失败")[:300]}
        print(json.dumps(page, ensure_ascii=False, default=str))
        raise SystemExit(0)
    sys.path.insert(0, str(bridge_root))
    os.chdir(bridge_root)
    after_sale = len(sys.argv) > 3 and sys.argv[3] == "--after-sales"
    route = "/open/refund/single/query" if after_sale else "/open/orders/single/query"
    parser = parse_after_sale_page if after_sale else parse_page
    with contextlib.redirect_stdout(io.StringIO()):
        from app.clients.jst_client import JSTClient
        from crm_jst_budget import guard
        client = guard(JSTClient(db=None))
        if not after_sale and "verify_o_ids" in params:
            page = verify_single_orders(client, params["verify_o_ids"])
        else:
            result = client._signed_request("POST", route, params, log_to_db=False)
            page = parser(result, params["page_index"])
    print(json.dumps(page, ensure_ascii=False, default=str))
