"""订单写回聚水潭（二期第 2 步，2026-12-09 主人拍板四条口径）。

口径（主人逐条拍过）：
  · 触发：订单详情人工点「写回聚水潭」入箱，队列执行；开关默认关。
  · 店铺：写回时从聚水潭店铺列表选，默认带出该操作人上次用的店。
  · 付款状态：CRM 已确认回款 ≥ 订单总额 → WAIT_SELLER_SEND_GOODS＋pay 节点；
    否则 WAIT_BUYER_PAY（不带 pay）。两边账口径一致。
  · 改单不自动同步（官方上传接口发货前只允许更新少数字段，改商品/数量/价不在内）；
    取消仅"对面未发货且无出库单"才同步作废（整单 refund_status=success），
    已发货拒绝同步并警告走退货。

硬闸（写回前校验，缺一样就拦并说清缺啥）：
  · 订单状态必须还在发货前（pending/in_production）；
  · 已成功写回过的单不再写（对面不支持改单更新）；
  · 优惠/其他费用非零的单暂不写（官方金额公式对不上，人工录）；
  · 明细 SKU 必须已匹配聚水潭身份且非组合装；
  · 客户必须有收货地址＋联系电话（主联系人手机或客户电话）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from sqlalchemy import String, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import AppError, ErrorCode
from app.modules.order.model import JstOrderWritebackJob, SalesOrder, SalesOrderItem

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 5
#: 聚水潭 ERP 订单状态里"货已出门"的取值；其余视为发货前
SHIPPED_STATUS = {"Sent"}
CLOSED_STATUS = {"Cancelled", "Closed"}

_shops_cache: dict = {"ts": 0.0, "items": []}


def _now() -> datetime:
    return datetime.now(UTC)


async def _helper(mode: str, **args) -> dict:
    """跑桥接子进程 helper；失败抛 ValueError 供出箱记 last_error。"""
    helper = Path(__file__).with_name("jst_order_write.py")
    argv = [settings.jst_product_reader_python, str(helper),
            "--bridge-root", settings.jst_product_bridge_root, "--mode", mode]
    for key, value in args.items():
        argv += [f"--{key.replace('_', '-')}", value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)]
    process = await asyncio.create_subprocess_exec(
        *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        env={k: v for k, v in os.environ.items() if k in ("PATH", "LANG", "LC_ALL", "TZ")},
    )
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=60)
    except BaseException:
        if process.returncode is None:
            process.kill()
        await process.wait()
        raise
    if process.returncode or len(stdout) > 1_000_000:
        raise ValueError("聚水潭订单写回子进程失败")
    return json.loads(stdout)


async def list_shops() -> list[dict]:
    """店铺下拉数据源（只读，缓存 10 分钟，避免每次开弹窗都打接口）。"""
    import time
    if _shops_cache["items"] and time.time() - _shops_cache["ts"] < 600:
        return _shops_cache["items"]
    result = await _helper("shops")
    if str(result.get("code")) != "0":
        raise AppError(ErrorCode.EXTERNAL_ERROR, f"聚水潭店铺查询失败：{result.get('msg')}", 502)
    items = [
        {"shop_id": str(s.get("shop_id")), "shop_name": s.get("shop_name") or "",
         "site": s.get("site") or s.get("shop_site") or ""}
        for s in (result.get("shops") or []) if s.get("shop_id") is not None
    ]
    _shops_cache.update(ts=time.time(), items=items)
    return items


async def _confirmed_received(session: AsyncSession, order_id: int) -> Decimal:
    from app.modules.payment.model import PaymentRecord
    total = (await session.execute(
        select(func.coalesce(func.sum(PaymentRecord.received_amount), 0))
        .where(PaymentRecord.order_id == order_id, PaymentRecord.status == "confirmed")
    )).scalar_one()
    return Decimal(str(total))


async def build_create_payload(session: AsyncSession, order: SalesOrder, *, shop_id: str,
                               so_id: str | None = None) -> dict:
    """校验硬闸＋按官方报文结构拼上传对象；任何一闸不过都抛带人话的 AppError。

    `so_id`：聚水潭侧的自定义单号。默认用 order_no；草稿确认即推送的场景传
    草稿级稳定标识（如 DY{草稿id}），保证重试同号、对面按侧更新不重复建单。
    """
    from app.modules.customer.model import Contact, Customer
    from app.modules.product.model import Product, Sku
    from app.modules.shipment.model import JstSalesLink
    from app.modules.user.model import User

    if order.status not in ("pending", "in_production"):
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED,
                       f"订单已{('发货' if order.status in ('shipped', 'delivered', 'completed') else '取消')}，不能写回聚水潭", 422)
    done = (await session.execute(
        select(JstOrderWritebackJob).where(
            JstOrderWritebackJob.order_id == order.id,
            JstOrderWritebackJob.kind == "create",
            JstOrderWritebackJob.status == "success")
    )).scalars().first()
    if done is not None:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED,
                       f"本单已写回聚水潭（o_id={done.jst_o_id}）；对面不支持改单更新，如需改动请人工处理", 409)
    if (order.discount_amount or 0) != 0 or (order.other_charge_amount or 0) != 0:
        raise AppError(ErrorCode.PARAM_ERROR,
                       "本单含优惠或其他费用，写回金额公式对不上，暂请人工录聚水潭", 422)

    items = (await session.execute(
        select(SalesOrderItem).where(SalesOrderItem.order_id == order.id).order_by(SalesOrderItem.id)
    )).scalars().all()
    if not items:
        raise AppError(ErrorCode.PARAM_ERROR, "订单没有明细，不能写回", 422)
    wire_items = []
    for item in items:
        sku = await session.get(Sku, item.sku_id)
        product = await session.get(Product, sku.product_id) if sku else None
        if sku is None or not sku.jst_id or product is None or not product.jst_style_code:
            raise AppError(ErrorCode.PARAM_ERROR,
                           f"明细「{item.sku_snapshot}」还没匹配聚水潭商品身份，先在产品中心对齐再写回", 422)
        if sku.jst_bundle_code:
            raise AppError(ErrorCode.PARAM_ERROR,
                           f"明细「{item.sku_snapshot}」是组合装，写回接口暂不支持，请人工录聚水潭", 422)
        wire_items.append({
            "sku_id": sku.jst_id, "shop_sku_id": sku.jst_id, "i_id": product.jst_style_code,
            "name": (sku.name or sku.sku_code)[:100],
            "properties_value": (sku.specification or "")[:100],
            "qty": int(item.quantity), "price": float(item.unit_price),
            "amount": float(item.amount), "base_price": float(item.unit_price),
            "outer_oi_id": f"{order.id}-{item.id}",
        })

    customer = await session.get(Customer, order.customer_id)
    if customer is None or not (customer.address or "").strip():
        raise AppError(ErrorCode.PARAM_ERROR, "客户缺收货地址，先补客户资料再写回", 422)
    contact = (await session.execute(
        select(Contact).where(Contact.customer_id == order.customer_id,
                              Contact.is_primary.is_(True), Contact.deleted_at.is_(None))
    )).scalars().first()
    phone = (contact.mobile if contact else None) or customer.phone
    if not (phone or "").strip():
        raise AppError(ErrorCode.PARAM_ERROR, "客户缺联系电话（主联系人手机或客户电话），先补再写回", 422)

    received = await _confirmed_received(session, order.id)
    paid = received >= (order.total_amount or Decimal(0))
    # 面单业务员写对面认得的名字：字典里该员工对应的聚水潭人名优先
    link = (await session.execute(
        select(JstSalesLink).where(JstSalesLink.user_id == order.sales_owner_id)
        .order_by(JstSalesLink.id)
    )).scalars().first()
    owner = await session.get(User, order.sales_owner_id) if order.sales_owner_id else None
    creator_name = (link.jst_name if link else None) or (owner.name if owner else "")

    payload = {
        "shop_id": int(shop_id),
        "so_id": so_id or order.order_no,
        "order_date": order.created_at.strftime("%Y-%m-%d %H:%M:%S"),
        "shop_status": "WAIT_SELLER_SEND_GOODS" if paid else "WAIT_BUYER_PAY",
        "shop_buyer_id": str(customer.id),
        "receiver_name": ((contact.name if contact else None) or customer.name)[:50],
        "receiver_mobile": phone[:50],
        "receiver_address": customer.address[:200],
        "pay_amount": float(order.total_amount),
        "freight": float(order.logistics_amount or 0) if order.freight_payer == "customer" else 0.0,
        "remark": f"{order.remark or ''} CRM订单{order.order_no}".strip()[:1000],
        "labels": "CRM写回",
        "creator_name": creator_name[:50],
        "items": wire_items,
    }
    if paid:
        payload["pay"] = {
            "outer_pay_id": f"CRM{order.id}", "pay_date": _now().strftime("%Y-%m-%d %H:%M:%S"),
            "payment": "线下收款", "seller_account": "公司账户",
            "buyer_account": str(customer.id), "amount": float(order.total_amount),
        }
    return payload


async def enqueue_create(session: AsyncSession, order: SalesOrder, *, shop_id: str,
                         shop_name: str | None, operator_id: int | None) -> JstOrderWritebackJob:
    payload = await build_create_payload(session, order, shop_id=shop_id)
    job = JstOrderWritebackJob(kind="create", order_id=order.id, shop_id=str(shop_id),
                               shop_name=shop_name, payload=payload, created_by=operator_id)
    session.add(job)
    await session.flush()
    return job


async def push_create_sync(session: AsyncSession, order: SalesOrder, *, shop_id: str,
                           so_id: str, operator_id: int | None = None,
                           writer=None, querier=None) -> str:
    """草稿确认即推聚水潭（2026-12-11 主人口径：聚水潭有单，CRM 才算有单）。

    同步推、成功才返回；拿到的 o_id 同时写进 `order_no` 与 `jst_o_id`——
    从此 CRM 单号就是聚水潭单号，不再有两套号、也不用"关联 CRM 单"对号。
    失败抛 AppError，由调用方事务回滚（订单不落库、草稿保持可重试）。

    幂等：`so_id` 用草稿级稳定标识（DY{草稿id}），重试同号，
    对面按 shop_id+so_id 判更新，不会重复建单。
    """
    payload = await build_create_payload(session, order, shop_id=shop_id, so_id=so_id)
    writer = writer or (lambda body: _helper("upload", orders=body))
    result = await writer([payload])
    if str(result.get("code")) != "0":
        raise AppError(ErrorCode.EXTERNAL_ERROR,
                       f"聚水潭没有建成单：{result.get('msg') or result.get('code')}", 502)
    o_id = _extract_o_id(result, so_id)
    if o_id is None:
        # 上传回包偶尔不带 o_id：按 so_id 回查一次，避免"建成了却不知道号"
        querier = querier or (lambda sid, shop: _helper("query", so_id=sid, shop_id=shop))
        o_id = _extract_o_id(await querier(so_id, shop_id), so_id)
    if o_id is None:
        raise AppError(ErrorCode.EXTERNAL_ERROR, "聚水潭已受理但没返回单号，请稍后重试", 502)
    o_id = str(o_id)
    conflict = await session.scalar(
        select(SalesOrder.id).where(SalesOrder.order_no == o_id, SalesOrder.id != order.id)
    )
    if conflict is not None:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, f"聚水潭单号 {o_id} 已被 CRM 另一张订单占用", 409)
    order.jst_o_id = o_id
    order.order_no = o_id
    # 记一条 success 箱：与手动写回共用同一套审计/防重（build_create_payload 会查它）
    session.add(JstOrderWritebackJob(
        kind="create", order_id=order.id, shop_id=str(shop_id), shop_name=None,
        payload=payload, status="success", jst_o_id=o_id, attempts=1,
        created_by=operator_id, finished_at=_now(),
    ))
    await session.flush()
    return o_id


async def last_shop_of(session: AsyncSession, operator_id: int | None) -> dict | None:
    """记住上次：该操作人最近一箱的店铺，作弹窗默认值。"""
    if operator_id is None:
        return None
    job = (await session.execute(
        select(JstOrderWritebackJob).where(JstOrderWritebackJob.created_by == operator_id)
        .order_by(JstOrderWritebackJob.id.desc()).limit(1)
    )).scalars().first()
    return {"shop_id": job.shop_id, "shop_name": job.shop_name} if job else None


async def enqueue_cancel_if_pre_ship(session: AsyncSession, order: SalesOrder, *,
                                     operator_id: int | None) -> dict:
    """CRM 取消成功后调：对面未发货才入作废箱；已发货/查不到只警告不拦 CRM 取消。"""
    job = (await session.execute(
        select(JstOrderWritebackJob).where(
            JstOrderWritebackJob.order_id == order.id,
            JstOrderWritebackJob.kind == "create",
            JstOrderWritebackJob.status == "success")
        .order_by(JstOrderWritebackJob.id.desc()).limit(1)
    )).scalars().first()
    if job is None:
        return {"synced": False, "warning": None}
    if not settings.jst_order_writeback_enabled:
        return {"synced": False,
                "warning": "聚水潭已有此单（写回开关未开），请人工去聚水潭拦货作废"}
    from app.modules.shipment.model import JstShipment
    out_count = (await session.execute(
        select(func.count()).select_from(JstShipment)
        .where(func.cast(JstShipment.o_id, String) == (order.jst_o_id or ""))
    )).scalar_one() if order.jst_o_id else 0
    try:
        result = await _helper("query", so_id=order.order_no, shop_id=job.shop_id)
        orders = result.get("orders") or []
        status = orders[0].get("status") if orders else None
    except Exception as error:  # noqa: BLE001 —— 查不到状态宁可不同步
        return {"synced": False,
                "warning": f"查聚水潭订单状态失败（{error}），请人工核对后去聚水潭作废"}
    if out_count or status in SHIPPED_STATUS:
        return {"synced": False,
                "warning": "聚水潭单已发货/已有出库单，不能作废，请走退货流程"}
    if status in CLOSED_STATUS:
        return {"synced": False, "warning": None}
    payload = json.loads(json.dumps(job.payload))
    payload["shop_status"] = "TRADE_CLOSED"
    for wire in payload.get("items", []):
        wire["refund_status"] = "success"
    cancel_job = JstOrderWritebackJob(kind="cancel", order_id=order.id, shop_id=job.shop_id,
                                      shop_name=job.shop_name, payload=payload,
                                      created_by=operator_id)
    session.add(cancel_job)
    await session.flush()
    return {"synced": True, "warning": None}


def _extract_o_id(result: dict, so_id: str) -> str | None:
    data = result.get("data")
    candidates = data if isinstance(data, list) else [data] if isinstance(data, dict) else []
    for row in candidates:
        if isinstance(row, dict) and str(row.get("so_id")) == so_id and row.get("o_id"):
            return str(row["o_id"])
    for row in candidates:
        if isinstance(row, dict) and row.get("o_id"):
            return str(row["o_id"])
    return None


async def process_pending(session: AsyncSession, *, writer=None, querier=None,
                          limit: int = 50, now: datetime | None = None) -> dict:
    """逐箱发；失败记 attempts，用完转 failed 等人工重试（与商品回写同套路）。"""
    moment = now or _now()
    writer = writer or (lambda payload: _helper("upload", orders=payload))
    jobs = (await session.execute(
        select(JstOrderWritebackJob).where(JstOrderWritebackJob.status == "pending")
        .order_by(JstOrderWritebackJob.id).limit(limit).with_for_update(skip_locked=True)
    )).scalars().all()
    summary = {"picked": len(jobs), "success": 0, "failed": 0}
    for job in jobs:
        job.attempts = (job.attempts or 0) + 1
        try:
            result = await writer([job.payload])
            if str(result.get("code")) != "0":
                raise ValueError(f"code={result.get('code')} msg={result.get('msg')}")
            if job.kind == "create":
                o_id = _extract_o_id(result, job.payload.get("so_id", ""))
                if o_id is None and querier is not None:
                    o_id = await querier(job.payload.get("so_id", ""), job.shop_id)
                if o_id:
                    job.jst_o_id = o_id
                    order = await session.get(SalesOrder, job.order_id)
                    if order is not None and not order.jst_o_id:
                        order.jst_o_id = o_id
            job.status = "success"
            job.last_error = None
            job.finished_at = moment
            summary["success"] += 1
        except Exception as error:  # noqa: BLE001 —— 单箱失败不连坐别的箱
            job.last_error = f"{type(error).__name__}: {error}"[:2000]
            if job.attempts >= MAX_ATTEMPTS:
                job.status = "failed"
                job.finished_at = moment
                summary["failed"] += 1
        await session.commit()
    return summary


async def run_order_writeback_job() -> None:
    from app.core.database import SessionLocal
    try:
        async with SessionLocal() as session:
            result = await process_pending(session)
        if result["picked"]:
            logger.info("聚水潭订单写回：取%s 成功%s 失败%s",
                        result["picked"], result["success"], result["failed"])
    except Exception:  # noqa: BLE001
        logger.exception("聚水潭订单写回任务失败")


async def retry_job(session: AsyncSession, job_id: int) -> JstOrderWritebackJob:
    job = (await session.execute(
        select(JstOrderWritebackJob).where(JstOrderWritebackJob.id == job_id).with_for_update()
    )).scalars().first()
    if job is None:
        raise AppError(ErrorCode.NOT_FOUND, f"写回任务 {job_id} 不存在", 404)
    if job.status == "success":
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "已写回成功的任务不需要重试", 409)
    job.status = "pending"
    job.attempts = 0
    job.last_error = None
    job.finished_at = None
    await session.flush()
    return job


def serialize_job(job: JstOrderWritebackJob) -> dict:
    return {
        "id": job.id, "kind": job.kind, "order_id": job.order_id,
        "shop_id": job.shop_id, "shop_name": job.shop_name,
        "status": job.status, "attempts": job.attempts, "last_error": job.last_error,
        "jst_o_id": job.jst_o_id, "created_by": job.created_by,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "finished_at": job.finished_at.isoformat() if job.finished_at else None,
    }