"""CRM ↔ MES 业务联调服务（本地可跑，换配置即可连真实 MES）。

只处理 CRM 已核实提交聚水潭、且尚未出库的正式单：
  1. 从 CRM 报价版本 + 聚水潭下单回执生成 MES 发单报文；
  2. 幂等推送并登记 MES 双号映射；
  3. 读取 MES 远端订单 / 物料；
  4. 接收 MES 七类履约状态（订单 5 类 + 发运 2 类），按事件键去重；
  5. 提供本地可查询的 MES 同步状态（不改聚水潭订单快照与状态）。

业务边界：CRM 不替聚水潭改订单/出库/取消，只保存所需 MES 状态与留痕。
"""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import AuditLog, write_audit
from app.core.config import settings
from app.core.errors import AppError, ErrorCode
from app.core.timebase import BUSINESS_TZ
from app.modules.customer.model import Customer
from app.modules.erp.mes_adapter import (
    MesAdapter,
    MesError,
    MesNotFound,
    MesNotConfigured,
    MesRejected,
    MesResultUnknown,
    encode_order_body,
)
from app.modules.erp.mes_model import (
    PLAN_APPROVED,
    PLAN_NOT_REQUIRED,
    PLAN_PENDING,
    PLAN_PUSHED,
    PLAN_STATUS_LABELS,
    PLAN_SUBMITTED,
    MesOrderPlan,
    MesOrderShare,
)
from app.modules.integration.model import ExternalMapping, IntegrationLog
from app.modules.product.model import Sku
from app.modules.quote.model import Quote, QuoteItem, QuoteVersion
from app.modules.order.jst_order_store import JstOrder
from app.modules.shipment.model import JstShipment
from app.modules.user.model import User

MES_SYSTEM = "MES"
MES_LOG_TYPE = "mes"
MES_PROVIDER = "MES"
MES_VERIFIED_ACTION = "jst_order_submission_verified"
MES_QUOTE_ACTIONS = (
    "jst_order_submission_reserved",
    "jst_order_submission_review",
    "jst_order_submission_verified",
    "jst_order_submission_cancelled",
)
PUSHABLE_JST_STATUSES = {
    "WaitPay",
    "WaitConfirm",
    "WaitFConfirm",
    "Confirmed",
    "WaitSend",
    "WaitOuterSent",
}
TERMINAL_JST_STATUSES = {"Cancelled", "SentCancelled", "Delete", "Split", "Merged"}

# MES 回调状态（与 MES apps/integration/crm_outbound.py 一致）。
ORDER_STATUSES = {
    "RECEIVED",
    "PENDING_CONFIRMATION",
    "CONFIRMED",
    "REJECTED",
    "IN_PRODUCTION",
    "DELIVERED",
}
SHIPMENT_STATUSES = {"PARTIALLY_SHIPPED", "SHIPPED"}

ORDER_NO_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")


# ---------------------------------------------------------------- 错误翻译


def mes_error_to_app_error(error: Exception) -> AppError:
    """把传输层错误翻成 CRM 现有业务错误码与 HTTP 状态。"""
    if isinstance(error, MesNotConfigured):
        return AppError(
            ErrorCode.ERP_SYNC_FAILED,
            f"{error}；配置位置：backend/.env",
            422,
        )
    if isinstance(error, MesNotFound):
        return AppError(ErrorCode.NOT_FOUND, f"MES 查无此单：{error}", 404)
    if isinstance(error, MesResultUnknown):
        return AppError(
            ErrorCode.ERP_SYNC_FAILED,
            f"{error}。请按原 CRM 订单号回查 MES；不要直接当成失败后重复建单",
            409,
        )
    if isinstance(error, MesRejected):
        code = getattr(error, "code", None)
        status = (
            409
            if code
            in {
                "IDEMPOTENCY_CONFLICT",
                "CUSTOMER_UNMAPPED",
                "MATERIAL_UNKNOWN",
                "UNIT_MISMATCH",
                "CRM_CONFIGURATION_REQUIRED",
            }
            else 422
            if code == "VALIDATION_ERROR"
            else 502
        )
        suffix = f"（{code}）" if code else ""
        return AppError(ErrorCode.ERP_SYNC_FAILED, f"MES 拒绝了请求：{error}{suffix}", status)
    if isinstance(error, MesError):
        return AppError(ErrorCode.ERP_SYNC_FAILED, f"MES 同步失败：{error}", 502)
    return AppError(ErrorCode.ERP_SYNC_FAILED, f"MES 同步失败：{error}", 502)


def _conflict(message: str) -> AppError:
    return AppError(ErrorCode.STATUS_NOT_ALLOWED, message, 409)


def _invalid(message: str) -> AppError:
    return AppError(ErrorCode.PARAM_ERROR, message, 422)


# ---------------------------------------------------------------- 找正式单


async def _latest_submission(session: AsyncSession, quote_id: int) -> tuple[Any, Any]:
    """与 jst_order_submit.latest_submission 同一口径，避免 import 循环。"""
    row = (
        await session.execute(
            select(AuditLog.action, AuditLog.after_data)
            .where(
                AuditLog.business_type == "quote",
                AuditLog.business_id == quote_id,
                AuditLog.action.in_(MES_QUOTE_ACTIONS),
            )
            .order_by(AuditLog.id.desc())
            .limit(1)
        )
    ).one_or_none()
    return row if row is not None else (None, None)


async def load_active_verified_receipt(
    session: AsyncSession, jst_order_id: int
) -> dict[str, Any]:
    """找到该聚水潭订单对应的、仍然有效的 CRM 正式下单回执。"""
    row = (
        await session.execute(
            select(AuditLog.business_id, AuditLog.after_data)
            .where(
                AuditLog.business_type == "quote",
                AuditLog.action == MES_VERIFIED_ACTION,
                AuditLog.after_data["order_id"].as_string() == str(jst_order_id),
            )
            .order_by(AuditLog.id.desc())
            .limit(1)
        )
    ).one_or_none()
    if row is None:
        raise _conflict("找不到该订单的 CRM 正式下单回执，只有 CRM 已核实的正式单才能推 MES")
    quote_id, receipt = int(row[0]), row[1]
    if not isinstance(receipt, dict):
        raise _conflict("CRM 正式下单回执内容异常，不能推 MES")
    action, active = await _latest_submission(session, quote_id)
    if action != MES_VERIFIED_ACTION or not active or str(active.get("order_id")) != str(jst_order_id):
        raise _conflict("这张单已不是当前有效的 CRM 正式单（可能已取消或已重下），不能推 MES")
    return {**receipt, "quote_id": quote_id}


# ---------------------------------------------------------------- 份额与计划

SHARE_FIELDS = (
    "external_qty",
    "factory_qty",
    "unassigned_qty",
    "factory_stock_qty",
    "factory_production_qty",
)
ZERO = Decimal("0")
FOUR_PLACES = Decimal("0.0001")


def _fmt4(value: Decimal | None) -> str:
    """四位小数字符串；只用于已校验的份额值，不做二次舍入。"""
    return f"{Decimal(value or 0):.4f}"


def _receiving_factory() -> str:
    """当前 MES 连接所绑定的接收厂名称（一期只有一个）。"""
    return (settings.mes_receiving_factory or "").strip() or "默认接收厂"


def _quote_item_code(item: QuoteItem) -> str:
    if item.sku_id:
        return (item.sku_code_snapshot or "").strip()
    return (item.fulfillment_sku_code or "").strip()


def _quote_item_name(item: QuoteItem) -> str:
    return (item.sku_name_snapshot or "").strip()


def _decimal4(value: Any, label: str) -> Decimal:
    """份额一律按 Decimal 解析并拒绝超过四位小数，不静默舍入。"""
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise _invalid(f"{label}不是有效数字") from None
    if not number.is_finite():
        raise _invalid(f"{label}不是有效数字")
    if number != number.quantize(FOUR_PLACES):
        raise _invalid(f"{label}最多保留四位小数")
    return number.quantize(FOUR_PLACES)


