"""商品资料回写聚水潭·一档（2026-12-09 主人拍板）。

只回写五个字段：名称 name / 简称 short_name / 图片 pic、sku_pic / 备注 remark /
规格 properties_value。价格、启停、编码一律不碰。

三条硬规则：
  · 只回写"已匹配聚水潭身份"的 SKU（sku.jst_id + product.jst_style_code 齐全）；
    组合装 SKU（jst_bundle_code）不走这个接口，排除。
  · 只传改过的字段。官方规则是"不传不动、传空清空"，所以差量上传不会冲掉别的字段；
    本地显式清空（null）按官方语义传空串去清空对面。
  · 防回环：入箱只挂在人工 PATCH 入口；聚水潭→CRM 同步路径不调 enqueue。
"""

import asyncio
import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import AppError, ErrorCode
from app.modules.product.model import JstWritebackJob, Product, Sku

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 5

#: 本地产品列 → 聚水潭 item 级字段
PRODUCT_FIELD_MAP = {
    "name": "name",
    "short_name": "short_name",
    "source_image_url": "pic",
    "remark": "remark",
}
#: 本地 SKU 列 → 聚水潭 sku 级字段
SKU_FIELD_MAP = {
    "specification": "properties_value",
    "source_image_url": "sku_pic",
}

# 普通商品上传声明支持的字段并非已完成写入、回读和恢复验证的字段。
VERIFIED_PRODUCT_FIELDS = frozenset({'name'})
VERIFIED_SKU_FIELDS: frozenset[str] = frozenset()

#: 产品信息卡字段：聚水潭没有这些列，只在本系统维护。
#: 改它们不属于"改聚水潭资料"，不该被回写校验拦下，也不会入回写队列
#: （`PRODUCT_FIELD_MAP` / `SKU_FIELD_MAP` 里没有它们）。
LOCAL_ONLY_PRODUCT_FIELDS = frozenset({'department_id'})
LOCAL_ONLY_SKU_FIELDS = frozenset({
    'standard_package', 'lead_time_days', 'unit_cost',
    'selling_point_1', 'selling_point_2', 'selling_point_3',
    'usage_scenario', 'competitor_diff', 'reviewer',
})


def require_verified_edit(changed: list[str], *, is_sku: bool = False) -> None:
    verified = VERIFIED_SKU_FIELDS if is_sku else VERIFIED_PRODUCT_FIELDS
    local_only = LOCAL_ONLY_SKU_FIELDS if is_sku else LOCAL_ONLY_PRODUCT_FIELDS
    # 先在"聚水潭维护的字段"里判断，本地独有字段不参与。
    guarded = [field for field in changed if field not in local_only]
    if guarded and (not settings.jst_product_writeback_enabled or set(guarded) - verified):
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, '该商品资料由聚水潭维护，请在聚水潭修改', 409)


def _now() -> datetime:
    return datetime.now(UTC)


def _wire(value) -> str:
    """本地 null = 显式清空 → 官方"传空清空"语义传空串；其余转字符串。"""
    return "" if value is None else str(value)


async def enqueue_product_writeback(
    session: AsyncSession, product: Product, changed: dict, *, operator_id: int | None,
) -> int:
    """产品级字段改了：给名下每个已匹配身份的普通 SKU 各入一箱差量。"""
    fields = {PRODUCT_FIELD_MAP[k]: _wire(v) for k, v in changed.items() if k in PRODUCT_FIELD_MAP}
    if not fields or not product.jst_style_code:
        return 0
    skus = (await session.execute(
        select(Sku).where(
            Sku.product_id == product.id, Sku.deleted_at.is_(None),
            Sku.jst_id.is_not(None), Sku.jst_bundle_code.is_(None),
        )
    )).scalars().all()
    return _add_jobs(session, product, skus, fields, operator_id)


