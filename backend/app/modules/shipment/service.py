"""出货台账同步与认领服务。

白天按修改时间增量同步。每天一次拉"昨天出库"（date_type=2 按 io_date 窗口），
再按配置回看最近几天的"修改时间"窗口（date_type=0，逐天切窗满足官方≤7天限制），
把事后补录/作废/撤销改回原日。范围过滤：线下批发店 ∪ 供销Plus ∪ 月结标签。

三道关：范围过滤 → 金额关（算不平=异常、缺金额=待核，都不进合计）→
归属关（单上业务员优先；客户靠买家/分销商对照表；认不出进未归属池）。
落账：io_id 唯一防重、原始报文留快照、作废只改状态不删行。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

from app.modules.analytics.performance_snapshot import amounts as snapshot_amounts
from sqlalchemy import String, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import write_audit
from app.core.config import settings
from app.core.data_scope import scoped_owner_ids
from app.core.database import SessionLocal
from app.core.deps import CurrentUser
from app.core.errors import AppError, ErrorCode
from app.modules.customer.model import Customer
from app.modules.customer.visibility import assert_customer_in_scope, customer_scope_clause_from
from app.modules.erp import collection as erp_collection
from app.modules.integration.model import IntegrationLog
from app.modules.shipment.model import (
    AMOUNT_ANOMALY,
    AMOUNT_NO_PRICE,
    AMOUNT_PENDING,
    AMOUNT_VERIFIED,
    ATTR_AUTO,
    ATTR_CLAIMED,
    ATTR_UNATTRIBUTED,
    JstBuyerLink,
    JstDrpLink,
    JstDrpPartner,
    JstSalesLink,
    JstShipment,
    JstShipmentItem,
)
from app.modules.user.model import User
from .reader_exit import BUDGET_ERRORS

logger = logging.getLogger("crm.shipment")

LOCAL = ZoneInfo("Asia/Shanghai")
FORMAT = "%Y-%m-%d %H:%M:%S"
SYSTEM_TYPE = "JST_SHIPMENT"
CURSOR_SHOP = "ALL"
CURSOR_OBJECT = "ledger"
#: 金额核对容差：分位以下不算差异（聚水潭金额最多两位小数）
TOLERANCE = Decimal("0.01")

LEASE_SECONDS = 600


def _now() -> datetime:
    return datetime.now(UTC)


def _dec(value) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None


def _dt(value) -> datetime | None:
    if not value:
        return None
    text = str(value).strip()
    for fmt in (FORMAT, "%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=LOCAL)
        except ValueError:
            continue
    return None


def _text(value) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


# ---------------------------------------------------------------- 范围过滤


def in_scope(row: dict) -> bool:
    """只抄跟业务员有关的单：线下批发店 ∪ 供销Plus ∪ 月结（业务用）标签。"""
    shop_name = _text(row.get("shop_name")) or ""
    prefixes = [p.strip() for p in settings.jst_shipment_offline_prefixes.split(",") if p.strip()]
    if any(shop_name.startswith(p) for p in prefixes):
        return True
    if settings.jst_shipment_drp_keyword in (_text(row.get("order_type")) or ""):
        return True
    if settings.jst_shipment_business_label in (_text(row.get("labels")) or ""):
        return True
    return False


# ---------------------------------------------------------------- 金额关


def _zero_service_order(online_no, due, paid):
    code = str(online_no or "").strip()
    return (code.startswith("S") and code[1:].isascii() and code[1:].isdigit()
            and due == 0 and paid in (None, 0))


def amount_check(row: dict) -> tuple[str, list[str], dict[int, bool | None]]:
    """单价×数量=明细、明细+运费-优惠=总额。供销整单无价=未结算(正常)；缺输入=待核；算不平=异常。"""
    issues: list[str] = []
    line_ok: dict[int, bool | None] = {}
    items = row.get("items") or []
    for position, item in enumerate(items, start=1):
        price, qty, amount = _dec(item.get("sale_price")), _dec(item.get("qty")), _dec(item.get("sale_amount"))
        ioi = item.get("ioi_id")
        if price is None or qty is None or amount is None:
            line_ok[position] = None
            continue
        ok = abs(price * qty - amount) <= TOLERANCE
        line_ok[position] = ok
        if not ok:
            issues.append(
                f"第{position}行 {item.get('sku_id') or ''} 单价×数量≠明细金额"
                f"（{price}×{qty}≠{amount}）"
            )
    pay = _dec(row.get("pay_amount"))
    buyer_paid = _dec(row.get("buyer_paid_amount"))
    # 三口径（2026-12-09 主人拍板）：供销源单整单无价＝未结算，正常业务态，不跑核实。
    # 只认"整单一个价都没有"；只要有任一价（哪怕只缺应付）仍走待核/异常，避免漏掉真问题。
    is_drp = settings.jst_shipment_drp_keyword in (_text(row.get("order_type")) or "")
    has_any_price = pay is not None or buyer_paid is not None or any(
        _dec(item.get("sale_price")) is not None or _dec(item.get("sale_amount")) is not None
        for item in items
    )
    if is_drp and not has_any_price:
        return AMOUNT_NO_PRICE, [], line_ok
    if pay is None and buyer_paid is None:
        issues.append("缺应付/实付金额（供销单常见），待核")
        return AMOUNT_PENDING, issues, line_ok
    if any(ok is False for ok in line_ok.values()):
        return AMOUNT_ANOMALY, issues, line_ok
    amounts = [_dec(item.get("sale_amount")) for item in items]
    if pay is not None and amounts and all(a is not None for a in amounts):
        freight = _dec(row.get("freight")) or Decimal("0")
        free = _dec(row.get("free_amount")) or Decimal("0")
        total = sum(amounts, Decimal("0")) + freight - free
        if abs(total - pay) > TOLERANCE:
            issues.append(f"明细合计+运费-优惠≠应付（{total}≠{pay}）")
            return AMOUNT_ANOMALY, issues, line_ok
        return AMOUNT_VERIFIED, issues, line_ok
    if not items and _zero_service_order(row.get("so_id"), pay, buyer_paid):
        return AMOUNT_VERIFIED, issues, line_ok
    issues.append("明细金额不全，无法核总额，待核")
    return AMOUNT_PENDING, issues, line_ok


# ---------------------------------------------------------------- 归属关


def sales_base_name(raw: str | None) -> str | None:
    """聚水潭人名带花名括号：刘倩倩（倩倩）→ 刘倩倩。两种写法都拿去认亲。"""
    text = _text(raw)
    if not text:
        return None
    for bracket in ("（", "("):
        if bracket in text:
            return text.split(bracket, 1)[0].strip() or text
    return text


def sales_title_label(raw: str | None) -> str | None:
    """取人名括号里的工号/花名：「刘倩倩（主管号）」→「主管号」，没有括号返回 None。

    榜单把同一本名的多个工号并成一行后，用这个标签区分是哪个工号在出货（2026-12-11）。
    """
    text = _text(raw)
    if not text:
        return None
    for bracket, closer in (("（", "）"), ("(", ")")):
        if bracket in text:
            tail = text.split(bracket, 1)[1]
            tail = tail.rsplit(closer, 1)[0] if closer in tail else tail
            return tail.strip() or None
    return None


async def match_sales_user(session: AsyncSession, raw: str | None) -> int | None:
    text = _text(raw)
    if not text:
        return None
    # 字典优先：人工指过或自动认亲登记过的名字，直接按字典归人
    link = (await session.execute(
        select(JstSalesLink).where(JstSalesLink.jst_name == text)
    )).scalars().first()
    if link is not None and link.user_id is not None:
        return link.user_id
    base = sales_base_name(text)
    names = {text} | ({base} if base else set())
    rows = (await session.execute(select(User).where(User.name.in_(names)))).scalars().all()
    if len(rows) == 1:
        await register_sales_link(session, text, rows[0].id, source="auto", operator_id=None)
        return rows[0].id
    # 同名多人或花名册没有：不猜，登记待确认行排队等人指一次
    await register_sales_link(session, text, None, source="auto", operator_id=None)
    return None


async def register_sales_link(
    session: AsyncSession, jst_name: str, user_id: int | None, *, source: str, operator_id: int | None,
) -> JstSalesLink:
    link = (await session.execute(
        select(JstSalesLink).where(JstSalesLink.jst_name == jst_name).with_for_update()
    )).scalars().first()
    if link is None:
        link = JstSalesLink(jst_name=jst_name)
        session.add(link)
    # 人工确认过的映射不被自动认亲改判；自动登记只填空缺
    if link.source == "manual" and source == "auto":
        return link
    if user_id is None and link.user_id is not None:
        return link
    link.user_id = user_id
    link.source = source
    if source == "manual":
        link.confirmed_by = operator_id
        link.confirmed_at = _now()
    await session.flush()
    return link


async def confirm_sales_link(
    session: AsyncSession, *, jst_name: str, user_id: int, operator_id: int,
) -> dict:
    """人工指认：建/改映射 + 回填同名历史单里还空着业务员的行。"""
    owner = await session.get(User, user_id)
    if owner is None:
        raise AppError(ErrorCode.NOT_FOUND, f"业务员 {user_id} 不存在", 404)
    link = await register_sales_link(session, jst_name, user_id, source="manual", operator_id=operator_id)
    rows = (await session.execute(
        select(JstShipment).where(
            JstShipment.sales_staff_name == jst_name, JstShipment.sales_owner_id.is_(None)
        ).with_for_update()
    )).scalars().all()
    for row in rows:
        row.sales_owner_id = user_id
    await write_audit(
        session, operator_id=operator_id, action="sales_link_confirm", business_type="jst_sales_link",
        business_id=link.id, after={"jst_name": jst_name, "user_id": user_id, "backfilled": len(rows)},
    )
    await session.flush()
    return {"id": link.id, "backfilled": len(rows)}


def _without_distributor_key():
    """有分销商编号的供销单不能按终端买家或收件人补挂。"""
    return or_(
        ~func.coalesce(JstShipment.order_type, "").contains(settings.jst_shipment_drp_keyword),
        func.trim(func.coalesce(JstShipment.drp_co_id_from, "")) == "",
    )


def _distributor_key_present():
    return or_(~_without_distributor_key(), func.coalesce(JstShipment.buyer_id, "") == "")


def customer_link_key(row: dict) -> tuple[str, str | None]:
    """单笔归属和列表补全共用同一套买家、分销商选择规则。"""
    drp_key = _text(row.get("drp_co_id_from"))
    buyer_id = _text(row.get("buyer_id"))
    if drp_key and (settings.jst_shipment_drp_keyword in (_text(row.get("order_type")) or "") or not buyer_id):
        return "drp_link", drp_key
    return "buyer_link", buyer_id


async def resolve_customer(session: AsyncSession, row: dict) -> tuple[int | None, str | None]:
    # 分销商按编号对照归档，普通买家沿用人工确认的对照。
    kind, key = customer_link_key(row)
    if kind == "drp_link":
        link = (
            await session.execute(select(JstDrpLink).where(JstDrpLink.drp_co_id == key))
        ).scalars().first()
        if link is not None:
            return link.customer_id, "drp_link"
        return None, None  # 分销商未认领，不能沿用终端买家的客户
    if str(row.get("so_id") or "").startswith("CRM-"):
        from app.modules.quote.jst_order_submit import verified_link

        receipt = await verified_link(session, row.get("so_id"), row.get("shop_id"), row.get("o_id"))
        if receipt:
            return receipt["customer_id"], "quote_order"
    if key:
        # 买家号是聚水潭全局买家档案，跨店同一个（2026-12-11 主人拍板）：只按买家号认。
        link = (
            await session.execute(select(JstBuyerLink).where(JstBuyerLink.buyer_id == key))
        ).scalars().first()
        if link is not None:
            return link.customer_id, "buyer_link"
    return None, None


# ---------------------------------------------------------------- 落账


def _digest(row: dict) -> str:
    raw = json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def upsert_shipment(session: AsyncSession, row: dict, *, now: datetime) -> tuple[JstShipment, str]:
    io_id = row.get("io_id")
    if io_id is None:
        raise AppError(ErrorCode.PARAM_ERROR, "出库单缺少 io_id，无法防重落账", 422)
    existing = (
        await session.execute(select(JstShipment).where(JstShipment.io_id == int(io_id)))
    ).scalars().first()
    row = dict(row)
    created = _dt(row.get("created"))
    if row.get("created") and created is None:
        raise AppError(ErrorCode.PARAM_ERROR, "聚水潭出库单建单时间无效", 422)
    if created is not None:
        row["created"] = created.astimezone(LOCAL).strftime(FORMAT)
    elif existing is not None and (existing.raw or {}).get("created"):
        # Older readers may omit created; never erase a known source creation time.
        row["created"] = existing.raw["created"]
    if "currency" not in row and existing is not None and (existing.raw or {}).get("currency"):
        row["currency"] = existing.raw["currency"]
    if str(row.get("currency") or "").strip().upper() not in ("", "CNY", "RMB"):
        raise AppError(ErrorCode.PARAM_ERROR, "聚水潭出库单仅支持人民币，非人民币单据拒绝同步", 422)
    if existing is not None:
        from .outbound_cost import fill_missing
        row = fill_missing(row, existing.raw)
    row.pop("_web_cost", None)
    if existing and (existing.raw or {}).get("_web_cost"):
        old = dict(existing.raw)
        proof = old.pop("_web_cost")
        if _digest(old) == _digest(row):
            row["_web_cost"] = proof
    digest = _digest(row)
    amount_status, issues, line_ok = amount_check(row)
    if existing is None:
        # shop_id/status 是非空列：先给值再 flush，避免插入瞬间违反约束
        existing = JstShipment(
            io_id=int(io_id), first_seen_at=now, collected_count=0,
            shop_id=_text(row.get("shop_id")) or "",
            status=_text(row.get("status")) or "Confirmed",
        )
        session.add(existing)
        await session.flush()
        outcome = "inserted"
    elif existing.raw_digest == digest:
        existing.last_seen_at = now
        existing.collected_count = (existing.collected_count or 0) + 1
        await session.flush()
        return existing, "duplicate"
    else:
        outcome = "updated"
    existing.o_id = row.get("o_id")
    existing.so_id = _text(row.get("so_id"))
    existing.shop_id = _text(row.get("shop_id")) or ""
    existing.shop_name = _text(row.get("shop_name"))
    existing.io_date = _dt(row.get("io_date"))
    existing.status = _text(row.get("status")) or "Confirmed"
    existing.order_type = _text(row.get("order_type"))
    existing.drp_co_id_from = _text(row.get("drp_co_id_from"))
    existing.labels = _text(row.get("labels"))
    existing.buyer_id = _text(row.get("buyer_id"))
    existing.shop_buyer_id = _text(row.get("shop_buyer_id"))
    existing.receiver_name = _text(row.get("receiver_name"))
    existing.receiver_mobile = _text(row.get("receiver_mobile"))
    existing.pay_amount = _dec(row.get("pay_amount"))
    existing.buyer_paid_amount = _dec(row.get("buyer_paid_amount"))
    existing.freight = _dec(row.get("freight"))
    existing.free_amount = _dec(row.get("free_amount"))
    existing.amount_status = amount_status
    existing.amount_issues = issues or None
    staff_name = _text(row.get("order_staff_name"))
    # 供销单面单常不带业务员（奇门分销平台不回传），按分销商档案的负责业务员兜底；
    # 线下单不兜，避免把档案归属错安到零售单上（2026-12-11 主人口径）。
    if not staff_name and existing.drp_co_id_from and SUPPLY_KEYWORD in (existing.order_type or ""):
        partner_sales = (await session.execute(
            select(JstDrpPartner.salesman).where(
                JstDrpPartner.drp_co_id == existing.drp_co_id_from,
                JstDrpPartner.salesman.is_not(None),
            )
        )).scalars().first()
        if partner_sales:
            staff_name = partner_sales
    existing.sales_staff_name = staff_name
    existing.creator_name = _text(row.get("creator_name"))
    existing.raw = row
    existing.raw_digest = digest
    existing.jst_modified = _dt(row.get("modified"))
    existing.jst_ts = row.get("ts")
    existing.last_seen_at = now
    existing.collected_count = (existing.collected_count or 0) + 1
    # 归属：人工认领过的客户/业务员不被重拉覆盖；其余按单上字段+对照表重算
    if existing.attribution_status != ATTR_CLAIMED:
        customer_id, basis = await resolve_customer(session, row)
        # 已归属的批次不随新建对照改挂。更正客户走人工改挂入口。
        if existing.customer_id is None:
            existing.customer_id = customer_id
            existing.attribution_basis = basis
        # 旧单已分配的业务员不因缺少聚水潭姓名而被回扫清空。
        if existing.sales_owner_id is None or (existing.sales_staff_name or "").strip():
            existing.sales_owner_id = await match_sales_user(session, existing.sales_staff_name)
        # 归属状态只认「有没有客户」（2026-12-11 主人口径）：客户挂上了才算自动归属，
        # 客户空着就保持未归属。业务员认没认出来不影响这一栏——榜单/待认领按
        # sales_owner_id、customer_id 各自分桶，本来就不看这个字段，旧写法把它当业务员标记用
        # 会让「已自动归属」里混进一批没挂客户的单，回填与统计都对不上。
        existing.attribution_status = ATTR_AUTO if existing.customer_id else ATTR_UNATTRIBUTED
    # 明细整单替换（ioi_id 全局唯一，先删后插不会串单）
    await session.execute(
        JstShipmentItem.__table__.delete().where(JstShipmentItem.shipment_id == existing.id)
    )
    for position, item in enumerate(row.get("items") or [], start=1):
        session.add(
            JstShipmentItem(
                shipment_id=existing.id,
                ioi_id=int(item.get("ioi_id") or 0) or -(existing.id * 1000 + position),
                sku_id=_text(item.get("sku_id")),
                name=_text(item.get("name")),
                qty=_dec(item.get("qty")),
                sale_price=_dec(item.get("sale_price")),
                sale_amount=_dec(item.get("sale_amount")),
                base_price=_dec(item.get("sale_base_price")),
                buyer_paid_amount=_dec(item.get("buyer_paid_amount")),
                line_ok=line_ok.get(position),
            )
        )
    await session.flush()
    return existing, outcome


# ---------------------------------------------------------------- 同步主流程


def sync_windows(
    now: datetime, lookback_days: int, io_dates: list[date] | None = None
) -> list[dict]:
    """昨天出库全量 + 最近 N 天修改逐天回看（官方时间窗≤7天，逐天切最稳）。

    `io_dates` 是"人工补拉"专用入口（2026-12-11 主人口径：补数只在后台跑，
    页面不给按钮）：传了日期列表就**只**按这些出库日期各拉一个全量窗口，
    不再跑默认的"昨天 + 7 天修改"窗口，语义干净、不会顺带重扫别的天。
    """
    if io_dates:
        return [
            {
                "label": f"io_date:{day}",
                "modified_begin": f"{day} 00:00:00",
                "modified_end": f"{day} 23:59:59",
                "date_type": 2,
            }
            for day in io_dates
        ]
    local_now = now.astimezone(LOCAL)
    yesterday = local_now.date() - timedelta(days=1)
    windows = [
        {
            "label": f"io_date:{yesterday}",
            "modified_begin": f"{yesterday} 00:00:00",
            "modified_end": f"{yesterday} 23:59:59",
            "date_type": 2,
        }
    ]
    for offset in range(lookback_days):
        day = local_now.date() - timedelta(days=offset)
        windows.append(
            {
                "label": f"modified:{day}",
                "modified_begin": f"{day} 00:00:00",
                "modified_end": f"{day} 23:59:59",
                "date_type": 0,
            }
        )
    return windows


_READ_FAILURES = {
    41: ("本地调用预算已用完", (20, 45)),
    42: ("本地调用排队超时", (3, 10)),
    43: ("接口仍在冷却", (30, 60)),
    44: ("聚水潭限制调用频率", (30, 60)),
    45: ("连接异常或响应超时", (3, 10)),
    46: ("接口暂时不可用", (5, 15)),
    47: ("接口返回格式或分页异常", ()),
    48: ("聚水潭返回业务错误", ()),
}


def _jst_read_failure(stderr: bytes, returncode: int) -> tuple[str, tuple[int, ...]]:
    if returncode in _READ_FAILURES:
        return _READ_FAILURES[returncode]
    if b"subprocess.TimeoutExpired:" in stderr:
        return _READ_FAILURES[45]
    lines = stderr.decode("utf-8", errors="replace").rstrip().splitlines()
    last_line = lines[-1].strip() if lines else ""
    legacy = BUDGET_ERRORS.get(last_line.removeprefix("crm_jst_budget.Busy: "))
    if legacy:
        return _READ_FAILURES[legacy]
    if last_line.partition(":")[0] in {
        "httpx.ReadTimeout", "httpx.ConnectTimeout", "httpx.ConnectError", "httpx.RemoteProtocolError",
    }:
        return "连接异常或响应超时", (3, 10)
    if last_line.startswith("ValueError: Invalid ") or last_line == "ValueError: Outbound record missing items list":
        return "接口返回格式或分页异常", ()
    return "读取程序异常退出", ()


async def _read_jst_json(args: list[str], *, kind: str, location: str, timeout: int) -> dict:
    for attempt in range(3):
        process = await asyncio.create_subprocess_exec(
            settings.jst_product_reader_python, *args,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env={k: v for k, v in os.environ.items() if k in ("PATH", "LANG", "LC_ALL", "TZ")},
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
        except TimeoutError:
            if process.returncode is None:
                process.kill()
            await process.wait()
            reason, delays = "读取超时", (3, 10)
        except BaseException:
            if process.returncode is None:
                process.kill()
            await process.wait()
            raise
        else:
            if process.returncode:
                reason, delays = _jst_read_failure(stderr, process.returncode)
            elif len(stdout) > 8_000_000:
                reason, delays = "单批返回数据过大", ()
            else:
                try:
                    data = json.loads(stdout)
                except (ValueError, UnicodeError):
                    data = None
                if isinstance(data, dict):
                    return data
                reason, delays = "读取结果不是有效数据", ()

        if attempt >= len(delays):
            raise ValueError(f"聚水潭{kind}读取失败（{location}）：{reason}")
        delay = delays[attempt]
        logger.warning("聚水潭%s读取重试 %s 原因=%s 等待=%s秒", kind, location, reason, delay)
        await asyncio.sleep(delay)
    raise AssertionError("JST read retry exhausted")


async def _read_page_default(params: dict) -> dict:
    helper = Path(__file__).with_name("jst_outbound_read.py")
    return await _read_jst_json(
        [str(helper), "--bridge-root", settings.jst_product_bridge_root,
         "--params", json.dumps(params, ensure_ascii=False)],
        kind="出库", location=f"{params.get('label', '按单核查')} 第{params.get('page_index', 1)}页", timeout=60,
    )


def incremental_windows(moment, watermark):
    end = moment.astimezone(LOCAL).replace(microsecond=0)
    start = (datetime.strptime(watermark, FORMAT).replace(tzinfo=LOCAL) - timedelta(minutes=2)
             if watermark else end - timedelta(hours=1))
    if start > end:
        raise ValueError("出库同步时间异常，请核对系统时间")
    while start < end:
        stop = min(end, start + timedelta(days=1))
        yield dict(label="increment", date_type=0, modified_begin=start.strftime(FORMAT),
                   modified_end=stop.strftime(FORMAT))
        start = stop


async def run_sync(
    session: AsyncSession,
    *,
    now: datetime | None = None,
    reader=None,
    lookback_days: int | None = None,
    max_pages: int | None = None,
    operator_id: int | None = None,
    io_dates: list[date] | None = None,
    incremental: bool = False,
) -> dict:
    """跑一轮：租约防并发 → 逐窗逐页拉 → 三道关 → 落账 → 水位推进。

    `io_dates` 传了就只补这些出库日期（后台人工补拉），不跑默认窗口。
    """
    moment = now or _now()
    local = moment.astimezone(LOCAL)
    retry_cost = reader is None and not incremental and local.hour in (0, 1, 3, 4, 5, 7)
    attempted = set()
    reader = reader or _read_page_default
    lookback = lookback_days if lookback_days is not None else settings.jst_shipment_lookback_days
    page_cap = max_pages if max_pages is not None else settings.jst_shipment_max_pages
    cursor = await erp_collection.get_or_create_cursor(
        session, system_type=SYSTEM_TYPE, shop_id=CURSOR_SHOP, object_type=CURSOR_OBJECT
    )
    token = await erp_collection._claim_cursor(session, cursor, now=moment, lease_seconds=LEASE_SECONDS)
    cursor_id = cursor.id
    summary = {
        "windows": 0, "pages": 0, "inserted": 0, "updated": 0, "duplicates": 0,
        "out_of_scope": 0, "operator_id": operator_id,
    }
    try:
        windows = (incremental_windows(moment, cursor.watermark) if incremental
                   else sync_windows(moment, lookback, io_dates))
        for window in windows:
            summary["windows"] += 1
            page = 1
            while page <= page_cap:
                data = await reader({**window, "page_index": page})
                if data.get("page") != page or type(data.get("has_next")) is not bool:
                    raise ValueError(f"出库分页返回不完整（{window['label']} 第{page}页），本轮不推进水位")
                records = data.get("records") or []
                included = [row for row in records if in_scope(row)]
                summary["out_of_scope"] += len(records) - len(included)
                if retry_cost:
                    from .outbound_cost import retry_missing, fee_codes
                    included = await retry_missing(included, reader, attempted, await fee_codes(session),
                                                   before=local.date())
                cursor = await erp_collection._lock_owned_cursor(
                    session, cursor_id, token, lease_seconds=LEASE_SECONDS
                )
                for row in included:
                    _, outcome = await upsert_shipment(session, row, now=moment)
                    summary[{"inserted": "inserted", "updated": "updated", "duplicate": "duplicates"}[outcome]] += 1
                summary["pages"] += 1
                await session.commit()
                if not data.get("has_next"):
                    break
                page += 1
        cursor = await erp_collection._lock_owned_cursor(session, cursor_id, token, lease_seconds=LEASE_SECONDS)
        cursor.status = erp_collection.CURSOR_IDLE
        cursor.last_error = None
        cursor.last_finished_at = moment
        cursor.lease_expires_at = None
        # A manual historical backfill must not skip an incremental window.
        if not io_dates and (incremental or not cursor.watermark):
            cursor.watermark = moment.astimezone(LOCAL).strftime(FORMAT)
        cursor.records_collected = (cursor.records_collected or 0) + summary["inserted"] + summary["updated"]
        session.add(IntegrationLog(
            integration_type="jst_shipment", provider="jushuitan", direction="inbound",
            business_type="shipment_ledger_sync", status="success",
            request_data={"incremental": incremental, "lookback_days": lookback, "io_dates": [str(d) for d in io_dates] if io_dates else None},
            response_data=summary,
        ))
        await session.commit()
        summary["status"] = "idle"
        summary["message"] = (
            f"出货台账同步完成：{summary['windows']} 个窗口 {summary['pages']} 页，"
            f"新增 {summary['inserted']}、更新 {summary['updated']}、重复 {summary['duplicates']}、"
            f"范围外跳过 {summary['out_of_scope']}"
        )
        return summary
    except Exception as error:  # noqa: BLE001 —— 失败要落盘留痕再抛
        await session.rollback()
        cursor = (await session.execute(
            select(erp_collection.ExternalSyncWatermark).where(
                erp_collection.ExternalSyncWatermark.id == cursor_id
            )
        )).scalars().first()
        if cursor is not None and cursor.last_batch_id == token:
            cursor.status = erp_collection.CURSOR_FAILED
            cursor.last_error = f"{type(error).__name__}: {error}"[:2000]
            cursor.last_finished_at = _now()
            cursor.lease_expires_at = None
        session.add(IntegrationLog(
            integration_type="jst_shipment", provider="jushuitan", direction="inbound",
            business_type="shipment_ledger_sync", status="failed",
            response_data=summary, error_message=f"{type(error).__name__}: {error}"[:2000],
        ))
        await session.commit()
        raise


async def send_sync_failure_alert(error: BaseException, *, stage: str = "出货台账同步") -> int:
    """同步失败时给管理员发告警（站内信 + 企微），2026-12-11 主人口径。

    - 只发给 admin 角色：主人明确"失败通知发给管理员就行"。
    - 独立会话：调度任务此时自己的会话可能已回滚，不能共用。
    - 这里任何异常都只记日志，绝不让"发通知失败"把调度器带崩。
    """
    from app.modules.notification.presentation import sync_failure_message
    from app.modules.notification.service import dispatch_pending, notify_roles

    today = _now().astimezone(LOCAL).date()
    try:
        async with SessionLocal() as session:
            sent = await notify_roles(
                session,
                role_codes=["admin"],
                type_="system_alert",
                title=f"{stage}失败（{today}）",
                content=sync_failure_message(stage),
                business_type="jst_shipment",
            )
            await session.commit()
            # 企微投递放在提交之后；函数内部另开会话，异常自己吞，这里再兜一层
            await dispatch_pending(session)
        return sent
    except Exception:  # noqa: BLE001
        logger.exception("同步失败告警发送失败")
        return 0


async def run_incremental_job() -> None:
    from app.core.errors import AppError, ErrorCode
    try:
        async with SessionLocal() as session:
            await run_sync(session, incremental=True)
    except AppError as exc:
        if exc.code != ErrorCode.DUPLICATE:
            raise
        logger.info("出库已有任务运行，下次从上次成功位置继续")


async def run_sync_job() -> None:
    """调度器入口：自己开会话，失败记日志 + 发管理员告警，不炸调度器。"""
    try:
        async with SessionLocal() as session:
            result = await run_sync(session)
        logger.info("%s", result.get("message"))
    except Exception as error:  # noqa: BLE001
        logger.exception("出货台账定时同步失败")
        await send_sync_failure_alert(error)


# ---------------------------------------------------------------- 分销商档案


async def _read_all_drp_partners() -> list[dict]:
    """限速后分批读取，避免一次连接超过转发服务的超时限制。"""
    items = []
    page = 1
    while page <= 200:
        result = await _read_drp_batch(page)
        chunk = result.get("items")
        if not isinstance(chunk, list) or "next_page" not in result:
            raise ValueError("聚水潭分销商档案分页不完整")
        items.extend(chunk)
        if result["next_page"] is None:
            return items
        if result["next_page"] != page + 10 or not chunk:
            raise ValueError("聚水潭分销商档案分页异常")
        page += 10
    raise ValueError("聚水潭分销商档案超出分页上限")


async def _read_drp_batch(page: int) -> dict:
    helper = Path(__file__).resolve().parents[1] / "order" / "jst_drp_read.py"
    return await _read_jst_json(
        [str(helper), settings.jst_product_bridge_root,
         json.dumps({"all_pages": True, "page_index": page, "batch_pages": 10}, ensure_ascii=False)],
        kind="分销商档案", location=f"从第{page}页开始的批次", timeout=180,
    )


async def sync_drp_partners(session: AsyncSession, *, reader=None, include_history: bool = True) -> dict:
    """同步分销商档案，按编号建公海客户并归档未关联出库。

    为什么单独同步：奇门分销单（淘宝/拼多多）在订单接口是盲区，出库单上只有
    drp_co_id_from 一串编号，名字和负责业务员只能从「我的分销商」档案取。
    这里按 drp_co_id 幂等 upsert，档案里没有的人不删（历史单仍要显示名字）。
    """
    items = await (reader or _read_all_drp_partners)()
    from .drp_archive import archive_partners

    inserted = updated = skipped = 0
    partners = {}
    for item in items:
        drp_id = _text(item.get("drp_co_id"))
        if not drp_id or drp_id == "0":
            skipped += 1
            continue
        partners.setdefault(drp_id, []).append(item)
    existing = {p.drp_co_id: p for p in (await session.execute(
        select(JstDrpPartner).where(JstDrpPartner.drp_co_id.in_(partners))
        .order_by(JstDrpPartner.drp_co_id).with_for_update()
    )).scalars()}
    eligible = set()
    for drp_id, records in partners.items():
        names = {_text(r.get("name")) for r in records} - {None, ""}
        if len(names) > 1:
            skipped += len(records)
            continue
        item = records[-1]
        skipped += len(records) - 1
        row = existing.get(drp_id)
        if row is None:
            row = JstDrpPartner(drp_co_id=drp_id)
            session.add(row)
            inserted += 1
        else:
            updated += 1
        eligible.add(drp_id)
        row.name = next(iter(names), row.name)
        row.salesman = _text(item.get("salesman")) or row.salesman
        row.status = _text(item.get("status"))
        row.modified = _dt(item.get("modified"))
    archive = await archive_partners(session, partner_ids=eligible, include_history=include_history)
    session.add(IntegrationLog(
        integration_type="jst_drp_partner", provider="jushuitan", direction="inbound",
        business_type="drp_partner_sync", status="success",
        response_data={"archive": archive, "fetched": len(items), "inserted": inserted, "updated": updated, "skipped": skipped},
    ))
    await session.commit()
    return {"fetched": len(items), "inserted": inserted, "updated": updated, "skipped": skipped}


async def run_drp_sync_job() -> None:
    """调度器入口：自己开会话，失败发管理员告警，不炸调度器。"""
    try:
        async with SessionLocal() as session:
            result = await sync_drp_partners(session)
        logger.info("分销商档案同步：%s", result)
    except Exception as error:  # noqa: BLE001
        logger.exception("分销商档案定时同步失败")
        await send_sync_failure_alert(error, stage="分销商档案同步")


# ---------------------------------------------------------------- 认领与对照


async def customer_claim_plan(session, ids: list[int], *, lock=False):
    """按全局买家或分销商去重，预览与确认使用相同范围。"""
    ids = sorted(set(ids))
    stmt = select(JstShipment).where(JstShipment.id.in_(ids)).order_by(JstShipment.id)
    rows = (await session.execute(stmt.with_for_update() if lock else stmt)).scalars().all()
    if len(rows) != len(ids) or any(r.customer_id is not None or r.status in BOARD_VOID_STATUSES for r in rows):
        raise AppError(ErrorCode.VERSION_CONFLICT, "所选出库记录已变更，请刷新列表重新选择", 409)
    buyers, distributors, keys = set(), set(), []
    for r in rows:
        if r.drp_co_id_from and (settings.jst_shipment_drp_keyword in (r.order_type or "") or not r.buyer_id):
            distributors.add(r.drp_co_id_from)
            keys.append(("drp", r.drp_co_id_from))
        elif r.buyer_id:
            buyers.add(r.buyer_id)
            keys.append(("buyer", r.buyer_id))
        else:
            keys.append(None)
    stmt = select(JstShipment.id).where(
        JstShipment.id.notin_(ids), JstShipment.customer_id.is_(None),
        JstShipment.status.notin_(BOARD_VOID_STATUSES),
        or_(
            _without_distributor_key() & JstShipment.buyer_id.in_(buyers),
            _distributor_key_present() & JstShipment.drp_co_id_from.in_(distributors),
        ),
    ).order_by(JstShipment.id)
    history = (await session.execute(stmt.with_for_update() if lock else stmt)).scalars().all()
    return {
        "selected": len(ids), "history": len(history), "unkeyed": keys.count(None),
        "buyers": len(buyers), "distributors": len(distributors),
        "version": _digest({"ids": ids, "keys": keys, "history": history}),
    }, history


async def confirm_customer_claim(session, body, operator_id):
    plan, history = await customer_claim_plan(session, body.ids, lock=True)
    if plan["version"] != body.version:
        raise AppError(ErrorCode.VERSION_CONFLICT, "关联范围已变化，请重新核对数量", 409)
    count = 0
    for sid in sorted(set(body.ids)):
        result = await claim_shipment(
            session, shipment_id=sid, customer_id=body.customer_id, operator_id=operator_id,
            sales_owner_id=body.sales_owner_id, preserve_sales_owner=True,
            backfill_ids=history,
        )
        count += result["backfilled"]
    if count != len(history):
        raise AppError(ErrorCode.VERSION_CONFLICT, "关联范围已变化，请重新核对数量", 409)
    return {"done": plan["selected"], "backfilled": count}


async def claim_shipment(
    session: AsyncSession,
    *,
    shipment_id: int,
    customer_id: int | None,
    sales_owner_id: int | None,
    operator_id: int,
    now: datetime | None = None,
    preserve_sales_owner: bool = False,
    queue_user: CurrentUser | None = None,
    queue_kind: str | None = None,
    backfill_ids: list[int] | None = None,
) -> dict:
    """人工认领：挂客户 + 定业务员 + 建对照 + 回填同买家历史未归属单。

    backfill_ids（2026-12-11 主人要求可控）：
    - None：按买家/分销商全量回填（老调用方与订单中心）；
    - []：不回填；
    - [id...]：只回填勾中的这几张，没勾的不动。
    """
    moment = now or _now()
    row = (await session.execute(
        select(JstShipment).where(JstShipment.id == shipment_id).with_for_update()
    )).scalars().first()
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, f"出货记录 {shipment_id} 不存在", 404)
    if row.status in BOARD_VOID_STATUSES:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "已作废的出库记录不能认领", 422)
    if queue_kind != "owner" and row.customer_id is not None:
        raise AppError(ErrorCode.VERSION_CONFLICT, "该出库记录已有客户，请刷新列表", 409)
    if queue_user is not None:
        owner_ids = await scoped_owner_ids(session, queue_user)
        if row.sales_owner_id is not None and owner_ids is not None and row.sales_owner_id not in owner_ids:
            raise AppError(ErrorCode.DATA_SCOPE_DENIED, "这张出库单不在你的数据范围内", 403)
        if row.status in (*VOID_STATUSES, "SentCancelled"):
            raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "这张出库单当前不能认领", 422)
        if (queue_kind == "customer" and row.customer_id is not None
                or queue_kind == "owner" and row.sales_owner_id is not None):
            raise AppError(ErrorCode.VERSION_CONFLICT, "这张出库单已认领，请刷新清单", 409)
        if queue_kind == "owner":
            # 比本名，不比全名：聚水潭写「张晟源（阿福）」，账号叫「张晟源」，
            # 严格相等会把本人挡在门外（2026-12-11）。两边都先去掉花名括号。
            source_name = sales_base_name(row.sales_staff_name)
            if source_name and source_name != sales_base_name(queue_user.name):
                raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "聚水潭已记录业务员，请先核对业务员映射", 422)
            # 2026-12-11 主人口径：管理员可以帮别人指定归属；没有分配权限的只能认领给自己
            owner_target = sales_owner_id if sales_owner_id is not None else queue_user.id
            if owner_target != queue_user.id and not queue_user.has("customer:assign"):
                raise AppError(ErrorCode.FORBIDDEN, "没有指派给其他业务员的权限", 403)
            if row.customer_id is not None:
                row.sales_owner_id = owner_target
                # 客户已匹配，保留其匹配依据。标记人工认领，避免重拉时清空业务员。
                row.attribution_status = ATTR_CLAIMED
                row.claimed_by = operator_id
                row.claimed_at = moment
                await write_audit(
                    session, operator_id=queue_user.id, action="shipment_claim", business_type="jst_shipment",
                    business_id=row.id, after={"customer_id": row.customer_id, "sales_owner_id": row.sales_owner_id},
                )
                await session.flush()
                return {"shipment": serialize_shipment(row), "backfilled": 0}
            preserve_sales_owner = False
            sales_owner_id = owner_target
    customer = await session.get(Customer, customer_id) if customer_id is not None else None
    if customer is None or customer.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "请选择有效的客户档案", 404)
    if queue_user is not None:
        if not queue_user.has("customer:view"):
            raise AppError(ErrorCode.FORBIDDEN, "没有查看客户的权限", 403)
        await assert_customer_in_scope(session, queue_user, customer)
    existing_sales_owner = row.sales_owner_id is not None or bool((row.sales_staff_name or "").strip())
    if sales_owner_id is not None and not (preserve_sales_owner and existing_sales_owner):
        owner = await session.get(User, sales_owner_id)
        if owner is None:
            raise AppError(ErrorCode.NOT_FOUND, f"业务员 {sales_owner_id} 不存在", 404)
        row.sales_owner_id = sales_owner_id
    row.customer_id = customer_id
    row.attribution_status = ATTR_CLAIMED
    row.attribution_basis = "claim"
    row.claimed_by = operator_id
    row.claimed_at = moment
    # 建对照：以后这个买家/分销商的单自动挂。
    # 2026-12-11 主人口径（供销按分销商认）：供销单的货款是分销商付给我们的，客户就是分销商，
    # 所以供销单先按 drp_co_id_from 建对照——一家分销商认一次，名下所有单一起回填；
    # 没有分销商编号才退回按买家号。线下批发等非供销单仍按买家号（终端买家就是客户本人）。
    backfill_key: tuple[str, str] | None = None
    drp_key = (row.drp_co_id_from or "").strip()
    if settings.jst_shipment_drp_keyword in (row.order_type or "") and drp_key:
        link = (await session.execute(
            select(JstDrpLink).where(JstDrpLink.drp_co_id == drp_key).with_for_update()
        )).scalars().first()
        if link is None:
            link = JstDrpLink(drp_co_id=drp_key)
            session.add(link)
        if link.customer_id not in (None, customer_id):
            raise AppError(ErrorCode.VERSION_CONFLICT, "这家分销商已有客户对照，请先核对客户档案", 409)
        link.customer_id = customer_id
        # 对照表带上分销商名字，界面上不再只有一串编号（字典同步后才查得到）
        if not (link.drp_name or "").strip():
            partner_name = (await session.execute(
                select(JstDrpPartner.name).where(JstDrpPartner.drp_co_id == drp_key)
            )).scalars().first()
            if partner_name:
                link.drp_name = partner_name
        link.confirmed_by = operator_id
        link.confirmed_at = moment
        backfill_key = ("drp", drp_key)
    elif row.buyer_id:
        # 只按买家号，跨店共用一条对照；shop_id 只记首次确认来源，不参与匹配。
        link = (await session.execute(
            select(JstBuyerLink).where(JstBuyerLink.buyer_id == row.buyer_id).with_for_update()
        )).scalars().first()
        if link is None:
            link = JstBuyerLink(shop_id=row.shop_id, buyer_id=row.buyer_id)
            session.add(link)
        if link.customer_id not in (None, customer_id):
            raise AppError(ErrorCode.VERSION_CONFLICT, "这位买家已有客户对照，请先核对客户档案", 409)
        link.customer_id = customer_id
        link.buyer_name = row.shop_buyer_id or row.receiver_name
        link.confirmed_by = operator_id
        link.confirmed_at = moment
        backfill_key = ("buyer", row.buyer_id)
    elif row.drp_co_id_from:
        # 兜底：没有买家号的分销商单也按分销商建对照
        link = (await session.execute(
            select(JstDrpLink).where(JstDrpLink.drp_co_id == row.drp_co_id_from).with_for_update()
        )).scalars().first()
        if link is None:
            link = JstDrpLink(drp_co_id=row.drp_co_id_from)
            session.add(link)
        if link.customer_id not in (None, customer_id):
            raise AppError(ErrorCode.VERSION_CONFLICT, "这家分销商已有客户对照，请先核对客户档案", 409)
        link.customer_id = customer_id
        link.confirmed_by = operator_id
        link.confirmed_at = moment
        backfill_key = ("drp", row.drp_co_id_from)
    await session.flush()
    backfilled = 0
    seen = {row.id}
    if backfill_key is not None:
        kind, key = backfill_key
        stmt = select(JstShipment).where(
            # 回填范围按「客户还空着」算，不只按「状态=未归属」：
            # 有业务员、但客户空着的单会被 upsert 标成自动归属，只认未归属会漏掉它们，
            # 分销商认一次就清不干净（2026-12-11）。
            JstShipment.customer_id.is_(None), JstShipment.id != row.id,
            # 作废单不算数：不拿被撤的旧单去给同买家历史单挂客户（2026-12-10）
            JstShipment.status.notin_(BOARD_VOID_STATUSES),
        )
        if queue_user is not None:
            stmt = stmt.where(JstShipment.customer_id.is_(None), JstShipment.status != "SentCancelled").with_for_update()
        if kind == "buyer":
            stmt = stmt.where(JstShipment.buyer_id == key, _without_distributor_key())
        else:
            stmt = stmt.where(JstShipment.drp_co_id_from == key, _distributor_key_present())
        if backfill_ids is not None:
            # 勾选范围：空列表＝一张都不回填（in_([]) 生成恒假条件），避免"点一张挂一片"。
            stmt = stmt.where(JstShipment.id.in_(backfill_ids))
        for other in (await session.execute(stmt.with_for_update())).scalars().all():
            if other.id in seen:
                continue
            seen.add(other.id)
            other.customer_id = customer_id
            other.attribution_status = ATTR_AUTO
            other.attribution_basis = "buyer_link" if kind == "buyer" else "drp_link"
            backfilled += 1
    # 同电话的相关单不再自动挂：由业务员在认领弹窗里勾选后逐单认领（2026-12-10 主人口径）。
    await write_audit(
        session, operator_id=operator_id, action="shipment_claim", business_type="jst_shipment",
        business_id=row.id, after={"customer_id": customer_id, "sales_owner_id": row.sales_owner_id,
                                  "backfilled": backfilled},
    )
    await session.flush()
    return {"shipment": serialize_shipment(row), "backfilled": backfilled}


async def rebind_customer(
    session: AsyncSession, *, shipment_id: int, customer_id: int | None, user: CurrentUser,
) -> dict:
    """人工改挂/取消客户归属（2026-12-11 主人口径：挂错了要能改回来）。

    只动这一张单和它自己的买家/分销商对照；不批量回填历史单，避免误伤别人的归属。
    """
    row = (await session.execute(
        select(JstShipment).where(JstShipment.id == shipment_id).with_for_update()
    )).scalars().first()
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "出货记录不存在", 404)
    if row.status in (*VOID_STATUSES, "SentCancelled"):
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "作废单不能改客户归属", 422)
    if row.sales_owner_id is not None:
        owner_ids = await scoped_owner_ids(session, user)
        if owner_ids is not None and row.sales_owner_id not in owner_ids:
            raise AppError(ErrorCode.DATA_SCOPE_DENIED, "这张出库单不在你的数据范围内", 403)
    old_customer_id = row.customer_id
    old_name = None
    if old_customer_id is not None:
        old = await session.get(Customer, old_customer_id)
        old_name = old.name if old else None
    new_name = None
    if customer_id is None:
        row.customer_id = None
        row.attribution_status = ATTR_UNATTRIBUTED
        row.attribution_basis = None
        row.claimed_by = None
        row.claimed_at = None
    else:
        customer = await session.get(Customer, customer_id)
        if customer is None or customer.deleted_at is not None:
            raise AppError(ErrorCode.NOT_FOUND, "请选择有效的客户档案", 404)
        await assert_customer_in_scope(session, user, customer)
        row.customer_id = customer_id
        row.attribution_status = ATTR_CLAIMED
        row.attribution_basis = "manual"
        row.claimed_by = user.id
        row.claimed_at = _now()
        new_name = customer.name
        # 买家/分销商对照跟着改：只改「当前正指向旧客户」的那条，别动别人的。
        # 顺序必须和 claim_shipment 一致：供销单先认分销商对照（2026-12-12 修）。
        # 供销单几乎都带 buyer_id，原来先看买家号会去改一条根本不存在的买家对照，
        # 分销商对照仍指着老客户，下次同步又把这单挂回旧客户，等于改挂/取消都白做。
        drp_key = (row.drp_co_id_from or "").strip()
        if settings.jst_shipment_drp_keyword in (row.order_type or "") and drp_key:
            link = (await session.execute(
                select(JstDrpLink).where(JstDrpLink.drp_co_id == drp_key).with_for_update()
            )).scalars().first()
            if link is not None and link.customer_id == old_customer_id:
                link.customer_id = customer_id
                link.confirmed_by = user.id
                link.confirmed_at = _now()
        elif row.buyer_id:
            link = (await session.execute(
                select(JstBuyerLink).where(JstBuyerLink.buyer_id == row.buyer_id).with_for_update()
            )).scalars().first()
            if link is not None and link.customer_id == old_customer_id:
                link.customer_id = customer_id
                link.confirmed_by = user.id
                link.confirmed_at = _now()
        elif drp_key:
            link = (await session.execute(
                select(JstDrpLink).where(JstDrpLink.drp_co_id == drp_key).with_for_update()
            )).scalars().first()
            if link is not None and link.customer_id == old_customer_id:
                link.customer_id = customer_id
                link.confirmed_by = user.id
                link.confirmed_at = _now()
    await write_audit(
        session, operator_id=user.id, action="shipment_rebind_customer", business_type="jst_shipment",
        business_id=row.id,
        before={"customer_id": old_customer_id, "customer_name": old_name},
        after={"customer_id": customer_id, "customer_name": new_name},
    )
    await session.flush()
    return serialize_shipment(row, customer_name=new_name)


async def related_unattributed(session: AsyncSession, *, shipment_id: int,
                               day_start: datetime | None = None,
                               supply_only: bool | None = None,
                               kind: str | None = None, by_created: bool = False) -> dict:
    """认领弹窗候选：供销单优先「同一家分销商」，其余「同店 + 同买家号」，
    没有买家号时回退「同店 + 同收件人 + 同电话」。

    只列候选，绝不自动挂客户或写业务员；勾哪些由业务员自己定。
    kind 决定「未归属」指哪一栏：customer（默认）＝客户还没挂，owner＝业务员还没定。
    2026-12-11 主人口径：按手机号会把跨买家的单带进来（94 张那批同电话全库 2560 张、跨 3 个
    买家号，接口还限 500 张），按买家号才精准。
    同买家历史上没清的单可能上千张（木棉这个买家就有 1309 张），所以带上当前清单的
    日期和渠道边界，只列这一批，避免把别的日子的单一起挂在这次认领上。
    """
    row = await session.get(JstShipment, shipment_id)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "出货记录不存在", 404)
    mobile = (row.receiver_mobile or "").strip()
    name = (row.receiver_name or "").strip()
    scope = ""
    # 业务员是否为空这一条挪到下面按分支加：供销单按「客户还空着」判断（2026-12-12）。
    stmt = select(JstShipment).where(
        JstShipment.id != row.id,
        JstShipment.status.notin_((*VOID_STATUSES, "SentCancelled")),
    )
    # 「业务员空、聚水潭也没写名字」是公共认领池（线下的无主单）的口径；
    # 认客户入口要的是「客户还空着」，否则有业务员、客户空的单永远进不了候选（2026-12-12）。
    blank = ((JstShipment.sales_owner_id.is_(None),
              func.coalesce(func.trim(JstShipment.sales_staff_name), "") == "")
             if kind == "owner" else (JstShipment.customer_id.is_(None),))
    if day_start is not None:
        if by_created:
            stmt = stmt.where(*_board_date_filters(day_start, day_start + timedelta(days=1)))
        else:
            stmt = stmt.where(JstShipment.io_date >= day_start,
                              JstShipment.io_date < day_start + timedelta(days=1))
    if supply_only is True:
        stmt = stmt.where(func.coalesce(JstShipment.order_type, "").ilike(f"%{SUPPLY_KEYWORD}%"))
    elif supply_only is False:
        stmt = stmt.where(~func.coalesce(JstShipment.order_type, "").ilike(f"%{SUPPLY_KEYWORD}%"))
    drp_key = (row.drp_co_id_from or "").strip()
    if settings.jst_shipment_drp_keyword in (row.order_type or "") and drp_key:
        # 2026-12-11 主人口径：供销单按分销商成批认领，不限店铺——一家分销商可能挂在多个供货店铺下。
        # 2026-12-12 修正：判「客户还空着」，不再判「业务员空」。这批供销单聚水潭几乎都写了业务员
        # （12-10 的 274 张、12-11 的 273 张全部有），按业务员空筛候选恒为空，前端拿不到可勾选的单，
        # backfill_ids 就是空数组，回收时一张都不回填，批量认领形同虚设。
        scope = "drp"
        stmt = stmt.where(JstShipment.drp_co_id_from == drp_key, JstShipment.customer_id.is_(None))
    elif row.shop_id and row.buyer_id:
        scope = "buyer"
        stmt = stmt.where(*blank, JstShipment.shop_id == row.shop_id,
                          JstShipment.buyer_id == row.buyer_id)
    elif row.shop_id and len(mobile) == 11 and mobile.isdigit() and name:
        scope = "receiver"
        stmt = stmt.where(
            *blank,
            JstShipment.shop_id == row.shop_id,
            JstShipment.receiver_mobile == mobile,
            JstShipment.receiver_name == name,
        )
    if scope in ("buyer", "receiver") and kind != "owner":
        stmt = stmt.where(_without_distributor_key())
    items: list[dict] = []
    if scope:
        for other in (await session.execute(
            stmt.order_by(JstShipment.io_date, JstShipment.id).limit(500)
        )).scalars().all():
            items.append({
                "shipment_id": other.id,
                "io_id": other.io_id,
                "io_date": other.io_date.isoformat() if other.io_date else None,
                "shop_name": other.shop_name,
                "receiver_name": other.receiver_name,
                "receiver_mobile": other.receiver_mobile,
                # 供销单收件人常为空，候选行只写“收件人未知”79 条分不清，退到买家尾号（2026-12-12）
                "buyer_id": other.buyer_id,
                # 勾选时判断「这张单值不值得一起挂」：给应付金额和单据状态，
                # 光看单号 + 店名（同买家全是同一家店）看不出任何区别。
                "pay_amount": str(other.pay_amount) if other.pay_amount is not None else None,
                "status": other.status,
            })
    return {"items": items, "total": len(items), "scope": scope}


async def _backfill_link(session: AsyncSession, *, kind: str, key: str,
                         shop_id: str | None, customer_id: int) -> int:
    """对照表确认后回填同键历史未归属单（认领过的不动）。2026-12-09 真实验收抓到缺口。"""
    # 口径同 claim_shipment 的回填：按「客户空着」而不是「状态=未归属」，
    # 否则带业务员的单（状态已被标成自动归属）永远补不上客户。
    stmt = select(JstShipment).where(
        JstShipment.customer_id.is_(None),
        JstShipment.status.notin_(BOARD_VOID_STATUSES),
    )
    if kind == "buyer":
        stmt = stmt.where(JstShipment.buyer_id == key, _without_distributor_key())
    else:
        stmt = stmt.where(JstShipment.drp_co_id_from == key, _distributor_key_present())
    n = 0
    for other in (await session.execute(stmt.with_for_update())).scalars().all():
        other.customer_id = customer_id
        other.attribution_status = ATTR_AUTO
        other.attribution_basis = "buyer_link" if kind == "buyer" else "drp_link"
        n += 1
    return n


async def upsert_buyer_link(session: AsyncSession, *, shop_id: str, buyer_id: str,
                            customer_id: int, buyer_name: str | None, operator_id: int) -> JstBuyerLink:
    customer = await session.get(Customer, customer_id)
    if customer is None or customer.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, f"客户 {customer_id} 不存在", 404)
    link = (await session.execute(
        select(JstBuyerLink).where(JstBuyerLink.buyer_id == buyer_id)
    )).scalars().first()
    if link is None:
        link = JstBuyerLink(shop_id=shop_id, buyer_id=buyer_id)
        session.add(link)
    link.customer_id = customer_id
    link.buyer_name = buyer_name or link.buyer_name
    link.confirmed_by = operator_id
    link.confirmed_at = _now()
    await session.flush()
    await _backfill_link(session, kind="buyer", key=buyer_id, shop_id=shop_id, customer_id=customer_id)
    return link


async def upsert_drp_link(session: AsyncSession, *, drp_co_id: str, customer_id: int,
                          drp_name: str | None, operator_id: int) -> JstDrpLink:
    customer = await session.get(Customer, customer_id)
    if customer is None or customer.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, f"客户 {customer_id} 不存在", 404)
    link = (await session.execute(
        select(JstDrpLink).where(JstDrpLink.drp_co_id == drp_co_id)
    )).scalars().first()
    if link is None:
        link = JstDrpLink(drp_co_id=drp_co_id)
        session.add(link)
    link.customer_id = customer_id
    link.drp_name = drp_name or link.drp_name
    link.confirmed_by = operator_id
    link.confirmed_at = _now()
    await session.flush()
    await _backfill_link(session, kind="drp", key=drp_co_id, shop_id=None, customer_id=customer_id)
    return link


# ---------------------------------------------------------------- 查询出口


def _qty_text(value) -> str:
    """数量去掉无意义的尾零：12.000 → 12，2.500 → 2.5。"""
    qty = _dec(value)
    if qty is None:
        return "?"
    return format(qty.normalize(), "f")


async def add_item_previews(session: AsyncSession, rows: list[dict]) -> None:
    """按当前页摘要的商品编码批量取图，只返回摘要文案与图片。"""
    from app.modules.product.model import Sku

    codes = {line["sku_id"] for row in rows for line in (row.get("items") or [])[:3]
             if line.get("sku_id")}
    if not codes:
        return
    images = dict((await session.execute(
        select(Sku.sku_code, Sku.source_image_url).where(Sku.sku_code.in_(codes), Sku.deleted_at.is_(None))
    )).all())
    for row in rows:
        lines = row.get("items") or []
        row["item_previews"] = [
            {"label": items_brief([line]), "image": images.get(line.get("sku_id"))}
            for line in lines[:3]
        ]
        if len(lines) > 3:
            row["item_previews"][-1]["label"] += f" 等{len(lines)}项"


def items_brief(items: list[dict], limit: int = 3) -> str | None:
    """明细摘要：「白色T恤×2、黑裤×1 等5项」，给列表一格看得下，全文放 tooltip。"""
    if not items:
        return None
    parts = []
    for item in items[:limit]:
        name = (_text(item.get("name")) or _text(item.get("sku_id")) or "未命名").strip()
        parts.append(f"{name}×{_qty_text(item.get('qty'))}")
    text = "、".join(parts)
    if len(items) > limit:
        text = f"{text} 等{len(items)}项"
    return text


async def shipment_items_map(session: AsyncSession, shipment_ids: list[int]) -> dict[int, list[dict]]:
    """一次取回一批单的明细，列表页逐单补「发了什么」，避免 N+1 查询。"""
    if not shipment_ids:
        return {}
    rows = (await session.execute(
        select(JstShipmentItem).where(JstShipmentItem.shipment_id.in_(shipment_ids))
        .order_by(JstShipmentItem.shipment_id, JstShipmentItem.id)
    )).scalars().all()
    out: dict[int, list[dict]] = {}
    for item in rows:
        out.setdefault(item.shipment_id, []).append({
            "ioi_id": item.ioi_id, "sku_id": item.sku_id, "name": item.name,
            "qty": item.qty, "sale_price": item.sale_price,
            "sale_amount": item.sale_amount, "line_ok": item.line_ok,
        })
    return out


def _matches_non_delivery(row, items, order):
    """只核对同店原单，实物逐行匹配，无需发货项目只解释差额。"""
    if (not order or order.get("unsupported_currency") or order.get("is_split")
            or order.get("original_order_id") or not row.shop_id or order.get("shop_id") != row.shop_id
            or _dec(order.get("amount")) != row.pay_amount or not items):
        return False
    physical, extra = [], Decimal(0)
    for line in order.get("verification_lines") or []:
        qty, price, amount = (_dec(line.get(k)) for k in ("qty", "price", "amount"))
        if (not line.get("sku") or any(v is None or not v.is_finite() or v < 0 for v in (qty, price, amount))
                or not qty or abs(qty * price - amount) > TOLERANCE):
            return False
        if line.get("type") == "no_deliver":
            extra += amount
        elif line.get("type") == "normal":
            physical.append((line["sku"], qty, price, amount))
        else:
            return False
    if not extra or not physical:
        return False
    from collections import Counter
    if Counter(physical) != Counter((i["sku_id"], i["qty"], i["sale_price"], i["sale_amount"]) for i in items):
        return False
    total = sum(i["sale_amount"] for i in items) + (row.freight or 0) - (row.free_amount or 0)
    return abs(total + extra - row.pay_amount) <= TOLERANCE


async def _board_reconciled(session, rows, item_map=None):
    if len(rows) > 30000:
        matched = set()
        for offset in range(0, len(rows), 8000):
            matched.update(await _board_reconciled(session, rows[offset:offset + 8000], item_map))
        return matched
    # 原单可能晚于出库单到达。按最新快照批量复核，不修改出库原始记录。
    from app.modules.order.jst_order_store import JstOrder
    candidates = [r for r in rows if r.amount_status == AMOUNT_ANOMALY and r.o_id
                  and r.pay_amount is not None and SUPPLY_KEYWORD not in (r.order_type or "")]
    # Re-evaluate existing empty zero-value after-sales slips without rewriting source rows.
    zero = {r.id for r in rows if r.amount_status == AMOUNT_PENDING
            and _zero_service_order(r.so_id, r.pay_amount, r.buyer_paid_amount)}
    if zero:
        lines = item_map if item_map is not None else await shipment_items_map(session, list(zero))
        zero = {sid for sid in zero if not lines.get(sid)}
    if not candidates:
        return zero
    orders = dict((await session.execute(select(JstOrder.order_id, JstOrder.payload).where(
        JstOrder.order_id.in_({r.o_id for r in candidates})))).all())
    from app.modules.order.pending_sales import line_evidence
    evidence = await line_evidence(session, candidates, orders)
    if item_map is None:
        item_map = await shipment_items_map(session, [r.id for r in candidates if r.o_id in orders or r.id in evidence])
    return zero | {r.id for r in candidates if _matches_non_delivery(r, item_map.get(r.id), orders.get(r.o_id, evidence.get(r.id)))}


def serialize_shipment(row: JstShipment, *, customer_name: str | None = None,
                       sales_name: str | None = None,
                       crm_order_id: int | None = None, crm_order_no: str | None = None,
                       distributor_name: str | None = None,
                       items: list[dict] | None = None) -> dict:
    data = {

        "id": row.id, "io_id": row.io_id, "o_id": row.o_id, "so_id": row.so_id,
        "crm_order_id": crm_order_id, "crm_order_no": crm_order_no,
        "shop_id": row.shop_id, "shop_name": row.shop_name,
        "io_date": row.io_date.isoformat() if row.io_date else None,
        "source_created_at": (row.raw or {}).get("created"),
        "status": row.status, "order_type": row.order_type,
        "drp_co_id_from": row.drp_co_id_from, "distributor_name": distributor_name, "labels": row.labels,
        "buyer_id": row.buyer_id, "shop_buyer_id": row.shop_buyer_id,
        "receiver_name": row.receiver_name,
        "pay_amount": row.pay_amount, "buyer_paid_amount": row.buyer_paid_amount,
        "freight": row.freight, "free_amount": row.free_amount,
        "amount_status": row.amount_status, "amount_issues": row.amount_issues or [],
        "sales_staff_name": row.sales_staff_name, "sales_owner_id": row.sales_owner_id,
        "sales_name": sales_name, "customer_id": row.customer_id, "customer_name": customer_name,
        "attribution_status": row.attribution_status, "attribution_basis": row.attribution_basis,
        "claimed_by": row.claimed_by,
        "claimed_at": row.claimed_at.isoformat() if row.claimed_at else None,
        "creator_name": row.creator_name,
        "jst_modified": row.jst_modified.isoformat() if row.jst_modified else None,
        "last_seen_at": row.last_seen_at.isoformat() if row.last_seen_at else None,
    }
    if items is not None:
        # 明细货值（A 口径 sum(明细 sale_amount)）＝榜上计入的金额；应付另列，两者本来就不同。
        goods = Decimal("0")
        qty_total = Decimal("0")
        has_amount = False
        for item in items:
            amount = _dec(item.get("sale_amount"))
            if amount is not None:
                goods += amount
                has_amount = True
            qty = _dec(item.get("qty"))
            if qty is not None:
                qty_total += qty
        data["items"] = items
        data["items_count"] = len(items)
        data["items_brief"] = items_brief(items)
        data["qty_total"] = _qty_text(qty_total)
        # 明细列是 4 位小数，对外按金额口径给 2 位，和榜上数字一致
        data["goods_amount"] = str(goods.quantize(Decimal("0.01"))) if has_amount else None
    return data


async def list_shipments(session: AsyncSession, *, date_from=None, date_to=None,
                         status: str | None = None, amount_status: str | None = None,
                         attribution: str | None = None, customer_id: int | None = None,
                         jst_o_id: int | None = None,
                         sales_owner_id: int | None = None, shop_id: str | None = None,
                         order_type: str | None = None, owner_none: bool = False,
                         sales_staff_name: str | None = None, staff_blank: bool = False,
                         supply_only: bool | None = None, drp_co_id: str | None = None,
                         keyword: str | None = None, page: int = 1, page_size: int = 20,
                         status_in: list[str] | None = None,
                         exclude_voided: bool = True,
                         queue_kind: str | None = None,
                         queue_owner_ids: list[int] | None = None,
                         board_sku: str | None = None,
                         board_only: bool = False,
                         board_owner_ids: list[int] | None = None,
                         customer_unassigned: bool = False):
    from app.modules.order.jst_order_store import JstOrder, original_order_id, shipment_candidate_ids, shipment_order_key

    stmt = select(JstShipment)
    if queue_kind == "customer":
        # 2026-12-11 主人口径：待确认（WaitConfirm）也可以挂客户，后面单子作废再从客户那边取消；
        # 只有作废/撤销类状态不进清单（与 claim_shipment 的校验保持同一口径）。
        stmt = stmt.where(
            JstShipment.customer_id.is_(None),
            JstShipment.status.notin_((*VOID_STATUSES, "SentCancelled")),
        )
        if queue_owner_ids is not None:
            stmt = stmt.where(or_(JstShipment.sales_owner_id.is_(None), JstShipment.sales_owner_id.in_(queue_owner_ids)))
    elif queue_kind == "owner":
        stmt = stmt.where(JstShipment.sales_owner_id.is_(None), JstShipment.status != "SentCancelled")
    if board_only:
        stmt = stmt.where(*_board_filters(board_owner_ids))
    if customer_unassigned:
        stmt = stmt.where(JstShipment.customer_id.is_(None))
    if board_sku is not None:
        stmt = stmt.where(select(JstShipmentItem.id).where(
            JstShipmentItem.shipment_id == JstShipment.id, JstShipmentItem.sku_id == board_sku,
            JstShipmentItem.qty > 0,
        ).exists())
    if exclude_voided and not board_only:
        stmt = stmt.where(JstShipment.status.notin_(VOID_STATUSES))
    date_column = _board_created_column() if board_only else JstShipment.io_date
    if date_from:
        stmt = stmt.where(date_column >= (_board_time(date_from) if board_only else date_from))
    if date_to:
        stmt = stmt.where(date_column <= (_board_time(date_to, microseconds=True) if board_only else date_to))
    if status:
        stmt = stmt.where(JstShipment.status == status)
    if status_in:
        stmt = stmt.where(JstShipment.status.in_(status_in))
    if amount_status:
        stmt = stmt.where(JstShipment.amount_status == amount_status)
    if attribution:
        stmt = stmt.where(JstShipment.attribution_status == attribution)
    if customer_id:
        stmt = stmt.where(JstShipment.customer_id == customer_id)
    if jst_o_id is not None:
        root = await session.scalar(select(original_order_id()).where(JstOrder.order_id == jst_o_id))
        target = root or jst_o_id
        stmt = stmt.outerjoin(JstOrder, JstOrder.order_id == JstShipment.o_id).where(
            JstShipment.o_id.in_(shipment_candidate_ids([target])),
            shipment_order_key() == target,
        )
    if sales_owner_id:
        stmt = stmt.where(JstShipment.sales_owner_id == sales_owner_id)
    if owner_none:
        # 榜的「未归属」桶是"没有任何业务员"，与"归属状态=未归属"不是一回事
        # （客户挂上了、业务员还空着的单，桶里算未归属但状态是自动归属），
        # 看单必须按桶的口径取，否则张数对不上（2026-12-10）。
        stmt = stmt.where(JstShipment.sales_owner_id.is_(None))
    # 2026-12-11 主人口径：聚水潭单上写了业务员名字的，直接按名字单独成一桶（不进「未归属」）。
    # 名字桶按「本名」匹配：传进来的是去掉花名括号的本名，所以要同时命中
    # 「刘倩倩」「刘倩倩（主管号）」「刘倩倩（倩倩）」这些写法，否则点进合并后那行会空。
    if sales_staff_name:
        trimmed = func.trim(JstShipment.sales_staff_name)
        stmt = stmt.where(
            JstShipment.sales_owner_id.is_(None),
            or_(
                trimmed == sales_staff_name,
                trimmed.startswith(f"{sales_staff_name}（"),
                trimmed.startswith(f"{sales_staff_name}("),
            ),
        )
    if staff_blank:
        stmt = stmt.where(
            JstShipment.sales_owner_id.is_(None),
            func.coalesce(func.trim(JstShipment.sales_staff_name), "") == "",
        )
    if shop_id:
        stmt = stmt.where(JstShipment.shop_id == shop_id)
    # 待归属明细按分销商下钻：一张大桶点进去要能只看某一家（2026-12-12）。
    if drp_co_id:
        if drp_co_id == DRP_NONE_KEY:
            # 没有分销商编号的单：编号为 NULL 或空白，按「为空」查，不能拿显示名当编号
            stmt = stmt.where(or_(JstShipment.drp_co_id_from.is_(None),
                                  func.trim(JstShipment.drp_co_id_from) == ""))
        else:
            stmt = stmt.where(func.trim(JstShipment.drp_co_id_from) == drp_co_id)
    if order_type:
        stmt = stmt.where(JstShipment.order_type == order_type)
    # 供销/非供销：业绩榜个人口径要排除供销，供销口径只要供销，看单必须跟榜同口径
    if supply_only is True:
        stmt = stmt.where(_supply_shipment_filter())
    elif supply_only is False:
        stmt = stmt.where(~_supply_shipment_filter())
    if keyword:
        like = f"%{keyword}%"
        criteria = [
            JstShipment.so_id.ilike(like), func.cast(JstShipment.io_id, String).ilike(like),
            JstShipment.shop_buyer_id.ilike(like), JstShipment.receiver_name.ilike(like),
        ]
        if queue_kind is not None:
            criteria += [
                func.cast(JstShipment.o_id, String).ilike(like), JstShipment.shop_name.ilike(like),
                JstShipment.drp_co_id_from.ilike(like),
                select(JstShipmentItem.id).where(
                    JstShipmentItem.shipment_id == JstShipment.id,
                    or_(JstShipmentItem.name.ilike(like), JstShipmentItem.sku_id.ilike(like)),
                ).exists(),
            ]
        stmt = stmt.where(or_(*criteria))
    total = int((await session.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one())
    # 当前筛选条件的货值合计（客户档案「出货」页签要显示"这个客户一共发了多少钱"）。
    # 两条规矩：
    # ① 货值不是单表字段，而是明细 sale_amount 之和，拿筛选结果子查询 join 明细一次算完；
    #    不能用当前页 items 相加（一页 20 张，加起来不是总数）。
    # ② 只算金额已核的单——和业绩榜「出货额（已核）」同一个口径。否则合计里混进
    #    未核价单的钱，表里那些行却显示「— 无价」，数字和明细对不上。
    filtered = stmt.where(JstShipment.amount_status == AMOUNT_VERIFIED).subquery()
    goods_amount_total = (await session.execute(
        select(func.coalesce(func.sum(JstShipmentItem.sale_amount), 0))
        .select_from(JstShipmentItem)
        .join(filtered, filtered.c.id == JstShipmentItem.shipment_id)
    )).scalar_one()
    rows = (await session.execute(
        stmt.order_by(date_column.desc(), JstShipment.id.desc())
        .offset((page - 1) * page_size).limit(page_size)
    )).scalars().all()
    customer_ids = {r.customer_id for r in rows if r.customer_id}
    user_ids = {r.sales_owner_id for r in rows if r.sales_owner_id}
    customers = {}
    if customer_ids:
        customers = {c.id: c.name for c in (await session.execute(
            select(Customer).where(Customer.id.in_(customer_ids)))).scalars().all()}
    users = {}
    if user_ids:
        users = {u.id: u.name for u in (await session.execute(
            select(User).where(User.id.in_(user_ids)))).scalars().all()}
    orders = await order_link_map(session, [r.o_id for r in rows])
    distributors = await distributor_name_map(session, [r.o_id for r in rows])
    item_map = await shipment_items_map(session, [r.id for r in rows])
    reconciled = await _board_reconciled(session, rows, item_map) if board_only else set()
    originals = {}
    order_ids = {r.o_id for r in rows if r.o_id}
    if customer_id and order_ids:
        parent = original_order_id()
        originals = dict((await session.execute(select(JstOrder.order_id, parent).where(
            JstOrder.order_id.in_(order_ids), parent.is_not(None),
        ))).all())
    return [
        {**serialize_shipment(r, customer_name=customers.get(r.customer_id), sales_name=users.get(r.sales_owner_id),
                           crm_order_id=(orders.get(str(r.o_id)) or (None, None))[0],
                           crm_order_no=(orders.get(str(r.o_id)) or (None, None))[1],
                           distributor_name=distributors.get(str(r.o_id)),
                           items=item_map.get(r.id, [])),
         **({"amount_status": AMOUNT_VERIFIED, "amount_issues": []} if r.id in reconciled else {}),
         **({"original_order_id": originals[r.o_id]} if r.o_id in originals else {})}
        for r in rows
    ], total, Decimal(str(goods_amount_total)).quantize(Decimal("0.01"))


async def distributor_name_map(session: AsyncSession, o_ids) -> dict:
    """o_id(字符串) → 分销商名字。

    优先取订单上的分销商名称，缺失时按编号查询分销商档案和客户对照。
    """
    from app.modules.order.jst_order_store import JstOrder
    keys = {int(o) for o in o_ids if str(o or "").strip().isdigit()}
    if not keys:
        return {}
    if session.get_bind().dialect.name == "postgresql":
        column = JstOrder.payload.op("->>")("distributor_name")
    else:
        column = func.json_extract(JstOrder.payload, "$.distributor_name")
    rows = (await session.execute(
        select(JstOrder.order_id, column).where(_board_ids(session, JstOrder.order_id, keys))
    )).all()
    names = {str(order_id): name for order_id, name in rows if name}
    # 订单没落库（或聚水潭订单已归档查不到）时，退回人工对照表里的名字，
    # 至少让「买家 / 分销商」列不是一串数字（2026-12-10）。
    missing = {int(oid) for oid in keys if str(oid) not in names}
    if missing:
        drp_ids = {str(r.o_id): r.drp_co_id_from for r in (await session.execute(
            select(JstShipment.o_id, JstShipment.drp_co_id_from).where(_board_ids(session, JstShipment.o_id, missing))
        )).all() if r.drp_co_id_from}
        wanted = set(drp_ids.values())
        if wanted:
            from app.modules.shipment.model import JstDrpLink, JstDrpPartner
            partner = {p.drp_co_id: p.name for p in (await session.execute(
                select(JstDrpPartner).where(_board_ids(session, JstDrpPartner.drp_co_id, wanted))
            )).scalars().all() if p.name}
            linked = {link.drp_co_id: link.drp_name for link in (await session.execute(
                select(JstDrpLink).where(_board_ids(session, JstDrpLink.drp_co_id, wanted))
            )).scalars().all() if link.drp_name}
            for oid, drp_id in drp_ids.items():
                if drp_id in partner:
                    names[oid] = partner[drp_id]
                elif drp_id in linked:
                    names[oid] = linked[drp_id]
    return names


async def order_link_map(session: AsyncSession, o_ids) -> dict:
    """o_id(字符串) → (CRM 订单 id, 订单号)；没接号的单不在映射里。"""
    from app.modules.order.model import SalesOrder
    keys = {str(o) for o in o_ids if o not in (None, "")}
    if not keys:
        return {}
    rows = (await session.execute(
        select(SalesOrder).where(SalesOrder.jst_o_id.in_(keys)).order_by(SalesOrder.id)
    )).scalars().all()
    out: dict = {}
    for o in rows:
        out.setdefault(o.jst_o_id, (o.id, o.order_no))
    return out


async def list_shipments_of_order(session: AsyncSession, order_id: int) -> list[dict]:
    """订单详情「出货记录」页签：本订单接的聚水潭号对应的全部出库单。"""
    from app.modules.order.model import SalesOrder
    order = await session.get(SalesOrder, order_id)
    if order is None:
        raise AppError(ErrorCode.NOT_FOUND, f"订单 {order_id} 不存在", 404)
    if not order.jst_o_id:
        return []
    rows = (await session.execute(
        select(JstShipment).where(func.cast(JstShipment.o_id, String) == order.jst_o_id)
        .order_by(JstShipment.io_date.desc(), JstShipment.id.desc())
    )).scalars().all()
    customers = {}
    cids = {r.customer_id for r in rows if r.customer_id}
    if cids:
        customers = {c.id: c.name for c in (await session.execute(
            select(Customer).where(Customer.id.in_(cids)))).scalars().all()}
    users = {}
    uids = {r.sales_owner_id for r in rows if r.sales_owner_id}
    if uids:
        users = {u.id: u.name for u in (await session.execute(
            select(User).where(User.id.in_(uids)))).scalars().all()}
    item_map = await shipment_items_map(session, [r.id for r in rows])
    return [serialize_shipment(r, customer_name=customers.get(r.customer_id),
                               sales_name=users.get(r.sales_owner_id),
                               crm_order_id=order.id, crm_order_no=order.order_no,
                               items=item_map.get(r.id, [])) for r in rows]


async def get_shipment(session: AsyncSession, shipment_id: int) -> dict:
    row = await session.get(JstShipment, shipment_id)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, f"出货记录 {shipment_id} 不存在", 404)
    items = (await session.execute(
        select(JstShipmentItem).where(JstShipmentItem.shipment_id == row.id).order_by(JstShipmentItem.id)
    )).scalars().all()
    item_rows = [
        {"id": i.id, "ioi_id": i.ioi_id, "sku_id": i.sku_id, "name": i.name, "qty": i.qty,
         "sale_price": i.sale_price, "sale_amount": i.sale_amount,
         "base_price": i.base_price, "line_ok": i.line_ok}
        for i in items
    ]
    # 原价 / CRM 报价 / 改价历史一并摆出来，由业务员自己判断要不要改（不拦、不核对）
    from app.modules.shipment.price_change import price_context
    item_rows = await price_context(session, shipment_id=row.id, items=item_rows)
    customer = await session.get(Customer, row.customer_id) if row.customer_id else None
    owner = await session.get(User, row.sales_owner_id) if row.sales_owner_id else None
    orders = await order_link_map(session, [row.o_id])
    link = orders.get(str(row.o_id)) or (None, None)
    data = serialize_shipment(row, customer_name=customer.name if customer else None,
                              sales_name=owner.name if owner else None,
                              crm_order_id=link[0], crm_order_no=link[1],
                              items=item_rows)
    # 成本凭证仅供内部核算，不能经出库详情绕过成本权限
    from .jst_outbound_read import ITEM_FIELDS, MAIN_FIELDS
    raw = row.raw or {}
    data["raw"] = {key: raw[key] for key in MAIN_FIELDS if key in raw}
    if isinstance(raw.get("items"), list):
        fields = (*ITEM_FIELDS, "oi_id", "unit", "combine_sku_id", "combine_sku_qty")
        data["raw"]["items"] = [
            {key: item[key] for key in fields if key in item} for item in raw["items"]
        ]
    return data


async def shipment_facets(session: AsyncSession) -> dict:
    """台账筛选行的选项源：店铺 / 单据类型去重＋张数，避免前端拿分页数据猜选项。"""
    shops = (await session.execute(
        select(JstShipment.shop_id, JstShipment.shop_name, func.count())
        .where(JstShipment.status.notin_(VOID_STATUSES))
        .group_by(JstShipment.shop_id, JstShipment.shop_name)
        .order_by(func.count().desc())
    )).all()
    types = (await session.execute(
        select(JstShipment.order_type, func.count())
        .where(JstShipment.order_type.isnot(None), JstShipment.status.notin_(VOID_STATUSES))
        .group_by(JstShipment.order_type)
        .order_by(func.count().desc())
    )).all()
    return {
        "shops": [{"shop_id": sid, "shop_name": name, "count": int(n)} for sid, name, n in shops],
        "order_types": [{"value": v, "count": int(n)} for v, n in types],
    }


async def sync_status(session: AsyncSession) -> dict:
    cursor = await erp_collection.get_or_create_cursor(
        session, system_type=SYSTEM_TYPE, shop_id=CURSOR_SHOP, object_type=CURSOR_OBJECT
    )
    counts = {}
    counts_all = {}
    # 2026-12-09 主人拍板「作废的不算」：chips 与台账列表同口径，作废单不进计数，
    # 作废张数单独放 voided，前端用来提示「已排除作废 N 张」；
    # counts_all 给「含作废」开关打开时用，保证 chips 与列表永远对得上。
    for column, key in ((JstShipment.attribution_status, "attribution"),
                        (JstShipment.amount_status, "amount")):
        rows = (await session.execute(
            select(column, func.count()).where(JstShipment.status.notin_(VOID_STATUSES)).group_by(column)
        )).all()
        counts[key] = {value: int(n) for value, n in rows}
        rows_all = (await session.execute(
            select(column, func.count()).group_by(column)
        )).all()
        counts_all[key] = {value: int(n) for value, n in rows_all}
    voided = int((await session.execute(
        select(func.count()).select_from(JstShipment).where(JstShipment.status.in_(("Delete", "Cancelled")))
    )).scalar_one())
    return {
        "cursor": erp_collection.serialize_cursor(cursor),
        "counts": counts, "counts_all": counts_all, "voided": voided,
        "enabled": settings.jst_shipment_sync_enabled,
        "scope": {
            "offline_prefixes": settings.jst_shipment_offline_prefixes,
            "drp_keyword": settings.jst_shipment_drp_keyword,
            "business_label": settings.jst_shipment_business_label,
            "lookback_days": settings.jst_shipment_lookback_days,
        },
    }

# ---------------------------------------------------------------- 汇总层（2026-12-09 主人拍板 A）
#
# 口径：
# - 每日出货榜按「归属业务员」加总当天出库单明细货值（A 出货额）；
#   作废（Delete/Cancelled）排除；待核/异常金额不进合计（沿用台账金额三态口径），
#   但张数照计并单列待核/异常张数，让人知道有多少钱还没核进榜。
# - 录单人不做榜：榜只认归属（auto/claimed），未归属单进「未归属」桶，不猜人。
# - 订单核账：同一 CRM 订单不论分几批出库，货款只算一次（取订单总额单源）；
#   未接号的聚水潭订单不猜货款，标待核，绝不把各批 pay_amount 相加冒充货款。

VOID_STATUSES = ("Delete", "Cancelled")
BOARD_VOID_STATUSES = (*VOID_STATUSES, "SentCancelled")
#: 供销单＝电商渠道供货（分销商在淘宝/抖音/拼多多等店铺卖，向我们要货）。
#: 2026-12-10 主人口径：这类单不归某个业务员，业绩榜单列一栏，不进个人排名。
SUPPLY_KEYWORD = "供销"
#: 「分销商编号为空」的桶编码：前端原样回传，后端按「编号为空」过滤。
#: 不能把中文名「未知分销商」当编号传回来，那样按等值查一条都查不到（2026-12-12）。
DRP_NONE_KEY = "__none__"

# 导出 CSV 用的中文文案，与前端 shipment-shared.tsx 字典保持一致（「无」＝源单未带金额）。
AMOUNT_LABEL_TEXT = {
    AMOUNT_VERIFIED: "金额已核", AMOUNT_PENDING: "待核",
    AMOUNT_ANOMALY: "异常", AMOUNT_NO_PRICE: "无",
}
ATTR_LABEL_TEXT = {ATTR_AUTO: "自动归属", "claimed": "人工认领", "unattributed": "未归属"}
STATUS_LABEL_TEXT = {
    "Confirmed": "已确认", "WaitConfirm": "待确认", "Delete": "已作废",
    "Cancelled": "已取消", "OuterConfirming": "外部确认中", "Archive": "已归档",
}


async def _shipment_goods_sums(session: AsyncSession, shipment_ids: list[int]) -> dict[int, Decimal]:
    """每张出库单的明细货值合计（A 口径：sum(明细 sale_amount)，不含运费/优惠）。"""
    if not shipment_ids:
        return {}
    rows = (await session.execute(
        select(JstShipmentItem.shipment_id, func.coalesce(func.sum(JstShipmentItem.sale_amount), 0))
        .where(JstShipmentItem.shipment_id.in_(shipment_ids))
        .group_by(JstShipmentItem.shipment_id)
    )).all()
    return {int(sid): _dec(total) or Decimal("0") for sid, total in rows}


def _supply_shipment_filter():
    return func.coalesce(JstShipment.order_type, "").ilike(f"%{SUPPLY_KEYWORD}%")


def _quality_parts_filter():
    # Preserve the original ERP type and payment records. Only pure parts qualify.
    from .outbound_cost import PART_SKU, QUALITY_TAG, SERVICE_NUMBER
    item = JstShipmentItem
    lines = select(item.id).where(item.shipment_id == JstShipment.id).correlate(JstShipment)
    return (func.trim(func.coalesce(JstShipment.so_id, "")).regexp_match(SERVICE_NUMBER)
            & func.coalesce(JstShipment.labels, "").regexp_match(QUALITY_TAG)
            & lines.where(item.sku_id == PART_SKU).exists()
            & ~lines.where(or_(item.sku_id.is_(None), item.sku_id != PART_SKU)).exists())


def _board_filters(owner_ids: list[int] | None, *, joined_order=False) -> list:
    from app.modules.order.jst_order_store import JstOrder

    from app.modules.order.jst_order_read import service_order_filter

    # Both sources can arrive first. Keep physical movements in the ledger only.
    excluded = or_(
        service_order_filter(JstOrder.q_order_type),
        JstOrder.q_status.in_((*BOARD_VOID_STATUSES, "Merged")),
    )
    if joined_order:
        # 已按出库单的物理单号 LEFT JOIN 时复用同一行。无订单或状态为空仍保留。
        eligible = excluded.is_not(True)
    else:
        blocked = select(JstOrder.order_id).where(excluded)
        eligible = or_(JstShipment.o_id.is_(None), JstShipment.o_id.notin_(blocked))
    filters = [JstShipment.status.notin_(BOARD_VOID_STATUSES), ~service_order_filter(JstShipment.order_type),
               ~_quality_parts_filter(), eligible]
    if owner_ids is not None:
        filters.append(JstShipment.sales_owner_id.in_(owner_ids))
    return filters


def _board_created_column():
    # Canonical JST local time in the existing JSON snapshot; no schema migration.
    return JstShipment.q_created


def _board_time(value: datetime, *, microseconds: bool = False) -> str:
    value = value.replace(tzinfo=LOCAL) if value.tzinfo is None else value.astimezone(LOCAL)
    return value.strftime(FORMAT + (".%f" if microseconds else ""))


def _board_date_filters(start: datetime, end: datetime) -> list:
    return [_board_created_column() >= _board_time(start), _board_created_column() < _board_time(end)]


async def _prepare_board_read(session):
    # 月报和单日榜单共用 SQL。仅在当前事务关闭短查询不需要的即时编译。
    if session.get_bind().dialect.name == "postgresql":
        from sqlalchemy import text
        await session.execute(text("SET LOCAL jit = off"))
        await session.execute(text("SET LOCAL plan_cache_mode = force_custom_plan"))


def _board_source():
    # 物理订单号为主键。先到出库、后到原单时必须保留未匹配的批次。
    from app.modules.order.jst_order_store import JstOrder
    return JstShipment.__table__.outerjoin(JstOrder, JstOrder.order_id == JstShipment.o_id)


async def _missing_board_dates(session, owner_ids):
    # 无日期的单据无法归到某一天，按当前可见范围单独提示，不能当作当天缺单数。
    return await session.scalar(select(func.count(JstShipment.id)).select_from(_board_source()).where(
        *_board_filters(owner_ids, joined_order=True), func.trim(func.coalesce(_board_created_column(), "")) == "",
    ))


SKU_STATUS_LABELS = {"all": None, "confirmed": ("Confirmed",), "wait": ("WaitConfirm",)}


def _board_ids(session, column, values):
    # 大批单号用一个有类型的数组，避免每次重新编译成千上万个绑定参数。
    if len(values) >= 256 and session.get_bind().dialect.name == "postgresql":
        from sqlalchemy import any_, literal
        from sqlalchemy.dialects.postgresql import ARRAY
        return column == any_(literal(list(values), type_=ARRAY(column.type)))
    return column.in_(values)


async def _board_rankings(
    session: AsyncSession,
    user: CurrentUser,
    owner_ids: list[int] | None,
    rows: list[JstShipment],
    counted_amounts: dict[int, Decimal],
    first_shipments: dict[int, int],
    sku_status: str = "all",
) -> dict:
    # 2026-12-11 主人口径：待确认（WaitConfirm）也计入 SKU 汇总，界面可按状态筛选。
    # 只影响「按 SKU 汇总」这一块，客户/业务员榜的张数与金额口径不动。
    statuses = SKU_STATUS_LABELS.get(sku_status, SKU_STATUS_LABELS["all"])
    confirmed_ids = [row.id for row in rows if statuses is None or row.status in statuses]
    sku = JstShipmentItem.sku_id
    qty = func.sum(JstShipmentItem.qty).label("qty")
    products = (await session.execute(
        select(sku, func.max(JstShipmentItem.name), qty,
               func.count(func.distinct(JstShipmentItem.shipment_id)))
        .where(_board_ids(session, JstShipmentItem.shipment_id, confirmed_ids), sku.is_not(None),
               sku != "", JstShipmentItem.qty > 0)
        .group_by(sku)
        .order_by(qty.desc(), sku)
    )).all() if confirmed_ids else []
    result = {
        "products": [{"sku": code, "name": name, "qty": str(total), "shipment_count": count}
                     for code, name, total, count in products],
        "customers": None,
    }
    if not user.has("customer:view"):
        return result

    customer_ids = {row.customer_id for row in rows if row.customer_id is not None}
    names = {}
    if customer_ids:
        stmt = select(Customer.id, Customer.name).where(
            _board_ids(session, Customer.id, customer_ids), Customer.deleted_at.is_(None),
        )
        scope = customer_scope_clause_from(owner_ids)
        if scope is not None:
            stmt = stmt.where(scope)
        names = dict((await session.execute(stmt)).all())

    channels: dict[str, dict] = {"offline": {}, "supply": {}}
    # 待归属的供销单按分销商记账：客户视图那一行大桶要能说清「几家分销商 · 多少张」（2026-12-11）。
    unassigned_supply: list[JstShipment] = []
    for row in rows:
        cid = row.customer_id
        if cid is not None and cid not in names:
            continue
        channel = "supply" if SUPPLY_KEYWORD in (row.order_type or "") else "offline"
        bucket = channels[channel].setdefault(cid, {
            "customer_id": cid, "customer_name": names.get(cid),
            "shipment_count": 0, "amount": None, "missing_amount_count": 0,
        })
        bucket["shipment_count"] += 1
        amount = counted_amounts.get(row.id)
        if amount is not None:
            bucket["amount"] = (bucket["amount"] or Decimal("0")) + amount
        elif first_shipments.get(row.o_id, row.id) == row.id:
            bucket["missing_amount_count"] += 1
        # 未归属的供销单：按 drp_co_id_from 拆开，金额沿用「一单只算首张」的口径。
        if cid is None and channel == "supply":
            unassigned_supply.append(row)

    if unassigned_supply:
        groups = await _board_distributors(session, unassigned_supply, counted_amounts, first_shipments)
        channels["supply"][None]["distributors"] = groups
        channels["supply"][None]["distributor_count"] = len(groups)

    result["customers"] = {}
    for channel, buckets in channels.items():
        ranked = sorted(buckets.values(), key=lambda row: (
            row["customer_id"] is None, row["amount"] is None,
            -(row["amount"] or Decimal("0")), row["customer_id"] or 0,
        ))
        result["customers"][channel] = [
            {**row, "amount": str(row["amount"]) if row["amount"] is not None else None}
            for row in ranked
        ]
    return result


async def _zero_replacement_group(session, oid, sale, siblings):
    """The payment proof belongs to the sale. Require a distinct, confirmed free case per sibling."""
    from app.modules.order.jst_after_sales import after_sales_for_order
    from app.modules.order.jst_paid import paid_value

    if (not sale.get("merged_split") or sale.get("sales_review")
            or sale.get("payment_conflict") or not sale.get("shop_id")
            or {t.strip() for t in (sale.get("order_type") or "").split(",")} != {"普通订单", "供销Plus"}):
        return False
    cases = set()
    for _, child in siblings:
        case = str(child.get("service_case_id") or "")
        if (not case.isdecimal() or case in cases or str(child.get("service_parent_id")) != str(oid)
                or child.get("status") != "Sent" or child.get("shop_id") != sale["shop_id"]
                or child.get("distributor_id") != sale.get("distributor_id")
                or {t.strip() for t in (child.get("order_type") or "").split(",")} != {"补发订单", "供销Plus"}
                or any(child.get(k) for k in ("is_split", "original_order_id", "merged_split", "is_merge",
                                             "split_receipt", "unsupported_currency", "sales_review", "payment_conflict"))
                or child.get("currency") not in (None, "", "CNY")
                or paid_value(child.get("amount")) != 0 or paid_value(child.get("paid_amount")) != 0):
            return False
        cases.add(case)
    records = await after_sales_for_order(session, oid)
    for record in records:
        key = str(record.get("case_id"))
        if (key not in cases or str(record.get("order_id")) != str(oid)
                or record.get("type") != "补发" or record.get("status") != "Confirmed"
                or record.get("unsupported_currency") or record.get("currency") not in (None, "", "CNY")
                or paid_value(record.get("refund_amount")) != 0
                or (record.get("buyer_received_refund") is not None and paid_value(record["buyer_received_refund"]) != 0)):
            return False
        cases.remove(key)
    return not cases


async def _verified_split_dues(session, rows, snapshots, first, supply, *, receivables=False):
    from app.modules.order.jst_order_store import JstOrder
    from app.modules.order.jst_paid import paid_value
    charged = set()
    if receivables:
        from app.modules.payment.jst_exceptions import charged_replacements
        charged = await charged_replacements(session, rows, snapshots)
    candidates = {}
    for r in rows:
        d = snapshots.get(r.o_id, {})
        if (r.o_id in supply and first.get(r.o_id) == r.id and r.status == "Confirmed"
                and r.io_date and d.get("is_split") and not d.get("original_order_id")
                and d.get("status") == "Sent" and not d.get("unsupported_currency")
                and d.get("currency") in (None, "", "CNY", "RMB") and (not d.get("service_parent_id") or r.o_id in charged)
                and d.get("source_group") and d.get("split_receipt") and d.get("split_tracking")
                and d["split_tracking"] == str((r.raw or {}).get("l_id") or "")
                and str(r.shop_id) == str(d.get("shop_id"))
                and paid_value(d.get("amount")) is not None
                and paid_value(d["amount"]) == paid_value(d.get("paid_amount"))):
            candidates[r.o_id] = d
    if not candidates:
        return {}
    # Check outside the requested day as well. A linked sibling replaces fallback counting.
    receipts = {d["split_receipt"] for d in candidates.values()}
    groups = {d["source_group"] for d in candidates.values()}
    tracking = {d["split_tracking"] for d in candidates.values()}
    p = JstOrder.payload
    others = (await session.execute(select(JstOrder.order_id, p).where(or_(
        _board_ids(session, JstOrder.q_split_receipt, receipts), _board_ids(session, JstOrder.q_source_group, groups)
    )))).all()
    parents = {oid for oid, v in others if not v.get("is_split")}
    shipped_parents = set((await session.scalars(select(JstShipment.o_id).where(
        JstShipment.o_id.in_(parents), *_board_filters(None),
        func.trim(func.coalesce(_board_created_column(), "")) != ""
    ))).all()) if parents else set()
    shipments = (await session.execute(select(JstShipment.o_id, JstShipment.q_l_id)
        .where(JstShipment.q_l_id.in_(tracking), *_board_filters(None)))).all()
    # Each receipt and tracking number must belong to this order alone.
    # Index once so reviewing thousands of splits does not scan all peers per row.
    from collections import defaultdict
    by_tracking, by_receipt, by_group = defaultdict(set), defaultdict(set), defaultdict(list)
    for other, number in shipments:
        by_tracking[number].add(other)
    for other, value in others:
        receipt, group = value.get("split_receipt"), value.get("source_group")
        if isinstance(receipt, str):
            by_receipt[receipt].add(other)
        if isinstance(group, str):
            by_group[group].append((other, value))
    result = {}
    for oid, d in candidates.items():
        if not isinstance(d["split_receipt"], str) or not isinstance(d["source_group"], str):
            continue
        if by_tracking[d["split_tracking"]] - {oid} or by_receipt[d["split_receipt"]] - {oid}:
            continue
        siblings = [(other, v) for other, v in by_group[d["source_group"]] if other != oid]
        if siblings and d.get("merged_split"):
            if not await _zero_replacement_group(session, oid, d, siblings):
                continue
        elif any(v.get("merged_split") or v.get("original_order_id") or (other in shipped_parents and oid not in charged)
                 for other, v in siblings):
            continue
        result[oid] = paid_value(d["amount"])
    return result


_BOARD_ROOT_BATCH = 4000


async def daily_fee_ids(session, rows):
    """Check siblings outside the current day/page before excluding a whole order."""
    from .outbound_cost import daily_fee_only, fee_codes
    from app.modules.order.jst_order_store import shipment_candidate_ids, shipment_order_key

    codes = await fee_codes(session) if rows else set()
    candidates = [s for s in rows if daily_fee_only(s.raw, codes)]
    keys = {s.o_id for s in candidates if s.o_id}
    mixed = set()
    if keys:
        key = shipment_order_key()
        source = _board_source()
        roots = select(key.label("root")).select_from(source).where(
            _board_ids(session, JstShipment.o_id, keys)).correlate(None).distinct().cte()
        root_ids = select(roots.c.root)
        siblings = await session.execute(select(key, JstShipment.o_id, JstShipment.raw)
            .select_from(source).where(JstShipment.o_id.in_(shipment_candidate_ids(root_ids)),
                                      key.in_(root_ids), *_board_filters(None, joined_order=True)))
        by_id, ordinary = {}, set()
        for root, oid, raw in siblings:
            by_id[oid] = root
            if not daily_fee_only(raw, codes):
                ordinary.add(root)
        mixed = {oid for oid, root in by_id.items() if root in ordinary}
    return {s.id for s in candidates if s.o_id not in mixed}


async def _board_amounts(session: AsyncSession, rows: list[JstShipment]):
    if len(rows) > 30000:
        net, first, deductions = {}, {}, {}
        for offset in range(0, len(rows), 8000):
            group = await _board_amounts(session, rows[offset:offset + 8000])
            net.update(group[0])
            first.update(group[1])
            deductions.update(group[2])
        return net, first, deductions
    from app.modules.order.jst_order_store import JstOrder, shipment_candidate_ids, shipment_order_key
    from app.modules.order.jst_paid import performance_due, exported_supply_totals

    ids = {r.o_id for r in rows if r.o_id}
    snapshots = dict((await session.execute(select(JstOrder.order_id, JstOrder.payload)
        .where(JstOrder.order_id.in_(ids)))).all()) if ids else {}
    # Keep legacy offline slip totals only where there is no original-order snapshot.
    order_keys = {oid: int(data.get("original_order_id") or oid) for oid, data in snapshots.items()}
    supply = {r.o_id for r in rows if r.o_id and SUPPLY_KEYWORD in (r.order_type or "")}
    for oid in supply:
        order_keys.setdefault(oid, oid)
    roots = set(order_keys.values())
    first_shipments = {}
    counted_amounts = {}
    amounts = {}
    if roots:
        missing = roots - snapshots.keys()
        if missing:
            snapshots.update((await session.execute(select(JstOrder.order_id, JstOrder.payload)
                .where(JstOrder.order_id.in_(missing)))).all())
        for root in roots:
            amounts[root] = performance_due(snapshots.get(root, {}))
        export_ids = {order_keys[oid] for oid in supply
                      if snapshots.get(order_keys[oid], {}).get("amount") is None}
        for root, (_, due) in (await exported_supply_totals(session, export_ids)).items():
            amounts[root] = performance_due({**snapshots.get(root, {}), "amount": due})
        # Each root is bound twice (direct and child shipments). Query all
        # dates for each disjoint group so a split never gains a second first batch.
        first_by_root = {}
        root_list = sorted(roots)
        for start in range(0, len(root_list), _BOARD_ROOT_BATCH):
            part = set(root_list[start:start + _BOARD_ROOT_BATCH])
            candidates = shipment_candidate_ids(part)
            batches = (await session.execute(
                select(shipment_order_key(), JstShipment.id)
                .outerjoin(JstOrder, JstOrder.order_id == JstShipment.o_id)
                .where(JstShipment.o_id.in_(candidates), *_board_filters(None, joined_order=True),
                       func.trim(func.coalesce(_board_created_column(), "")) != "")
                .order_by(_board_created_column(), JstShipment.id)
            )).all()
            for root, sid in batches:
                if root in part:
                    first_by_root.setdefault(root, sid)
        first_shipments = {oid: first_by_root[root] for oid, root in order_keys.items() if root in first_by_root}

    amounts.update(await _verified_split_dues(session, rows, snapshots, first_shipments, supply))
    from app.modules.order.zero_shop_sales import eligible_zero_shop_split, verified_zero_shop_dues
    candidates = {r.o_id for r in rows if r.o_id in supply and r.shop_id == "0"
                  and first_shipments.get(r.o_id) == r.id and amounts.get(r.o_id) is None
                  and eligible_zero_shop_split(snapshots.get(r.o_id, {}))}
    amounts.update(await verified_zero_shop_dues(session, candidates))
    from app.modules.order.jst_sales_review import apply_sales
    await apply_sales(session, snapshots, amounts)
    from app.modules.order.pending_sales import apply_pending
    await apply_pending(session, rows, first_shipments, snapshots, amounts)
    from app.modules.order.jst_paid import monthly_web_dues
    web_due = await monthly_web_dues(session, [r.o_id for r in rows if r.o_id and r.o_id not in order_keys
                                              and "拼多多" in (r.shop_name or "") and r.pay_amount is None])
    for row in rows:
        if str((row.raw or {}).get("currency") or "").strip().upper() not in ("", "CNY", "RMB"):
            continue
        if row.o_id in order_keys:
            if first_shipments.get(row.o_id) == row.id:
                amount = amounts[order_keys[row.o_id]]
                if amount is not None:
                    counted_amounts[row.id] = amount
        elif row.o_id in web_due and row.status == "Confirmed":
            counted_amounts[row.id] = web_due[row.o_id]
        elif SUPPLY_KEYWORD not in (row.order_type or "") and row.pay_amount is not None:
            counted_amounts[row.id] = row.pay_amount
    from app.modules.order.jst_after_sales import performance_deductions
    deductions = await performance_deductions(session, rows, counted_amounts, order_keys, first_shipments)
    for sid, deduction in deductions.items():
        counted_amounts[sid] -= deduction
    # The verified profit report is already net of the full refund.
    candidates = {r.o_id: r.id for r in rows if r.status == "Confirmed" and r.o_id
                  and r.o_id not in order_keys and r.o_id not in web_due and r.pay_amount is None
                  and "拼多多" in (r.shop_name or "") and "月结（业务用）" in (r.labels or "")}
    if candidates:
        from app.modules.payment.jst_exceptions import verified, REFUND
        proofs = await verified(session, candidates, snapshots, await exported_supply_totals(session, set(candidates)))
        for oid, proof in proofs.items():
            if proof["status"] == REFUND:
                counted_amounts[candidates[oid]] = Decimal("0")
    from app.modules.analytics.special_orders import excluded_orders
    brushes = await excluded_orders(session)
    excluded = await daily_fee_ids(session, rows)
    for row in rows:
        if ((row.id in excluded or row.o_id in brushes) and first_shipments.get(row.o_id, row.id) == row.id
                and str((row.raw or {}).get("currency") or "").strip().upper() in ("", "CNY", "RMB")):
            counted_amounts[row.id] = Decimal(0)
            deductions.pop(row.id, None)
    return counted_amounts, first_shipments, deductions


async def _board_distributors(
    session: AsyncSession, rows: list[JstShipment],
    counted: dict[int, Decimal], first: dict[int, int],
) -> list[dict]:
    if not rows:
        return []
    groups: dict[str, dict] = {}
    samples: dict[str, int] = {}
    for row in rows:
        key = (row.drp_co_id_from or "").strip()
        group = groups.setdefault(key, {
            "drp_co_id": key, "shipment_count": 0, "amount": Decimal("0"),
            "missing_amount_count": 0,
        })
        group["shipment_count"] += 1
        amount = counted.get(row.id)
        if amount is not None:
            group["amount"] += amount
        elif row.o_id is None or first.get(row.o_id) == row.id:
            # 只有「该计钱的那张却没有金额」才算缺；同单后续批次本来就不重复计。
            group["missing_amount_count"] += 1
        if row.o_id is not None and key not in samples:
            samples[key] = row.o_id
    partner_names = dict((await session.execute(
        select(JstDrpPartner.drp_co_id, JstDrpPartner.name)
        .where(_board_ids(session, JstDrpPartner.drp_co_id, list(groups))),
    )).all())
    order_names = await distributor_name_map(session, samples.values())
    out = []
    for key, group in groups.items():
        out.append({
            **group,
            "drp_co_id": key or DRP_NONE_KEY,
            "name": (partner_names.get(key) or order_names.get(str(samples.get(key) or ""))
                     or ("未知分销商" if not key else None)),
            "amount": str(group["amount"]),
        })
    out.sort(key=lambda g: (-g["shipment_count"], -Decimal(g["amount"]), g["drp_co_id"]))
    return out


async def board_shipments(
    session: AsyncSession, *, user: CurrentUser, start: datetime, view: str,
    entry: str, supply_only: bool | None, page: int, page_size: int = 20,
    sku_status: str = "all", drp_co_id: str | None = None, end: datetime | None = None,
) -> dict:
    end = end or start + timedelta(days=1)
    owner_ids = await scoped_owner_ids(session, user)
    customer_view = view == "customers"
    if customer_view and not user.has("customer:view"):
        raise AppError(ErrorCode.FORBIDDEN, "没有查看客户的权限", 403)
    is_product = view == "products"
    is_unassigned = entry == "unassigned" and not is_product
    entry_id = None
    # 2026-12-11：聚水潭写了业务员、但 CRM 没这个账号的单，按名字单独成桶，入口编码 "n:<名字>"。
    staff_name = None
    if not is_product and not is_unassigned:
        if entry.startswith("n:"):
            staff_name = entry[2:].strip()
            if not staff_name or len(staff_name) > 64:
                raise AppError(ErrorCode.PARAM_ERROR, "榜单条目无效", 422)
        else:
            # 工作台榜单的账号桶回传的是 "u:<id>"（bucket_of 生成），这里要剥掉前缀再转数字
            raw_id = entry[2:] if entry.startswith("u:") else entry
            if not raw_id.isascii() or not raw_id.isdecimal() or len(raw_id) > 18:
                raise AppError(ErrorCode.PARAM_ERROR, "榜单条目无效", 422)
            entry_id = int(raw_id)
            if entry_id < 1:
                raise AppError(ErrorCode.PARAM_ERROR, "榜单条目无效", 422)
    if customer_view and entry_id is not None:
        customer = await session.get(Customer, entry_id)
        if customer is None or customer.deleted_at is not None:
            raise AppError(ErrorCode.NOT_FOUND, "客户档案不存在", 404)
        await assert_customer_in_scope(session, user, customer)
    items, total, _ = await list_shipments(
        session, date_from=start, date_to=end - timedelta(microseconds=1),
        supply_only=supply_only if not is_product else None,
        status_in=SKU_STATUS_LABELS.get(sku_status) if is_product else None,
        customer_id=entry_id if customer_view else None,
        sales_owner_id=entry_id if not (customer_view or is_product) else None,
        owner_none=(is_unassigned or staff_name is not None) and not customer_view,
        sales_staff_name=staff_name if not customer_view else None,
        staff_blank=is_unassigned and not customer_view,
        customer_unassigned=customer_view and is_unassigned,
        board_only=True, board_owner_ids=owner_ids, board_sku=entry if is_product else None,
        drp_co_id=(drp_co_id or "").strip() or None,
        page=page, page_size=page_size,
    )
    if not is_product and user.has("product:view"):
        await add_item_previews(session, items)
    amounts, first_shipments, deductions = {}, {}, {}
    if items and view in ("amount", "customers"):
        models = (await session.execute(
            select(JstShipment).where(JstShipment.id.in_([item["id"] for item in items])),
        )).scalars().all()
        amounts, first_shipments, deductions = await snapshot_amounts(session, models)
    fields = ("id", "io_id", "o_id", "shop_name", "io_date", "source_created_at", "status", "distributor_name",
              "drp_co_id_from", "sales_name", "sales_staff_name", "sales_owner_id", "items_brief", "item_previews",
              "customer_id", "customer_name", "crm_order_id", "crm_order_no")
    result = []
    for item in items:
        amount = amounts.get(item["id"])
        is_supply = SUPPLY_KEYWORD in (item.get("order_type") or "")
        later = (item.get("o_id") in first_shipments
                 and first_shipments[item["o_id"]] != item["id"])
        quantity = None
        if is_product:
            quantity = sum((Decimal(line["qty"]) for line in item["items"]
                            if line["sku_id"] == entry and line["qty"] and Decimal(line["qty"]) > 0),
                           Decimal("0"))
        record = {key: item.get(key) for key in fields}
        if is_unassigned:
            record["shop_buyer_id"] = item.get("shop_buyer_id")
            record["receiver_name"] = item.get("receiver_name")
            # 供销单收件人常为空，未归属明细要退到终端买家号来区分每一行（2026-12-12）。
            record["buyer_id"] = item.get("buyer_id")
        result.append({
            **record, "has_customer": item["customer_id"] is not None,
            "refund_deduction": str(deductions.get(item["id"], 0)),
            "counted_amount": str(amount) if amount is not None else None,
            "amount_status": item["amount_status"],
            "amount_basis": "due" if is_supply else "goods",
            "outbound_payable": str(item["pay_amount"]) if not is_supply and item["pay_amount"] is not None else None,
            "outbound_freight": str(item["freight"]) if not is_supply and item["freight"] is not None else None,
            "outbound_discount": str(item["free_amount"]) if not is_supply and item["free_amount"] is not None else None,
            "later_batch": later, "sku_quantity": str(quantity) if quantity is not None else None,
        })
    payload = {"items": result, "total": total, "scoped": owner_ids is not None,
               "missing_created_count": await _missing_board_dates(session, owner_ids)}
    # 待归属的供销明细附上分销商分组，前端画成分组条，点一家只看一家（2026-12-12）。
    if customer_view and is_unassigned and supply_only:
        rows = (await session.execute(
            select(JstShipment).where(
                *_board_date_filters(start, end),
                *_board_filters(owner_ids),
                JstShipment.customer_id.is_(None),
                _supply_shipment_filter(),
            )
        )).scalars().all()
        counted, first, _ = await snapshot_amounts(session, rows)
        payload["distributors"] = await _board_distributors(session, rows, counted, first)
    return payload


async def daily_board(
    session: AsyncSession, *, start: datetime, end: datetime, ranking_user: CurrentUser | None = None,
    sku_status: str = "all", include_rankings: bool = True,
) -> dict:
    """每日出货榜：按源单创建时间归日，待出库计入，作废/取消剔除。

    2026-12-10 主人口径：供销单＝电商渠道供货（分销商在淘宝/抖音/拼多多等店卖，
    向我们要货），这类单不归某个业务员，单独成「供销渠道」一栏按分销商汇总；
    个人榜只算线下批发等自营单，两个口径的张数、金额都分开给。
    """
    owner_ids = await scoped_owner_ids(session, ranking_user) if ranking_user is not None else None
    from app.modules.analytics import performance_snapshot as snapshot

    await _prepare_board_read(session)
    filters = [*_board_date_filters(start, end), *_board_filters(owner_ids, joined_order=True)]
    data = snapshot.current(start, end)
    if data is not None:
        # The ranking uses only scalar fields. Avoid decoding full shipment JSON
        # unless a source identity changed and amounts must be recomputed.
        ship = JstShipment
        rows = (await session.execute(select(
            ship.id, ship.io_id, ship.o_id, ship.q_created, ship.q_currency, ship.status,
            ship.customer_id, ship.order_type, ship.drp_co_id_from, ship.sales_owner_id,
            ship.sales_staff_name, ship.shop_name, ship.shop_id, ship.amount_status,
            ship.pay_amount, ship.freight, ship.free_amount, ship.so_id, ship.buyer_paid_amount,
        ).select_from(_board_source()).where(*filters))).all()
        if any(data.identity.get(r.id) != (r.o_id, r.q_created, r.q_currency) for r in rows):
            data = None
    if data is None:
        rows = (await session.execute(select(JstShipment).select_from(_board_source()).where(*filters))).scalars().all()
        counted_amounts, first_shipments, _ = await snapshot_amounts(session, rows)
    else:
        counted_amounts, first_shipments, _ = snapshot.project_amounts(data, rows)

    reconciled = await _board_reconciled(session, rows)

    def blank(**keys) -> dict:
        return {**keys, "shipment_count": 0, "goods_amount": Decimal("0"),
                "counted_review_count": 0, "pending_count": 0, "anomaly_count": 0, "no_price_count": 0,
                "counted_amount_count": 0, "shops": set(), "staff_titles": set()}

    def bucket_of(row: JstShipment) -> tuple[str, int | None, str | None]:
        """一个人一桶（2026-12-11 主人口径）。

        ① 有 CRM 归属 → 按账号分桶（u:<id>）；
        ② 没账号、但聚水潭单上写了业务员名字 → 按「本名」成桶（n:<本名>）：
           「刘倩倩（主管号）」「刘倩倩（倩倩）」两个工号并成一行，括号里的工号当小字，
           不再让同一个人占两行（2026-12-11 主人要求）；
        ③ 两者都没有 → 未归属桶，永远排最后。
        """
        if row.sales_owner_id is not None:
            return f"u:{row.sales_owner_id}", row.sales_owner_id, None
        name = _text(row.sales_staff_name)
        if name:
            base = sales_base_name(name) or name
            return f"n:{base}", None, base
        return "unassigned", None, None

    def accumulate(bucket: dict, row: JstShipment) -> None:
        bucket["shipment_count"] += 1
        # 未归属桶记下涉及哪些店铺（去重），前端悬浮「未归属」时能一眼看出是哪些店没归人。
        if bucket.get("owner_key") == "unassigned" and row.shop_name:
            bucket["shops"].add(row.shop_name)
        if bucket["owner_key"] != "unassigned":
            label = sales_title_label(row.sales_staff_name)
            if label:
                bucket["staff_titles"].add(label)
        amount = counted_amounts.get(row.id)
        if amount is not None:
            bucket["goods_amount"] += amount
            bucket["counted_amount_count"] += 1
        elif first_shipments.get(row.o_id, row.id) == row.id:
            bucket["no_price_count"] += 1
        # 核价状态计数保留，只作提示，不参与金额（金额口径已改为应付金额）。
        if row.id in reconciled:
            return
        if amount is not None and row.amount_status in (AMOUNT_PENDING, AMOUNT_ANOMALY):
            bucket["counted_review_count"] += 1
        if row.amount_status == AMOUNT_PENDING:
            bucket["pending_count"] += 1
        elif row.amount_status == AMOUNT_ANOMALY:
            bucket["anomaly_count"] += 1

    buckets: dict[str, dict] = {}
    supply_buckets: dict[str, dict] = {}
    unassigned_supply = []
    for r in rows:
        owner_key, owner_id, staff_name = bucket_of(r)
        # 供销单照样算在业务员头上，只是单独成一块展示，不和个人榜混在一起看
        if SUPPLY_KEYWORD not in (r.order_type or ""):
            accumulate(buckets.setdefault(
                owner_key, blank(owner_key=owner_key, sales_owner_id=owner_id, sales_staff_name=staff_name),
            ), r)
            continue
        b = supply_buckets.setdefault(
            owner_key, blank(owner_key=owner_key, sales_owner_id=owner_id, sales_staff_name=staff_name),
        )
        b["shipment_count"] += 1
        if owner_key == "unassigned" and r.shop_name:
            b["shops"].add(r.shop_name)
        if owner_key != "unassigned":
            label = sales_title_label(r.sales_staff_name)
            if label:
                b["staff_titles"].add(label)
        # 金额一单只算首张出库单；后续批次不重复计钱。
        amount = counted_amounts.get(r.id) if first_shipments.get(r.o_id) == r.id else None
        if first_shipments.get(r.o_id) == r.id:
            if amount is None:
                b["no_price_count"] += 1
            else:
                b["goods_amount"] += amount
                b["counted_amount_count"] += 1
        elif r.o_id is None and r.status == "Confirmed":
            b["no_price_count"] += 1
        if owner_key == "unassigned":
            unassigned_supply.append(r)

    distributor_groups = await _board_distributors(session, unassigned_supply, counted_amounts, first_shipments)
    if distributor_groups:
        supply_buckets["unassigned"]["distributors"] = distributor_groups

    uids = [b["sales_owner_id"] for b in {**buckets, **supply_buckets}.values() if b["sales_owner_id"] is not None]
    names = {}
    if uids:
        names = {u.id: u.name for u in (await session.execute(
            select(User).where(_board_ids(session, User.id, uids)))).scalars().all()}

    linked_titles: dict[int, set[str]] = {}
    if uids:
        links = (await session.execute(select(JstSalesLink.user_id, JstSalesLink.jst_name)
                                       .where(_board_ids(session, JstSalesLink.user_id, uids)))).all()
        for user_id, source_name in links:
            title = sales_title_label(source_name)
            if title:
                linked_titles.setdefault(user_id, set()).add(title)

    def rows_of(source: dict[str, dict]) -> list[dict]:
        out = []
        for owner_key, b in source.items():
            owner_id = b["sales_owner_id"]
            staff_name = b["sales_staff_name"]
            account_name = names.get(owner_id)
            titles = set(b["staff_titles"])
            account_title = sales_title_label(account_name)
            if account_title:
                titles.add(account_title)
            if not titles and owner_id is not None:
                titles = linked_titles.get(owner_id, set())
            item = {
                "owner_key": owner_key,
                "sales_owner_id": owner_id,
                "sales_name": sales_base_name(account_name) if owner_id is not None else staff_name,
                "sales_staff_name": staff_name,
                "shipment_count": b["shipment_count"],
                "goods_amount": str(b["goods_amount"]),
                "counted_amount_count": b["counted_amount_count"],
                "counted_review_count": b["counted_review_count"],
                "pending_count": b["pending_count"],
                "anomaly_count": b["anomaly_count"],
                "no_price_count": b["no_price_count"],
            }
            # 未归属桶附上涉及店铺，供前端悬浮查看（2026-12-10 主人要求）。
            if owner_key == "unassigned":
                item["shops"] = sorted(b["shops"])
            if titles:
                item["sales_titles"] = sorted(titles)
            # 未归属的供销桶附上分销商构成，前端显示「23 家分销商 · 290 张」。
            if b.get("distributors"):
                item["distributors"] = b["distributors"]
                item["distributor_count"] = len(b["distributors"])
            out.append(item)
        # 按出货额降序；未归属桶永远排最后，不参与名次
        out.sort(key=lambda x: (x["owner_key"] == "unassigned", -Decimal(x["goods_amount"])))
        return out

    items = rows_of(buckets)
    supply_items = rows_of(supply_buckets)

    total = sum((Decimal(i["goods_amount"]) for i in items), Decimal("0"))
    supply_total = sum((Decimal(i["goods_amount"]) for i in supply_items), Decimal("0"))
    return {
        "items": items,
        "missing_created_count": await _missing_board_dates(session, owner_ids),
        "total_goods_amount": str(total),
        **({"rankings": await _board_rankings(
            session, ranking_user, owner_ids, rows, counted_amounts, first_shipments, sku_status,
        )} if ranking_user is not None and include_rankings else {}),
        "shipment_count": sum(i["shipment_count"] for i in items),
        "supply": {
            "items": supply_items,
            "total_goods_amount": str(supply_total),
            "shipment_count": sum(i["shipment_count"] for i in supply_items),
        },
    }


async def order_reconcile(session: AsyncSession, *, start: datetime, end: datetime) -> dict:
    """订单核账：窗口内非作废出库单按订单分组；货款一单只算一次。"""
    from app.modules.order.model import SalesOrder
    rows = (await session.execute(
        select(JstShipment).where(
            JstShipment.io_date >= start, JstShipment.io_date < end,
            JstShipment.status.notin_(VOID_STATUSES),
        )
    )).scalars().all()
    sums = await _shipment_goods_sums(session, [r.id for r in rows])
    link = await order_link_map(session, [r.o_id for r in rows])
    groups: dict[tuple, dict] = {}
    for r in rows:
        crm = link.get(str(r.o_id)) if r.o_id is not None else None
        key = ("crm", crm[0]) if crm else ("jst", r.shop_id, r.o_id)
        g = groups.setdefault(key, {
            "crm_order_id": crm[0] if crm else None,
            "crm_order_no": crm[1] if crm else None,
            "jst_o_id": r.o_id, "shop_id": r.shop_id,
            "customer_id": r.customer_id, "batch_count": 0,
            "goods_amount": Decimal("0"), "io_ids": [],
        })
        g["batch_count"] += 1
        g["io_ids"].append(r.io_id)
        if r.amount_status == AMOUNT_VERIFIED:
            g["goods_amount"] += sums.get(r.id, Decimal("0"))
        if g["customer_id"] is None and r.customer_id:
            g["customer_id"] = r.customer_id
    order_ids = [g["crm_order_id"] for g in groups.values() if g["crm_order_id"]]
    orders = {}
    if order_ids:
        orders = {o.id: o for o in (await session.execute(
            select(SalesOrder).where(SalesOrder.id.in_(order_ids)))).scalars().all()}
    cids = {g["customer_id"] for g in groups.values() if g["customer_id"]}
    customers = {}
    if cids:
        customers = {c.id: c.name for c in (await session.execute(
            select(Customer).where(Customer.id.in_(cids)))).scalars().all()}
    items = []
    for g in groups.values():
        order = orders.get(g["crm_order_id"]) if g["crm_order_id"] else None
        # 货款单源：CRM 订单总额（Numeric(16,2) 精确列），一单只取一次，与批次数无关
        order_amount = None
        if order is not None:
            order_amount = str(order.total_amount)
        items.append({
            "crm_order_id": g["crm_order_id"], "crm_order_no": g["crm_order_no"],
            "jst_o_id": g["jst_o_id"], "shop_id": g["shop_id"],
            "customer_id": g["customer_id"],
            "customer_name": customers.get(g["customer_id"]),
            "batch_count": g["batch_count"], "io_ids": g["io_ids"],
            "goods_amount": str(g["goods_amount"]),
            "order_amount": order_amount,
            "amount_note": None if order_amount is not None else "未接号 CRM 订单，货款待核",
        })
    items.sort(key=lambda x: -Decimal(x["goods_amount"]))
    return {"items": items}