async def _load_source(session: AsyncSession, jst_order_id: int) -> dict[str, Any]:
    """读取并核验一张可以进入 MES 待确认队列的正式单来源。"""
    receipt = await load_active_verified_receipt(session, jst_order_id)
    jst_order = await session.get(JstOrder, jst_order_id)
    if jst_order is None:
        raise _conflict("找不到聚水潭订单快照，不能默认按未出库推 MES")
    payload = jst_order.payload if isinstance(jst_order.payload, dict) else {}
    status = str(payload.get("status") or "")
    if (
        status in TERMINAL_JST_STATUSES
        or payload.get("is_split")
        or payload.get("is_merge")
        or payload.get("original_order_id")
    ):
        raise _conflict(
            f"聚水潭订单当前状态/关系为「{status or '未知'}」，拆单、合单或已取消/已出库单不能推 MES"
        )
    if receipt.get("related_ids") or receipt.get("relation"):
        raise _conflict("该 CRM 下单回执存在拆单/合单关联，需人工核对原单和子单后再处理")
    if status not in PUSHABLE_JST_STATUSES:
        raise _conflict(f"聚水潭订单当前状态为「{status or '未知'}」，仅未出库正式单可推 MES")
    confirmed_shipment = await session.scalar(
        select(JstShipment.id)
        .where(JstShipment.o_id == jst_order_id, JstShipment.status == "Confirmed")
        .limit(1)
    )
    if confirmed_shipment is not None:
        raise _conflict("订单已有确认出库记录，不能再推 MES（不能倒推开工）")

    quote_id = receipt["quote_id"]
    version = await session.get(QuoteVersion, receipt.get("version_id"))
    quote = await session.get(Quote, quote_id)
    customer_id = receipt.get("customer_id") or (quote.customer_id if quote else None)
    customer = await session.get(Customer, customer_id) if customer_id else None
    if version is None or quote is None or customer is None:
        raise _conflict("CRM 报价版本、报价或客户不存在，不能推 MES")
    if getattr(customer, "deleted_at", None) is not None:
        raise _conflict("客户档案已删除，不能推 MES")
    if (version.currency or "").upper() != "CNY":
        raise _conflict("仅支持人民币（CNY）订单推 MES")

    order_no = str(receipt.get("so_id") or "").strip()
    if not order_no or len(order_no) > 32 or not ORDER_NO_PATTERN.fullmatch(order_no):
        raise _conflict("CRM 下单编号不符合 MES 订单号规则（仅字母数字下划线短横，最长 32 位）")
    if (jst_order.online_order_no or "").strip() != order_no:
        raise _conflict("聚水潭订单快照的 CRM 下单号与正式回执不一致，不能推 MES")

    items = list(
        (
            await session.execute(
                select(QuoteItem)
                .where(QuoteItem.quote_version_id == version.id)
                .order_by(QuoteItem.id.asc())
            )
        ).scalars().all()
    )
    if not items:
        raise _conflict("报价版本没有可发 MES 的商品行")
    if len(items) > 200:
        raise _conflict("报价原行超过 MES 200 行限制，不能一单直推")

    return {
        "receipt": receipt,
        "jst_order": jst_order,
        "quote": quote,
        "version": version,
        "customer": customer,
        "order_no": order_no,
        "items": items,
        "jst_status": status,
    }


async def _load_order_display(
    session: AsyncSession, jst_order_id: int, receipt: dict[str, Any]
) -> dict[str, Any]:
    """订单已不可推时仍尽量带出原单展示，用于待确认队列的历史/阻塞展示。"""
    jst_order = await session.get(JstOrder, jst_order_id)
    version = await session.get(QuoteVersion, receipt.get("version_id"))
    quote = await session.get(Quote, receipt["quote_id"]) if receipt.get("quote_id") else None
    customer_id = receipt.get("customer_id") or (quote.customer_id if quote else None)
    customer = await session.get(Customer, customer_id) if customer_id else None
    items = []
    if version is not None:
        items = list(
            (
                await session.execute(
                    select(QuoteItem)
                    .where(QuoteItem.quote_version_id == version.id)
                    .order_by(QuoteItem.id.asc())
                )
            ).scalars().all()
        )
    payload = jst_order.payload if jst_order and isinstance(jst_order.payload, dict) else {}
    return {
        "receipt": receipt,
        "jst_order": jst_order,
        "quote": quote,
        "version": version,
        "customer": customer,
        "order_no": str(receipt.get("so_id") or "").strip(),
        "items": items,
        "jst_status": str(payload.get("status") or ""),
    }


async def _load_plan(
    session: AsyncSession, jst_order_id: int, *, for_update: bool = False
) -> MesOrderPlan | None:
    stmt = select(MesOrderPlan).where(MesOrderPlan.jst_order_id == jst_order_id)
    if for_update:
        stmt = stmt.with_for_update()
    return (await session.execute(stmt)).scalars().first()


async def _load_shares(session: AsyncSession, plan_id: int) -> list[MesOrderShare]:
    return list(
        (
            await session.execute(
                select(MesOrderShare)
                .where(MesOrderShare.plan_id == plan_id)
                .order_by(MesOrderShare.line_no.asc(), MesOrderShare.id.asc())
            )
        ).scalars().all()
    )


def _effective_qty(item: QuoteItem, line_no: int) -> Decimal:
    raw = Decimal(item.quantity or 0)
    if not raw.is_finite() or raw <= 0:
        raise _invalid(f"第 {line_no} 行有效应交量必须大于零")
    if raw != raw.quantize(FOUR_PLACES):
        raise _invalid(f"第 {line_no} 行有效应交量最多保留四位小数")
    return raw.quantize(FOUR_PLACES)


def _validate_share_rows(
    items: list[QuoteItem], parsed: dict[int, dict[str, Decimal]]
) -> list[dict[str, Any]]:
    """校验逐原行份额并返回按报价原行顺序排列的标准行。"""
    item_ids = [int(item.id) for item in items]
    if set(parsed) != set(item_ids) or len(parsed) != len(item_ids):
        raise _invalid("必须逐原行填写份额，不能漏行、多行或重复同一原行")
    rows: list[dict[str, Any]] = []
    for line_no, item in enumerate(items, 1):
        item_id = int(item.id)
        effective = _effective_qty(item, line_no)
        values = parsed[item_id]
        for field in SHARE_FIELDS:
            if values[field] < 0:
                raise _invalid(f"第 {line_no} 行{field}不能为负数")
        external = values["external_qty"]
        factory = values["factory_qty"]
        unassigned = values["unassigned_qty"]
        stock = values["factory_stock_qty"]
        production = values["factory_production_qty"]
        total = external + factory + unassigned
        if total != effective:
            label = _quote_item_code(item) or f"第 {line_no} 行"
            raise _invalid(
                f"第 {line_no} 行（{label}）外仓 {_fmt4(external)} + 工厂 {_fmt4(factory)}"
                f" + 待分配 {_fmt4(unassigned)} = {_fmt4(total)}，必须等于有效应交量"
                f" {_fmt4(effective)}"
            )
        if stock + production != factory:
            label = _quote_item_code(item) or f"第 {line_no} 行"
            raise _invalid(
                f"第 {line_no} 行（{label}）工厂现货 {_fmt4(stock)} + 需生产"
                f" {_fmt4(production)} = {_fmt4(stock + production)}，必须等于工厂份额"
                f" {_fmt4(factory)}"
            )
        rows.append(
            {
                "quote_item_id": item_id,
                "line_no": line_no,
                "sku_code": _quote_item_code(item),
                "sku_name": _quote_item_name(item) or None,
                "unit": (item.unit_snapshot or "").strip(),
                "effective_qty": effective,
                "external_qty": external,
                "factory_qty": factory,
                "unassigned_qty": unassigned,
                "factory_stock_qty": stock,
                "factory_production_qty": production,
            }
        )
    return rows