async def enqueue_sku_writeback(
    session: AsyncSession, sku: Sku, product: Product, changed: dict, *, operator_id: int | None,
) -> int:
    fields = {SKU_FIELD_MAP[k]: _wire(v) for k, v in changed.items() if k in SKU_FIELD_MAP}
    if not fields:
        return 0
    return _add_jobs(session, product, [sku], fields, operator_id)


def _add_jobs(session: AsyncSession, product: Product, skus: list[Sku], fields: dict,
              operator_id: int | None) -> int:
    count = 0
    for sku in skus:
        if not sku.jst_id or not sku.sku_code or not product.jst_style_code or sku.jst_bundle_code:
            continue  # 身份不全不上传：官方会把 sku_id+i_id 不存在当新建商品
        session.add(JstWritebackJob(
            product_id=product.id, sku_id=sku.id,
            jst_sku_id=sku.sku_code, jst_i_id=product.jst_style_code,
            payload=dict(fields), created_by=operator_id,
        ))
        count += 1
    return count


async def _write_batch_default(items: list[dict]) -> dict:
    helper = Path(__file__).with_name("jst_write.py")
    process = await asyncio.create_subprocess_exec(
        settings.jst_product_reader_python, str(helper),
        "--bridge-root", settings.jst_product_bridge_root,
        "--items", json.dumps(items, ensure_ascii=False),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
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
        raise ValueError("聚水潭商品回写子进程失败")
    return json.loads(stdout)


async def process_pending(
    session: AsyncSession, *, writer=None, limit: int = 50, now: datetime | None = None,
) -> dict:
    """把待回写差量逐箱发出去；失败记 attempts，用完转 failed 等人工重试。"""
    moment = now or _now()
    writer = writer or _write_batch_default
    jobs = (await session.execute(
        select(JstWritebackJob).where(JstWritebackJob.status == "pending")
        .order_by(JstWritebackJob.id).limit(limit).with_for_update(skip_locked=True)
    )).scalars().all()
    summary = {"picked": len(jobs), "success": 0, "failed": 0}
    for job in jobs:
        sku = await session.get(Sku, job.sku_id)
        product = await session.get(Product, job.product_id)
        if (sku is None or product is None or sku.deleted_at is not None or product.deleted_at is not None
                or sku.product_id != product.id or not sku.jst_id or sku.jst_bundle_code
                or sku.sku_code != job.jst_sku_id or product.jst_style_code != job.jst_i_id):
            job.status = "failed"
            job.last_error = "聚水潭商品编码或款号已失效，未发送回写"
            job.finished_at = moment
            summary["failed"] += 1
            await session.commit()
            continue
        item = {"sku_id": job.jst_sku_id, "i_id": job.jst_i_id, **job.payload}
        job.attempts = (job.attempts or 0) + 1
        try:
            result = await writer([item])
            code = str(result.get("code"))
            if code != "0":
                raise ValueError(f"code={code} msg={result.get('msg')}")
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


async def run_writeback_job() -> None:
    from app.core.database import SessionLocal
    try:
        async with SessionLocal() as session:
            result = await process_pending(session)
        if result["picked"]:
            logger.info("聚水潭商品回写：取%s 成功%s 失败%s",
                        result["picked"], result["success"], result["failed"])
    except Exception:  # noqa: BLE001
        logger.exception("聚水潭商品回写任务失败")


async def retry_job(session: AsyncSession, job_id: int) -> JstWritebackJob:
    job = (await session.execute(
        select(JstWritebackJob).where(JstWritebackJob.id == job_id).with_for_update()
    )).scalars().first()
    if job is None:
        from app.core.errors import AppError, ErrorCode
        raise AppError(ErrorCode.NOT_FOUND, f"回写任务 {job_id} 不存在", 404)
    if job.status == "success":
        from app.core.errors import AppError, ErrorCode
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "已回写成功的任务不需要重试", 409)
    job.status = "pending"
    job.attempts = 0
    job.last_error = None
    job.finished_at = None
    await session.flush()
    return job
