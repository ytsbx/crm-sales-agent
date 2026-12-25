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
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import AuditLog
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
)
from app.modules.integration.model import ExternalMapping, IntegrationLog
from app.modules.product.model import Sku
from app.modules.quote.model import Quote, QuoteItem, QuoteVersion
from app.modules.order.jst_order_store import JstOrder
from app.modules.shipment.model import JstShipment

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


# ---------------------------------------------------------------- 报文生成


def _check_decimal_places(value: Decimal, places: int, label: str) -> None:
    if not value.is_finite():
        raise _invalid(f"{label}不是有效数字")
    if value != value.quantize(Decimal(1).scaleb(-places)):
        raise _invalid(f"{label}最多保留 {places} 位小数")


async def build_order_payload(
    session: AsyncSession,
    jst_order_id: int,
    *,
    promised_date: date,
) -> dict[str, Any]:
    """把已验证的 CRM 正式单转成 MES 接单报文。

    生成前逐项卡住：有效回执、未出库聚水潭快照、人民币、客户、原行单位、
    税价精度和连续行号。任何一项缺失都拒绝，不猜默认值。
    """
    if isinstance(promised_date, datetime) or not isinstance(promised_date, date):
        raise _invalid("交期 promised_date 必须是日期（YYYY-MM-DD）")

    receipt = await load_active_verified_receipt(session, jst_order_id)
    jst_order = await session.get(JstOrder, jst_order_id)
    if jst_order is None:
        raise _conflict("找不到聚水潭订单快照，不能默认按未出库推 MES")
    payload = jst_order.payload if isinstance(jst_order.payload, dict) else {}
    status = str(payload.get("status") or "")
    if status in TERMINAL_JST_STATUSES or payload.get("is_split") or payload.get("is_merge") or payload.get("original_order_id"):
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
    for line_no, item in enumerate(items, 1):
        code = (
            (item.sku_code_snapshot or "").strip()
            if item.sku_id
            else (item.fulfillment_sku_code or "").strip()
        )
        if not code:
            raise _conflict(f"第 {line_no} 行缺少商品编码，发 MES 前需核实")
        if len(code) > 30:
            raise _conflict(f"第 {line_no} 行商品编码超过 MES 30 位限制")
        sku_id = item.sku_id or item.fulfillment_sku_id
        sku = await session.get(Sku, sku_id) if sku_id else None
        unit = (item.unit_snapshot or "").strip()
        if not unit:
            raise _conflict(f"第 {line_no} 行报价缺少单位，发 MES 前需核实原行")
        if len(unit) > 16:
            raise _conflict(f"第 {line_no} 行单位超过 MES 16 位限制")
        name = (item.sku_name_snapshot or (sku.name if sku else None) or code).strip()
        if len(name) > 200:
            raise _conflict(f"第 {line_no} 行品名超过 MES 200 位限制")
        quantity = Decimal(item.quantity or 0)
        _check_decimal_places(quantity, 4, f"第 {line_no} 行数量")
        if quantity <= 0:
            raise _conflict(f"第 {line_no} 行数量必须大于零")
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


async def push_order(
    session: AsyncSession,
    *,
    jst_order_id: int,
    promised_date: date,
    adapter: MesAdapter | None = None,
) -> dict[str, Any]:
    """幂等推送一张 CRM 已核实的未出库正式单到 MES。"""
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

    mapping = await _find_mapping(session, jst_order_id)
    if mapping is not None and (mapping.external_id or "").strip():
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

    payload = await build_order_payload(session, jst_order_id, promised_date=promised_date)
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
        result = await adapter.push_sales_order(payload)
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