def _parse_share_payload(
    items: list[QuoteItem], lines: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    if not isinstance(lines, list):
        raise _invalid("lines 必须是原行份额列表")
    parsed: dict[int, dict[str, Decimal]] = {}
    for index, line in enumerate(lines, 1):
        if not isinstance(line, dict):
            raise _invalid(f"第 {index} 条份额格式错误")
        try:
            item_id = int(line.get("quote_item_id"))
        except (TypeError, ValueError):
            raise _invalid(f"第 {index} 条份额缺少有效原行标识") from None
        if item_id in parsed:
            raise _invalid(f"原行 {item_id} 重复填写了份额")
        parsed[item_id] = {
            field: _decimal4(line.get(field, 0), f"第 {index} 条份额的 {field}")
            for field in SHARE_FIELDS
        }
    return _validate_share_rows(items, parsed)


def _stored_share_rows(items: list[QuoteItem], shares: list[MesOrderShare]) -> list[dict[str, Any]]:
    if not shares:
        raise _invalid("尚未填写原行份额，请先在待确认队列逐行分配外仓/工厂/待分配")
    parsed: dict[int, dict[str, Decimal]] = {}
    for share in shares:
        item_id = int(share.quote_item_id)
        if item_id in parsed:
            raise _invalid(f"原行 {item_id} 存在重复份额记录")
        parsed[item_id] = {
            field: _decimal4(getattr(share, field), f"原行 {item_id} 的 {field}")
            for field in SHARE_FIELDS
        }
    rows = _validate_share_rows(items, parsed)
    by_item = {share.quote_item_id: share for share in shares}
    for row, item in zip(rows, items):
        share = by_item[int(item.id)]
        if Decimal(share.effective_qty) != row["effective_qty"]:
            raise _conflict(f"第 {row['line_no']} 行份额有效数量与当前报价原行不一致，请重新核对")
        if (share.sku_code or "").strip() != row["sku_code"] or (share.unit or "").strip() != row["unit"]:
            raise _conflict(f"第 {row['line_no']} 行商品编码或单位已变化，请重新核对份额")
    return rows


def _validate_factory_line_identity(row: dict[str, Any]) -> None:
    if row["factory_qty"] <= 0:
        return
    line_no = row["line_no"]
    code = row["sku_code"]
    if not code:
        raise _conflict(f"第 {line_no} 行缺少商品编码，发 MES 前需核实")
    if len(code) > 30:
        raise _conflict(f"第 {line_no} 行商品编码超过 MES 30 位限制")
    unit = row["unit"]
    if not unit:
        raise _conflict(f"第 {line_no} 行报价缺少单位，发 MES 前需核实原行")
    if len(unit) > 16:
        raise _conflict(f"第 {line_no} 行单位超过 MES 16 位限制")


def _validate_plan_ready(
    source: dict[str, Any], plan: MesOrderPlan, shares: list[MesOrderShare]
) -> list[dict[str, Any]]:
    rows = _stored_share_rows(source["items"], shares)
    if plan.promised_date is None:
        raise _invalid("请填写整单交期 promised_date 后再提交审批")
    if isinstance(plan.promised_date, datetime):
        raise _invalid("交期必须是日期（YYYY-MM-DD）")
    if not (plan.receiving_factory or "").strip():
        raise _invalid("接收厂不能为空，请先配置当前 MES 连接绑定的接收厂")
    pending_rows = [row for row in rows if row["unassigned_qty"] > 0]
    if pending_rows:
        first = pending_rows[0]
        suffix = f"等 {len(pending_rows)} 行" if len(pending_rows) > 1 else ""
        raise _invalid(
            f"第 {first['line_no']} 行{suffix}还有待分配量 {_fmt4(first['unassigned_qty'])}，"
            "需全部分配为外仓或工厂份额后才能提交审批"
        )
    for row in rows:
        _validate_factory_line_identity(row)
    return rows


def _plan_snapshot(plan: MesOrderPlan, shares: list[MesOrderShare]) -> dict[str, Any]:
    return {
        "plan_id": plan.id,
        "jst_order_id": plan.jst_order_id,
        "order_no": plan.order_no,
        "quote_id": plan.quote_id,
        "quote_version_id": plan.quote_version_id,
        "status": plan.status,
        "receiving_factory": plan.receiving_factory,
        "promised_date": plan.promised_date.isoformat() if plan.promised_date else None,
        "decision_remark": plan.decision_remark,
        "lines": [
            {
                "quote_item_id": int(share.quote_item_id),
                "line_no": int(share.line_no),
                "sku_code": share.sku_code,
                "unit": share.unit,
                "effective_qty": _fmt4(share.effective_qty),
                "external_qty": _fmt4(share.external_qty),
                "factory_qty": _fmt4(share.factory_qty),
                "unassigned_qty": _fmt4(share.unassigned_qty),
                "factory_stock_qty": _fmt4(share.factory_stock_qty),
                "factory_production_qty": _fmt4(share.factory_production_qty),
            }
            for share in shares
        ],
    }


# ---------------------------------------------------------------- 报文生成


def _check_decimal_places(value: Decimal, places: int, label: str) -> None:
    if not value.is_finite():
        raise _invalid(f"{label}不是有效数字")
    if value != value.quantize(Decimal(1).scaleb(-places)):
        raise _invalid(f"{label}最多保留 {places} 位小数")


async def _assemble_payload(
    session: AsyncSession,
    source: dict[str, Any],
    plan: MesOrderPlan,
    shares: list[MesOrderShare],
) -> dict[str, Any]:
    """按已冻结份额组装 MES 原协议报文；只输出工厂份额大于零的原行。"""
    receipt = source["receipt"]
    jst_order = source["jst_order"]
    quote = source["quote"]
    version = source["version"]
    customer = source["customer"]
    items = source["items"]
    if plan.quote_id != int(quote.id) or plan.quote_version_id != int(version.id):
        raise _conflict("待发计划关联的报价版本已变化，请重新核对原单")
    if plan.order_no != source["order_no"]:
        raise _conflict("待发计划的 CRM 下单号与当前正式回执不一致")
    rows = _validate_plan_ready(source, plan, shares)
    promised_date = plan.promised_date
    if promised_date is None:
        raise _invalid("交期 promised_date 缺失，不能生成 MES 报文")

    if version.invoice_type:
        percent = Decimal(version.invoice_tax_rate or 0)
        if percent < 0 or percent > 100:
            raise _conflict("报价税点超出有效范围")
        tax_rate = (percent / Decimal(100)).quantize(Decimal("0.000001"))
    else:
        tax_rate = Decimal(0)
    if tax_rate < 0 or tax_rate > 1:
        raise _conflict("报价税点超出 MES 可接受范围")
    price_mode = "TAX_INCLUSIVE" if version.price_includes_tax else "TAX_EXCLUSIVE"

    lines: list[dict[str, Any]] = []
    for item, share_row in zip(items, rows):
        if share_row["factory_qty"] <= 0:
            continue
        _validate_factory_line_identity(share_row)
        line_no = len(lines) + 1
        code = share_row["sku_code"]
        sku_id = item.sku_id or item.fulfillment_sku_id
        sku = await session.get(Sku, sku_id) if sku_id else None
        unit = share_row["unit"]
        name = (share_row["sku_name"] or (sku.name if sku else None) or code).strip()
        if len(name) > 200:
            raise _conflict(f"第 {line_no} 行品名超过 MES 200 位限制")
        quantity = Decimal(share_row["factory_qty"])
        _check_decimal_places(quantity, 4, f"第 {line_no} 行工厂数量")
        if quantity <= 0:
            raise _conflict(f"第 {line_no} 行工厂份额必须大于零")
        price = Decimal(item.quoted_price or 0)
        _check_decimal_places(price, 6, f"第 {line_no} 行单价")
        if price < 0:
            raise _conflict(f"第 {line_no} 行单价不能为负数")
        lines.append(
            {
                "crm_line_id": int(item.id),
                "line_no": line_no,
                "sku_code": code,
                "sku_name": name,
                "unit": unit,
                "qty": f"{quantity:.4f}",
                "unit_price": f"{price:.6f}",
                "tax_rate": f"{tax_rate:.6f}",
                "price_mode": price_mode,
                "promised_date": promised_date.isoformat(),
                "remark": str(item.remark or "")[:2000],
            }
        )

    if not lines:
        raise _conflict("该订单全部为外仓或待分配份额，没有工厂份额，不需要推送 MES")
    if len(lines) > 200:
        raise _conflict("工厂份额原行超过 MES 200 行限制")

    ordered_at = jst_order.ordered_at
    if ordered_at is None:
        raise _conflict("聚水潭订单快照缺少下单时间，不能推 MES")
    if ordered_at.tzinfo is None:
        ordered_at = ordered_at.replace(tzinfo=BUSINESS_TZ)
    order_remark = f"CRM报价 {quote.quote_no} 第{version.version_no}版"
    if version.remark:
        order_remark += f"；{version.remark}"
    customer_name = (customer.name or "").strip()
    if not customer_name:
        raise _conflict("客户名称不能为空，不能推 MES")
    tax_no = (customer.tax_no or "").strip()
    if len(tax_no) > 100:
        raise _conflict("客户税号超过 MES 100 位限制")

    order_no = source["order_no"]
    return {
        "order_no": order_no,
        "order_version": 1,
        "idempotency_key": f"{order_no}#1",
        "order_date": ordered_at.astimezone(BUSINESS_TZ).isoformat(),
        "currency": "CNY",
        "payment_terms": str(version.payment_terms or "")[:300],
        "remark": order_remark[:2000],
        "customer": {
            "crm_customer_id": int(customer.id),
            "name": customer_name[:200],
            "tax_no": tax_no,
        },
        "lines": lines,
    }


async def build_order_payload(
    session: AsyncSession,
    jst_order_id: int,
    *,
    promised_date: date | None = None,
) -> dict[str, Any]:
    """读取已审批冻结的原行份额并生成 MES 接单报文。

    没有先完成逐行份额核对与主管审批的订单，不能生成或推送报文。
    """
    source = await _load_source(session, jst_order_id)
    plan = await _load_plan(session, jst_order_id)
    if plan is None:
        raise _conflict("请先在 MES 待确认队列填写份额并提交主管审批，不能直接推送")
    if plan.status not in (PLAN_APPROVED, PLAN_PUSHED):
        label = PLAN_STATUS_LABELS.get(plan.status, plan.status)
        raise _conflict(f"MES 份额尚未审批通过（当前：{label}），不能推 MES")
    if promised_date is not None:
        if isinstance(promised_date, datetime):
            raise _invalid("交期 promised_date 必须是日期（YYYY-MM-DD）")
        if plan.promised_date is None or plan.promised_date != promised_date:
            raise _invalid("交期已由审批通过的份额计划固定，不能用推单参数改写")
    shares = await _load_shares(session, plan.id)
    return await _assemble_payload(session, source, plan, shares)


# ---------------------------------------------------------------- 待确认队列与审批


async def save_plan(
    session: AsyncSession,
    *,
    jst_order_id: int,
    promised_date: date | None,
    lines: list[dict[str, Any]],
    operator_id: int | None,
    ip: str | None = None,
) -> MesOrderPlan:
    """保存待确认份额草稿；已提交或已通过的计划不能原地修改。"""
    await session.execute(
        select(JstOrder.order_id)
        .where(JstOrder.order_id == jst_order_id)
        .with_for_update()
    )
    source = await _load_source(session, jst_order_id)
    if isinstance(promised_date, datetime) or (
        promised_date is not None and not isinstance(promised_date, date)
    ):
        raise _invalid("交期 promised_date 必须是日期（YYYY-MM-DD）")
    rows = _parse_share_payload(source["items"], lines)
    plan = await _load_plan(session, jst_order_id, for_update=True)
    if plan is not None and plan.status != PLAN_PENDING:
        label = PLAN_STATUS_LABELS.get(plan.status, plan.status)
        raise _conflict(f"当前分享计划状态为「{label}」，不能修改；需退回后才能重新确认")
    if plan is None:
        plan = MesOrderPlan(
            jst_order_id=jst_order_id,
            quote_id=int(source["quote"].id),
            quote_version_id=int(source["version"].id),
            order_no=source["order_no"],
            status=PLAN_PENDING,
            receiving_factory=_receiving_factory(),
        )
        session.add(plan)
        await session.flush()
    else:
        if (
            plan.quote_id != int(source["quote"].id)
            or plan.quote_version_id != int(source["version"].id)
            or plan.order_no != source["order_no"]
        ):
            raise _conflict("订单对应报价版本已变化，请刷新待确认队列后重新确认")
        plan.receiving_factory = _receiving_factory()
    plan.promised_date = promised_date
    plan.decision_remark = None
    await session.execute(delete(MesOrderShare).where(MesOrderShare.plan_id == plan.id))
    for row in rows:
        session.add(MesOrderShare(plan_id=plan.id, **row))
    await session.flush()
    shares = await _load_shares(session, plan.id)
    await write_audit(
        session,
        operator_id=operator_id,
        action="mes_allocation_saved",
        business_type="order",
        business_id=jst_order_id,
        after=_plan_snapshot(plan, shares),
        ip=ip,
    )
    await session.commit()
    return plan


async def submit_plan(
    session: AsyncSession,
    *,
    jst_order_id: int,
    operator_id: int | None,
    ip: str | None = None,
) -> MesOrderPlan:
    """份额交主管审批；提交后份额与交期锁定。"""
    await session.execute(
        select(JstOrder.order_id)
        .where(JstOrder.order_id == jst_order_id)
        .with_for_update()
    )
    source = await _load_source(session, jst_order_id)
    plan = await _load_plan(session, jst_order_id, for_update=True)
    if plan is None:
        raise _conflict("请先填写并保存原行份额，再提交审批")
    if plan.status != PLAN_PENDING:
        label = PLAN_STATUS_LABELS.get(plan.status, plan.status)
        raise _conflict(f"当前分享计划状态为「{label}」，不能重复提交审批")
    shares = await _load_shares(session, plan.id)
    _validate_plan_ready(source, plan, shares)
    now = datetime.now(UTC)
    plan.status = PLAN_SUBMITTED
    plan.submitted_by = operator_id
    plan.submitted_at = now
    plan.approved_by = None
    plan.approved_at = None
    plan.decision_remark = None
    plan.request_payload = None
    plan.request_bytes = None
    plan.request_digest = None
    plan.pushed_at = None
    await write_audit(
        session,
        operator_id=operator_id,
        action="mes_allocation_submitted",
        business_type="order",
        business_id=jst_order_id,
        after=_plan_snapshot(plan, shares),
        ip=ip,
    )
    await session.commit()
    return plan


async def reject_plan(
    session: AsyncSession,
    *,
    jst_order_id: int,
    remark: str,
    operator_id: int | None,
    ip: str | None = None,
) -> MesOrderPlan:
    """主管退回份额，退回后回到待确认可编辑。"""
    text = (remark or "").strip()
    if not text:
        raise _invalid("退回时必须填写原因")
    if len(text) > 500:
        raise _invalid("退回原因最多 500 字")
    plan = await _load_plan(session, jst_order_id, for_update=True)
    if plan is None:
        raise AppError(ErrorCode.NOT_FOUND, "待确认份额不存在", 404)
    if plan.status != PLAN_SUBMITTED:
        label = PLAN_STATUS_LABELS.get(plan.status, plan.status)
        raise _conflict(f"当前分享计划状态为「{label}」，只有待审批计划可退回")
    plan.status = PLAN_PENDING
    plan.decision_remark = text
    plan.approved_by = None
    plan.approved_at = None
    plan.request_payload = None
    plan.request_bytes = None
    plan.request_digest = None
    plan.pushed_at = None
    shares = await _load_shares(session, plan.id)
    await write_audit(
        session,
        operator_id=operator_id,
        action="mes_allocation_rejected",
        business_type="order",
        business_id=jst_order_id,
        after={**_plan_snapshot(plan, shares), "decision_remark": text},
        ip=ip,
    )
    await session.commit()
    return plan


async def approve_plan(
    session: AsyncSession,
    *,
    jst_order_id: int,
    operator_id: int | None,
    ip: str | None = None,
) -> MesOrderPlan:
    """主管审批通过：冻结原行份额和 MES 原始字节，后续只按这一份报文投递。"""
    await session.execute(
        select(JstOrder.order_id)
        .where(JstOrder.order_id == jst_order_id)
        .with_for_update()
    )
    source = await _load_source(session, jst_order_id)
    plan = await _load_plan(session, jst_order_id, for_update=True)
    if plan is None:
        raise AppError(ErrorCode.NOT_FOUND, "待确认份额不存在", 404)
    if plan.status != PLAN_SUBMITTED:
        label = PLAN_STATUS_LABELS.get(plan.status, plan.status)
        raise _conflict(f"当前分享计划状态为「{label}」，只有待审批计划可通过")
    shares = await _load_shares(session, plan.id)
    _validate_plan_ready(source, plan, shares)
    has_factory = any(Decimal(share.factory_qty or 0) > 0 for share in shares)
    now = datetime.now(UTC)
    if has_factory:
        payload = await _assemble_payload(session, source, plan, shares)
        raw = encode_order_body(payload)
        plan.request_payload = payload
        plan.request_bytes = raw
        plan.request_digest = hashlib.sha256(raw).hexdigest()
        plan.status = PLAN_APPROVED
    else:
        plan.request_payload = None
        plan.request_bytes = None
        plan.request_digest = None
        plan.status = PLAN_NOT_REQUIRED
    plan.approved_by = operator_id
    plan.approved_at = now
    plan.decision_remark = None
    plan.pushed_at = None
    await write_audit(
        session,
        operator_id=operator_id,
        action="mes_allocation_approved",
        business_type="order",
        business_id=jst_order_id,
        after={
            **_plan_snapshot(plan, shares),
            "needs_push": has_factory,
            "request_digest": plan.request_digest,
        },
        ip=ip,
    )
    await session.commit()
    return plan


# ---------------------------------------------------------------- 映射与日志


async def _find_mapping(session: AsyncSession, jst_order_id: int) -> ExternalMapping | None:
    return (
        await session.execute(
            select(ExternalMapping)
            .where(
                ExternalMapping.system_type == MES_SYSTEM,
                ExternalMapping.business_type == "order",
                ExternalMapping.internal_id == jst_order_id,
            )
            .order_by(ExternalMapping.id.asc())
        )
    ).scalars().first()


async def _latest_outbound_log(session: AsyncSession, jst_order_id: int) -> IntegrationLog | None:
    return (
        await session.execute(
            select(IntegrationLog)
            .where(
                IntegrationLog.integration_type == MES_LOG_TYPE,
                IntegrationLog.direction == "outbound",
                IntegrationLog.business_type == "order",
                IntegrationLog.business_id == jst_order_id,
            )
            .order_by(IntegrationLog.id.desc())
            .limit(1)
        )
    ).scalars().first()


async def _latest_inflight_log(session: AsyncSession, jst_order_id: int) -> IntegrationLog | None:
    return (
        await session.execute(
            select(IntegrationLog)
            .where(
                IntegrationLog.integration_type == MES_LOG_TYPE,
                IntegrationLog.direction == "outbound",
                IntegrationLog.business_type == "order",
                IntegrationLog.business_id == jst_order_id,
                IntegrationLog.status.in_(("sending", "unknown")),
            )
            .order_by(IntegrationLog.id.desc())
            .limit(1)
        )
    ).scalars().first()


def _bind_mapping(
    session: AsyncSession,
    mapping: ExternalMapping | None,
    *,
    jst_order_id: int,
    mes_order_id: str,
    document_no: str,
    now: datetime,
) -> ExternalMapping:
    if mapping is None:
        mapping = ExternalMapping(
            system_type=MES_SYSTEM,
            business_type="order",
            internal_id=jst_order_id,
            external_id=mes_order_id,
            external_code=document_no,
            last_sync_at=now,
        )
        session.add(mapping)
    else:
        mapping.external_id = mes_order_id
        mapping.external_code = document_no
        mapping.last_sync_at = now
    return mapping


# ---------------------------------------------------------------- 推单


def _validate_remote_matches_payload(remote: dict[str, Any], payload: dict[str, Any]) -> None:
    """回查恢复时核对 MES 上的订单号与原行数量，不能只看有单号就认领。"""
    remote_order_no = str(remote.get("order_no") or "").strip()
    if remote_order_no and remote_order_no != payload["order_no"]:
        raise _conflict(
            f"MES 回查订单号不一致（CRM：{payload['order_no']}，MES：{remote_order_no}），需人工核对"
        )
    remote_lines = remote.get("lines")
    if not isinstance(remote_lines, list) or not remote_lines:
        return
    remote_qty: dict[int, Decimal] = {}
    for line in remote_lines:
        if not isinstance(line, dict) or line.get("crm_line_id") is None:
            continue
        try:
            crm_line_id = int(line["crm_line_id"])
            qty = Decimal(str(line.get("qty") or "0"))
        except (TypeError, ValueError, InvalidOperation):
            raise _conflict("MES 回查原行格式异常，需人工核对") from None
        remote_qty[crm_line_id] = qty
    if not remote_qty:
        return
    expected = {
        int(line["crm_line_id"]): Decimal(str(line["qty"])) for line in payload["lines"]
    }
    if set(remote_qty) != set(expected):
        raise _conflict("MES 回查原行与 CRM 审批冻结的工厂份额原行不一致，需人工核对")
    for crm_line_id, qty in expected.items():
        if remote_qty[crm_line_id] != qty:
            raise _conflict(
                f"MES 回查原行 {crm_line_id} 数量为 {remote_qty[crm_line_id]}，"
                f"与 CRM 审批工厂份额 {qty} 不一致，需人工核对"
            )


async def push_order(
    session: AsyncSession,
    *,
    jst_order_id: int,
    promised_date: date | None = None,
    adapter: MesAdapter | None = None,
) -> dict[str, Any]:
    """推送一张已完成份额核对、主管审批且未出库的正式单到 MES。

    没有审批通过的分享计划时拒绝；发送正文使用审批通过时冻结的原始字节，
    同一订单的重复请求先查本地映射，结果未知时按原订单号回查 MES。
    """
    adapter = adapter or MesAdapter()
    # 序列化同一订单的并发推送；SQLite 忽略 FOR UPDATE，生产 PostgreSQL 生效。
    jst_order = (
        await session.execute(
            select(JstOrder)
            .where(JstOrder.order_id == jst_order_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalars().first()
    if jst_order is None:
        raise _conflict("找不到聚水潭订单快照，不能推 MES")

    plan = await _load_plan(session, jst_order_id, for_update=True)
    mapping = await _find_mapping(session, jst_order_id)
    if mapping is not None and (mapping.external_id or "").strip():
        if plan is not None and plan.status != PLAN_PUSHED:
            plan.status = PLAN_PUSHED
            plan.pushed_at = plan.pushed_at or datetime.now(UTC)
            await session.commit()
        latest = await _latest_outbound_log(session, jst_order_id)
        response = latest.response_data if latest is not None and isinstance(latest.response_data, dict) else {}
        return {
            "pushed": False,
            "already_pushed": True,
            "recovered": False,
            "order_no": jst_order.online_order_no or "",
            "mes_order_id": mapping.external_id,
            "document_no": mapping.external_code,
            "state": response.get("state"),
            "replayed": False,
            "message": "订单已推送 MES，已返回原 MES 单号，不重复建单",
        }

    if plan is None:
        raise _conflict("请先在 MES 待确认队列填写原行份额，并经主管审批通过后再推送")
    if plan.status == PLAN_NOT_REQUIRED:
        raise _conflict("该订单全部为外仓或待分配份额，没有工厂份额，无需推送 MES")
    if plan.status not in (PLAN_APPROVED, PLAN_PUSHED):
        label = PLAN_STATUS_LABELS.get(plan.status, plan.status)
        raise _conflict(f"MES 份额尚未审批通过（当前：{label}），不能推送")

    payload = await build_order_payload(session, jst_order_id, promised_date=promised_date)
    if isinstance(plan.request_payload, dict):
        if plan.request_payload != payload:
            raise _conflict("审批冻结的 MES 报文与当前份额不一致，请退回后重新审批")
        payload = plan.request_payload
    raw_body = bytes(plan.request_bytes) if plan.request_bytes else None
    if raw_body is not None:
        digest = hashlib.sha256(raw_body).hexdigest()
        if plan.request_digest and digest != plan.request_digest:
            raise _conflict("审批冻结的 MES 报文摘要不一致，拒绝发送，请重新审批")
    else:
        raw_body = encode_order_body(payload)
        plan.request_payload = payload
        plan.request_bytes = raw_body
        plan.request_digest = hashlib.sha256(raw_body).hexdigest()
        await session.flush()

    now = datetime.now(UTC)
    # 上次结果未知：按 AGENTS 规则先按原订单号回查，找回就不重复推。
    inflight = await _latest_inflight_log(session, jst_order_id)
    if inflight is not None:
        try:
            remote = await adapter.get_sales_order(order_no=payload["order_no"])
        except MesNotFound:
            remote = None  # 明确未落单，下面用同一幂等键重推
        except MesNotConfigured:
            raise
        except MesRejected as error:
            raise error
        except MesResultUnknown:
            raise
        if remote is not None:
            _validate_remote_matches_payload(remote, payload)
            mes_order_id = str(remote.get("mes_order_id") or "").strip()
            if not mes_order_id:
                raise MesResultUnknown("MES 回查响应缺少 mes_order_id，无法确认是否已落单")
            _bind_mapping(
                session,
                mapping,
                jst_order_id=jst_order_id,
                mes_order_id=mes_order_id,
                document_no=str(remote.get("document_no") or ""),
                now=now,
            )
            inflight.status = "success"
            inflight.error_message = None
            inflight.response_data = {
                **(inflight.response_data or {}),
                "processing_status": "success",
                "recovered_by_query": True,
                "mes_order_id": mes_order_id,
                "document_no": str(remote.get("document_no") or ""),
                "state": str(remote.get("state") or ""),
            }
            plan.status = PLAN_PUSHED
            plan.pushed_at = now
            await session.commit()
            return {
                "pushed": True,
                "already_pushed": False,
                "recovered": True,
                "order_no": payload["order_no"],
                "mes_order_id": mes_order_id,
                "document_no": str(remote.get("document_no") or ""),
                "state": str(remote.get("state") or ""),
                "replayed": False,
                "message": "上次推单结果未知，已按原订单号从 MES 找回并登记，未重复建单",
            }

    log = IntegrationLog(
        integration_type=MES_LOG_TYPE,
        provider=MES_PROVIDER,
        direction="outbound",
        business_type="order",
        business_id=jst_order_id,
        request_data=payload,
        status="sending",
        response_data={
            "processing_status": "sending",
            "request_key": payload["idempotency_key"],
            "order_no": payload["order_no"],
        },
    )
    session.add(log)
    await session.flush()

    try:
        result = await adapter.push_sales_order(payload, raw_body=raw_body)
    except MesRejected as error:
        log.status = "failed"
        log.error_message = str(error)
        log.response_data = {
            **(log.response_data or {}),
            "processing_status": "failed",
            "code": getattr(error, "code", None),
            "status_code": getattr(error, "status_code", None),
        }
        await session.commit()
        raise
    except MesResultUnknown as error:
        log.status = "unknown"
        log.error_message = str(error)
        log.response_data = {**(log.response_data or {}), "processing_status": "unknown"}
        await session.commit()
        raise
    except MesNotConfigured as error:
        log.status = "skipped"
        log.error_message = str(error)
        log.response_data = {**(log.response_data or {}), "processing_status": "skipped"}
        await session.commit()
        raise
    except Exception as error:
        log.status = "unknown"
        log.error_message = str(error)
        log.response_data = {**(log.response_data or {}), "processing_status": "unknown"}
        await session.commit()
        raise

    _bind_mapping(
        session,
        mapping,
        jst_order_id=jst_order_id,
        mes_order_id=result["mes_order_id"],
        document_no=result["document_no"],
        now=now,
    )
    log.status = "success"
    log.error_message = None
    log.response_data = {
        **(log.response_data or {}),
        "processing_status": "success",
        "mes_order_id": result["mes_order_id"],
        "document_no": result["document_no"],
        "state": result["state"],
        "replayed": result["replayed"],
    }
    plan.status = PLAN_PUSHED
    plan.pushed_at = now
    await session.commit()
    return {
        "pushed": True,
        "already_pushed": False,
        "recovered": False,
        "order_no": payload["order_no"],
        "mes_order_id": result["mes_order_id"],
        "document_no": result["document_no"],
        "state": result["state"],
        "replayed": result["replayed"],
        "message": "已推送 MES 并登记双号映射",
    }


# ---------------------------------------------------------------- 查询


async def query_order(
    session: AsyncSession,
    *,
    jst_order_id: int,
    adapter: MesAdapter | None = None,
) -> dict[str, Any]:
    """向 MES 实时查询已推送订单的当前受理/履约进度。"""
    mapping = await _find_mapping(session, jst_order_id)
    if mapping is None or not (mapping.external_id or "").strip():
        raise AppError(ErrorCode.NOT_FOUND, "该订单尚未推送 MES，没有可查询的 MES 单号", 404)
    jst_order = await session.get(JstOrder, jst_order_id)
    order_no = (jst_order.online_order_no or "").strip() if jst_order else ""
    if not order_no:
        raise _conflict("订单缺少 CRM 下单号，无法向 MES 查单")
    adapter = adapter or MesAdapter()
    remote = await adapter.get_sales_order(order_no=order_no)
    mapping.last_sync_at = datetime.now(UTC)
    await session.commit()
    return remote


async def fetch_materials(
    *,
    page: int = 1,
    page_size: int = 100,
    published_after: str | None = None,
    adapter: MesAdapter | None = None,
) -> dict[str, Any]:
    adapter = adapter or MesAdapter()
    return await adapter.fetch_materials(
        page=page,
        page_size=page_size,
        published_after=published_after,
    )


# ---------------------------------------------------------------- MES 回调


def _mes_event_key(event_id: str) -> str:
    raw = f"mes:{event_id}"
    if len(raw) <= 64:
        return raw
    return hashlib.sha256(event_id.encode("utf-8")).hexdigest()


async def _processed_event(session: AsyncSession, event_key: str) -> IntegrationLog | None:
    return (
        await session.execute(
            select(IntegrationLog)
            .where(
                IntegrationLog.integration_type == MES_LOG_TYPE,
                IntegrationLog.direction == "inbound",
                IntegrationLog.status == "success",
                IntegrationLog.event_key == event_key,
            )
            .order_by(IntegrationLog.id.desc())
            .limit(1)
        )
    ).scalars().first()


def _validate_shipment(shipment: Any, status: str) -> dict[str, Any]:
    if not isinstance(shipment, dict):
        raise AppError(ErrorCode.PARAM_ERROR, "发货状态回调缺少 shipment", 400)
    mes_shipment_id = str(shipment.get("mes_shipment_id") or "").strip()
    document_no = str(shipment.get("document_no") or "").strip()
    dispatched_at = str(shipment.get("dispatched_at") or "").strip()
    lines = shipment.get("lines")
    if not mes_shipment_id or not document_no or not dispatched_at or not isinstance(lines, list) or not lines:
        raise AppError(ErrorCode.PARAM_ERROR, "发货状态回调 shipment 缺少发运单号、时间或明细", 400)
    normalized_lines: list[dict[str, Any]] = []
    for index, line in enumerate(lines, 1):
        if not isinstance(line, dict):
            raise AppError(ErrorCode.PARAM_ERROR, f"发货回调第 {index} 行格式错误", 400)
        try:
            crm_line_id = int(line.get("crm_line_id"))
            qty = Decimal(str(line.get("qty")))
        except Exception:
            raise AppError(ErrorCode.PARAM_ERROR, f"发货回调第 {index} 行数量/行标识无效", 400) from None
        if crm_line_id < 1 or not qty.is_finite() or qty <= 0:
            raise AppError(ErrorCode.PARAM_ERROR, f"发货回调第 {index} 行数量/行标识无效", 400)
        if qty != qty.quantize(Decimal("0.0001")):
            raise AppError(ErrorCode.PARAM_ERROR, f"发货回调第 {index} 行数量最多四位小数", 400)
        normalized_lines.append({"crm_line_id": crm_line_id, "qty": f"{qty:.4f}"})
    return {
        "mes_shipment_id": mes_shipment_id,
        "document_no": document_no,
        "dispatched_at": dispatched_at,
        "carrier_name": shipment.get("carrier_name"),
        "tracking_no": shipment.get("tracking_no"),
        "lines": normalized_lines,
    }


async def apply_mes_webhook(
    session: AsyncSession,
    *,
    event_type: Literal["order", "shipment"],
    payload: dict[str, Any],
) -> dict[str, Any]:
    """处理 MES 回调，返回顶层 `result: accepted|duplicate`。

    - 成功或重复都返回 200；MES 只认这两种；
    - 未知订单/编号不一致返回 4xx，并留日志，让 MES 标为待人工处理而不静默丢。
    """
    if str(payload.get("source") or "").upper() != "MES":
        raise AppError(ErrorCode.PARAM_ERROR, "回调来源不是 MES", 400)
    event_id = str(payload.get("event_id") or "").strip()
    order_no = str(payload.get("order_no") or "").strip()
    erp_order_id = str(payload.get("erp_order_id") or "").strip()
    status = str(payload.get("status") or "").strip().upper()
    if not event_id or not order_no or not erp_order_id or not status:
        raise AppError(ErrorCode.PARAM_ERROR, "MES 回调缺少 event_id/order_no/erp_order_id/status", 400)
    allowed = ORDER_STATUSES if event_type == "order" else SHIPMENT_STATUSES
    if status not in allowed:
        raise AppError(ErrorCode.PARAM_ERROR, f"MES 订单/发货回调状态不支持：{status}", 400)
    shipment = _validate_shipment(payload.get("shipment"), status) if event_type == "shipment" else None

    event_key = _mes_event_key(event_id)
    prior = await _processed_event(session, event_key)
    if prior is not None:
        return {
            "result": "duplicate",
            "message": "该 MES 事件已处理过",
            "event_key": event_key,
        }

    mapping = (
        await session.execute(
            select(ExternalMapping).where(
                ExternalMapping.system_type == MES_SYSTEM,
                ExternalMapping.business_type == "order",
                ExternalMapping.external_id == erp_order_id,
            )
        )
    ).scalars().first()
    event_data = {
        "source": "MES",
        "event_id": event_id,
        "order_no": order_no,
        "erp_order_id": erp_order_id,
        "status": status,
        "remark": payload.get("remark"),
        "shipment": payload.get("shipment") if event_type == "shipment" else None,
    }
    now = datetime.now(UTC)
    if mapping is None:
        session.add(
            IntegrationLog(
                integration_type=MES_LOG_TYPE,
                provider=MES_PROVIDER,
                direction="inbound",
                business_type="order",
                event_key=event_key,
                status="unmatched",
                error_message=f"MES 回调找不到外部订单号 {erp_order_id} 对应的 CRM 推送映射",
                request_data=event_data,
                response_data={
                    "event_key": event_key,
                    "processing_status": "unmatched",
                    "event_type": event_type,
                    "order_no": order_no,
                    "erp_order_id": erp_order_id,
                },
            )
        )
        await session.commit()
        raise AppError(
            ErrorCode.NOT_FOUND,
            f"MES 回调找不到外部订单号 {erp_order_id} 对应的 CRM 订单；事件已留存待处理",
            404,
        )

    jst_order = await session.get(JstOrder, int(mapping.internal_id))
    if jst_order is None:
        raise AppError(ErrorCode.NOT_FOUND, "MES 映射指向的聚水潭订单快照不存在", 404)
    if (jst_order.online_order_no or "").strip() != order_no:
        session.add(
            IntegrationLog(
                integration_type=MES_LOG_TYPE,
                provider=MES_PROVIDER,
                direction="inbound",
                business_type="order",
                business_id=int(mapping.internal_id),
                event_key=event_key,
                status="conflict",
                error_message="MES 回调的 order_no 与映射订单不一致",
                request_data=event_data,
                response_data={
                    "event_key": event_key,
                    "processing_status": "conflict",
                    "event_type": event_type,
                    "order_no": order_no,
                    "erp_order_id": erp_order_id,
                    "mapped_order_no": jst_order.online_order_no,
                },
            )
        )
        await session.commit()
        raise _conflict(
            f"CRM 订单号 {order_no} 与 MES 单号 {erp_order_id} 指向的订单不一致，拒绝改写"
        )

    # 锁订单行串行处理同一订单回调，防止并发重复插成功事件。
    await session.execute(
        select(JstOrder.order_id)
        .where(JstOrder.order_id == int(mapping.internal_id))
        .with_for_update()
    )
    prior = await _processed_event(session, event_key)
    if prior is not None:
        return {"result": "duplicate", "message": "该 MES 事件已处理过", "event_key": event_key}

    session.add(
        IntegrationLog(
            integration_type=MES_LOG_TYPE,
            provider=MES_PROVIDER,
            direction="inbound",
            business_type="order",
            business_id=int(mapping.internal_id),
            event_key=event_key,
            status="success",
            request_data=event_data,
            response_data={
                "event_key": event_key,
                "event_id": event_id,
                "processing_status": "processed",
                "event_type": event_type,
                "order_no": order_no,
                "erp_order_id": erp_order_id,
                "status": status,
                "remark": payload.get("remark"),
                "shipment": shipment,
                "received_at": now.isoformat(),
            },
        )
    )
    mapping.last_sync_at = now
    await session.commit()
    return {
        "result": "accepted",
        "message": "MES 状态已记录",
        "event_key": event_key,
        "order_id": int(mapping.internal_id),
    }


# ---------------------------------------------------------------- 待确认队列查询


def _has_permission(user: Any, code: str) -> bool:
    return "admin" in (getattr(user, "roles", None) or []) or user.has(code)


def approval_denial(user: Any, plan: MesOrderPlan) -> str | None:
    """审批资格检查：主管/管理员；非管理员不能审批自己提交的份额。"""
    roles = set(getattr(user, "roles", None) or [])
    if "admin" in roles:
        return None
    if "sales_manager" not in roles:
        return "仅销售主管或管理员可审批 MES 待发份额"
    if plan.submitted_by is not None and int(plan.submitted_by) == int(user.id):
        return "不能审批自己提交的份额，请由其他销售主管或管理员审批"
    return None


def _status_label(status: str) -> str:
    return PLAN_STATUS_LABELS.get(status, status)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _share_totals(shares: list[MesOrderShare], items: list[QuoteItem] | None = None) -> dict[str, str]:
    if shares:
        external = sum((Decimal(s.external_qty or 0) for s in shares), ZERO)
        factory = sum((Decimal(s.factory_qty or 0) for s in shares), ZERO)
        unassigned = sum((Decimal(s.unassigned_qty or 0) for s in shares), ZERO)
        stock = sum((Decimal(s.factory_stock_qty or 0) for s in shares), ZERO)
        production = sum((Decimal(s.factory_production_qty or 0) for s in shares), ZERO)
        effective = sum((Decimal(s.effective_qty or 0) for s in shares), ZERO)
    else:
        effective = sum(
            (Decimal(item.quantity or 0) for item in (items or [])), ZERO
        )
        # 未保存份额的待确认单，默认全部视为待分配，不能显示成 0。
        external = factory = stock = production = ZERO
        unassigned = effective
    return {
        "effective_qty": _fmt4(effective),
        "external_qty": _fmt4(external),
        "factory_qty": _fmt4(factory),
        "unassigned_qty": _fmt4(unassigned),
        "factory_stock_qty": _fmt4(stock),
        "factory_production_qty": _fmt4(production),
    }


def _push_summary(log: IntegrationLog | None) -> dict[str, Any] | None:
    if log is None:
        return None
    data = log.response_data if isinstance(log.response_data, dict) else {}
    return {
        "status": log.status,
        "message": log.error_message,
        "created_at": _iso(getattr(log, "created_at", None)),
        "state": data.get("state"),
        "mes_order_id": data.get("mes_order_id"),
        "document_no": data.get("document_no"),
        "recovered_by_query": bool(data.get("recovered_by_query")),
    }


def _queue_entry(
    *,
    jst_order_id: int,
    context: dict[str, Any],
    plan: MesOrderPlan | None,
    shares: list[MesOrderShare],
    eligible: bool,
    blocked_reason: str | None,
    last_push: IntegrationLog | None = None,
) -> dict[str, Any]:
    quote = context.get("quote")
    version = context.get("version")
    customer = context.get("customer")
    jst_order = context.get("jst_order")
    items = context.get("items") or []
    status = plan.status if plan is not None else PLAN_PENDING
    ordered_at = getattr(jst_order, "ordered_at", None) if jst_order is not None else None
    return {
        "jst_order_id": jst_order_id,
        "plan_id": plan.id if plan is not None else None,
        "order_no": context.get("order_no") or "",
        "quote_id": int(quote.id) if quote is not None else (plan.quote_id if plan else None),
        "quote_no": quote.quote_no if quote is not None else "",
        "version_id": int(version.id) if version is not None else (plan.quote_version_id if plan else None),
        "version_no": version.version_no if version is not None else None,
        "customer_id": int(customer.id) if customer is not None else None,
        "customer_name": customer.name if customer is not None else "",
        "jst_status": context.get("jst_status") or "",
        "ordered_at": _iso(ordered_at),
        "eligible": eligible,
        "blocked_reason": blocked_reason,
        "queue_status": status,
        "status_label": _status_label(status),
        "line_count": len(items) if items else len(shares),
        "receiving_factory": plan.receiving_factory if plan is not None else _receiving_factory(),
        "promised_date": plan.promised_date.isoformat()
        if plan is not None and plan.promised_date
        else None,
        "shares_summary": _share_totals(shares, items),
        "decision_remark": plan.decision_remark if plan is not None else None,
        "submitted_at": _iso(plan.submitted_at) if plan is not None else None,
        "approved_at": _iso(plan.approved_at) if plan is not None else None,
        "pushed_at": _iso(plan.pushed_at) if plan is not None else None,
        "last_push": _push_summary(last_push),
    }


async def list_queue(
    session: AsyncSession,
    user: Any,
    *,
    status: str | None = None,
    keyword: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> dict[str, Any]:
    """CRM 待确认队列：已核实未出库正式单 + 已建分享计划的历史单。

    没有 plan 的订单会以「待确认」出现，但在没有填写份额并审批前不能推 MES。
    """
    from app.modules.quote.jst_order_submit import receipt_for_order

    plans = list((await session.execute(select(MesOrderPlan))).scalars().all())
    plan_map = {int(plan.jst_order_id): plan for plan in plans}
    candidate_ids: set[int] = set(plan_map)
    pushable_ids = (
        await session.execute(
            select(JstOrder.order_id).where(
                JstOrder.q_status.in_(tuple(sorted(PUSHABLE_JST_STATUSES)))
            )
        )
    ).scalars().all()
    candidate_ids.update(int(oid) for oid in pushable_ids if oid is not None)

    entries: list[dict[str, Any]] = []
    for oid in sorted(candidate_ids):
        receipt = await receipt_for_order(session, user, oid)
        if not receipt:
            continue
        plan = plan_map.get(oid)
        eligible = True
        blocked_reason: str | None = None
        context: dict[str, Any]
        try:
            context = await _load_source(session, oid)
        except AppError as error:
            eligible = False
            blocked_reason = error.message
            if plan is None:
                continue
            context = await _load_order_display(session, oid, receipt)
        shares = await _load_shares(session, plan.id) if plan is not None else []
        last_push = None
        if plan is not None and plan.status in (PLAN_APPROVED, PLAN_PUSHED):
            last_push = await _latest_outbound_log(session, oid)
        entry = _queue_entry(
            jst_order_id=oid,
            context=context,
            plan=plan,
            shares=shares,
            eligible=eligible,
            blocked_reason=blocked_reason,
            last_push=last_push,
        )
        if keyword:
            needle = keyword.strip().lower()
            haystack = " ".join(
                str(entry.get(key) or "")
                for key in ("order_no", "quote_no", "customer_name")
            ).lower()
            if needle and needle not in haystack:
                continue
        entries.append(entry)

    entries.sort(key=lambda item: (item.get("ordered_at") or "", item["jst_order_id"]), reverse=True)
    counts: dict[str, int] = {PLAN_PENDING: 0, PLAN_SUBMITTED: 0, PLAN_APPROVED: 0, PLAN_PUSHED: 0, PLAN_NOT_REQUIRED: 0}
    for entry in entries:
        key = entry["queue_status"]
        counts[key] = counts.get(key, 0) + 1
    counts["all"] = len(entries)
    if status and status != "all":
        entries = [entry for entry in entries if entry["queue_status"] == status]
    page = max(int(page or 1), 1)
    page_size = min(max(int(page_size or 20), 1), 100)
    total = len(entries)
    start = (page - 1) * page_size
    return {
        "items": entries[start : start + page_size],
        "page": page,
        "page_size": page_size,
        "total": total,
        "counts": counts,
    }


def _detail_line_rows(items: list[QuoteItem], shares: list[MesOrderShare]) -> list[dict[str, Any]]:
    by_item = {int(share.quote_item_id): share for share in shares}
    rows: list[dict[str, Any]] = []
    for line_no, item in enumerate(items, 1):
        effective = Decimal(item.quantity or 0).quantize(FOUR_PLACES)
        share = by_item.get(int(item.id))
        if share is not None:
            values = {
                "external_qty": Decimal(share.external_qty or 0),
                "factory_qty": Decimal(share.factory_qty or 0),
                "unassigned_qty": Decimal(share.unassigned_qty or 0),
                "factory_stock_qty": Decimal(share.factory_stock_qty or 0),
                "factory_production_qty": Decimal(share.factory_production_qty or 0),
            }
        else:
            values = {
                "external_qty": ZERO,
                "factory_qty": ZERO,
                "unassigned_qty": effective,
                "factory_stock_qty": ZERO,
                "factory_production_qty": ZERO,
            }
        rows.append(
            {
                "quote_item_id": int(item.id),
                "line_no": line_no,
                "sku_code": _quote_item_code(item),
                "sku_name": _quote_item_name(item),
                "unit": (item.unit_snapshot or "").strip(),
                "effective_qty": _fmt4(effective),
                "quoted_price": _fmt4(item.quoted_price or 0),
                "remark": item.remark or "",
                **{key: _fmt4(value) for key, value in values.items()},
            }
        )
    return rows


async def _events_for_order(session: AsyncSession, jst_order_id: int) -> list[dict[str, Any]]:
    actions = (
        "mes_allocation_saved",
        "mes_allocation_submitted",
        "mes_allocation_rejected",
        "mes_allocation_approved",
        "mes_push_order",
    )
    rows = (
        await session.execute(
            select(AuditLog, User.name)
            .outerjoin(User, User.id == AuditLog.operator_id)
            .where(
                AuditLog.business_type == "order",
                AuditLog.business_id == jst_order_id,
                AuditLog.action.in_(actions),
            )
            .order_by(AuditLog.id.desc())
            .limit(20)
        )
    ).all()
    events = []
    for audit, operator_name in rows:
        after = audit.after_data if isinstance(audit.after_data, dict) else {}
        events.append(
            {
                "id": audit.id,
                "action": audit.action,
                "operator_name": operator_name or "",
                "created_at": _iso(audit.created_at),
                "status_label": _status_label(str(after.get("status") or ""))
                if after.get("status")
                else "",
                "decision_remark": after.get("decision_remark") or after.get("remark") or "",
            }
        )
    return events


async def get_plan_detail(session: AsyncSession, user: Any, jst_order_id: int) -> dict[str, Any]:
    """返回单张订单的原行份额、计划状态、审批人和可执行动作。"""
    from app.modules.quote.jst_order_submit import receipt_for_order

    receipt = await receipt_for_order(session, user, jst_order_id)
    if receipt is None:
        raise AppError(ErrorCode.NOT_FOUND, "找不到该订单对应的报价/回执，或无权查看", 404)
    plan = await _load_plan(session, jst_order_id)
    eligible = True
    blocked_reason: str | None = None
    try:
        context = await _load_source(session, jst_order_id)
    except AppError as error:
        eligible = False
        blocked_reason = error.message
        context = await _load_order_display(session, jst_order_id, receipt)
    shares = await _load_shares(session, plan.id) if plan is not None else []
    items = context.get("items") or []
    lines = _detail_line_rows(items, shares)
    quote = context.get("quote")
    version = context.get("version")
    customer = context.get("customer")
    jst_order = context.get("jst_order")
    last_push = None
    if plan is not None and plan.status in (PLAN_APPROVED, PLAN_PUSHED):
        last_push = await _latest_outbound_log(session, jst_order_id)

    submitted_by_name = (
        await session.scalar(select(User.name).where(User.id == plan.submitted_by))
        if plan is not None and plan.submitted_by
        else None
    )
    approved_by_name = (
        await session.scalar(select(User.name).where(User.id == plan.approved_by))
        if plan is not None and plan.approved_by
        else None
    )
    plan_data = None
    if plan is not None:
        plan_data = {
            "id": plan.id,
            "status": plan.status,
            "status_label": _status_label(plan.status),
            "receiving_factory": plan.receiving_factory,
            "promised_date": plan.promised_date.isoformat() if plan.promised_date else None,
            "submitted_by": plan.submitted_by,
            "submitted_by_name": submitted_by_name or "",
            "submitted_at": _iso(plan.submitted_at),
            "approved_by": plan.approved_by,
            "approved_by_name": approved_by_name or "",
            "approved_at": _iso(plan.approved_at),
            "pushed_at": _iso(plan.pushed_at),
            "decision_remark": plan.decision_remark,
            "request_digest": plan.request_digest,
            "last_push": _push_summary(last_push),
        }

    can_manage = _has_permission(user, "order:manage")
    approver_denied = approval_denial(user, plan) if plan is not None and plan.status == PLAN_SUBMITTED else None
    can_edit = bool(eligible and can_manage and (plan is None or plan.status == PLAN_PENDING))
    can_submit = bool(eligible and can_manage and plan is not None and plan.status == PLAN_PENDING)
    can_approve = bool(
        eligible
        and can_manage
        and plan is not None
        and plan.status == PLAN_SUBMITTED
        and approver_denied is None
    )
    can_push = bool(
        eligible
        and can_manage
        and plan is not None
        and plan.status == PLAN_APPROVED
    )
    summary = {
        "effective_qty": _fmt4(sum((Decimal(line["effective_qty"]) for line in lines), ZERO)),
        "external_qty": _fmt4(sum((Decimal(line["external_qty"]) for line in lines), ZERO)),
        "factory_qty": _fmt4(sum((Decimal(line["factory_qty"]) for line in lines), ZERO)),
        "unassigned_qty": _fmt4(sum((Decimal(line["unassigned_qty"]) for line in lines), ZERO)),
        "factory_stock_qty": _fmt4(sum((Decimal(line["factory_stock_qty"]) for line in lines), ZERO)),
        "factory_production_qty": _fmt4(sum((Decimal(line["factory_production_qty"]) for line in lines), ZERO)),
    }
    return {
        "order": {
            "jst_order_id": jst_order_id,
            "order_no": context.get("order_no") or "",
            "jst_status": context.get("jst_status") or "",
            "ordered_at": _iso(getattr(jst_order, "ordered_at", None)) if jst_order else None,
            "quote_id": int(quote.id) if quote is not None else None,
            "quote_no": quote.quote_no if quote is not None else "",
            "version_id": int(version.id) if version is not None else None,
            "version_no": version.version_no if version is not None else None,
            "customer_id": int(customer.id) if customer is not None else None,
            "customer_name": customer.name if customer is not None else "",
            "delivery_terms": version.delivery_terms if version is not None else None,
            "payment_terms": version.payment_terms if version is not None else None,
            "price_includes_tax": bool(version.price_includes_tax) if version is not None else False,
            "invoice_type": version.invoice_type if version is not None else None,
            "invoice_tax_rate": str(version.invoice_tax_rate or "") if version is not None else "",
        },
        "eligible": eligible,
        "blocked_reason": blocked_reason,
        "receiving_factory": plan.receiving_factory if plan is not None else _receiving_factory(),
        "lines": lines,
        "summary": summary,
        "plan": plan_data,
        "permissions": {
            "can_edit": can_edit,
            "can_submit": can_submit,
            "can_approve": can_approve,
            "can_reject": can_approve,
            "can_push": can_push,
            "approver_denied_reason": approver_denied or "",
        },
        "events": await _events_for_order(session, jst_order_id),
    }


# ---------------------------------------------------------------- 本地状态


async def get_local_status(session: AsyncSession, jst_order_id: int) -> dict[str, Any]:
    """把已推送映射、最近推单记录和 MES 回调事件汇总成只读状态。"""
    jst_order = await session.get(JstOrder, jst_order_id)
    mapping = await _find_mapping(session, jst_order_id)
    latest_outbound = await _latest_outbound_log(session, jst_order_id)
    inbound = list(
        (
            await session.execute(
                select(IntegrationLog)
                .where(
                    IntegrationLog.integration_type == MES_LOG_TYPE,
                    IntegrationLog.direction == "inbound",
                    IntegrationLog.business_type == "order",
                    IntegrationLog.business_id == jst_order_id,
                    IntegrationLog.event_key.is_not(None),
                )
                .order_by(IntegrationLog.id.asc())
            )
        ).scalars().all()
    )
    order_status: str | None = None
    shipment_status: str | None = None
    shipped: dict[int, Decimal] = {}
    events: list[dict[str, Any]] = []
    for log in inbound:
        if log.status != "success":
            continue
        data = log.response_data if isinstance(log.response_data, dict) else {}
        event_type = data.get("event_type")
        event_status = data.get("status")
        if event_type == "shipment":
            shipment_status = event_status
            shipment = data.get("shipment") if isinstance(data.get("shipment"), dict) else {}
            for line in shipment.get("lines") or []:
                try:
                    line_id = int(line["crm_line_id"])
                    qty = Decimal(str(line["qty"]))
                except Exception:
                    continue
                shipped[line_id] = shipped.get(line_id, Decimal(0)) + qty
        else:
            order_status = event_status
        events.append(
            {
                "event_id": data.get("event_id"),
                "event_type": event_type,
                "status": event_status,
                "remark": data.get("remark"),
                "received_at": data.get("received_at"),
                "shipment": data.get("shipment"),
            }
        )
    if order_status is None and latest_outbound is not None:
        data = latest_outbound.response_data if isinstance(latest_outbound.response_data, dict) else {}
        if latest_outbound.status == "success":
            order_status = data.get("state")
    return {
        "jst_order_id": jst_order_id,
        "order_no": (jst_order.online_order_no if jst_order else None),
        "mapped": mapping is not None and bool((mapping.external_id or "").strip()),
        "mes_order_id": mapping.external_id if mapping else None,
        "document_no": mapping.external_code if mapping else None,
        "order_status": order_status,
        "shipment_status": shipment_status,
        "shipped_lines": [
            {"crm_line_id": line_id, "qty": f"{qty:.4f}"}
            for line_id, qty in sorted(shipped.items())
        ],
        "last_push": (
            {
                "status": latest_outbound.status,
                "error_message": latest_outbound.error_message,
                "created_at": latest_outbound.created_at.isoformat() if latest_outbound.created_at else None,
            }
            if latest_outbound is not None
            else None
        ),
        "events": events,
    }


def readiness() -> dict[str, Any]:
    return {
        "configured": settings.mes_configured,
        "missing_config": MesAdapter().missing_config,
        "webhook_configured": bool((settings.erp_webhook_secret or "").strip()),
    }