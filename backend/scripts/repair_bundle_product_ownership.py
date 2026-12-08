"""修复组合装 SKU 的父产品归属。

默认只预览，不加 ``--apply`` 不写库。只处理下面这种明确场景：

- 聚水潭组合装的 ``i_id`` 就是款号；
- CRM 已有同款号的产品；
- 但 SKU 被旧逻辑挂到了组件产品下面。

用法：
    PYTHONPATH=. .venv/bin/python scripts/repair_bundle_product_ownership.py
    PYTHONPATH=. .venv/bin/python scripts/repair_bundle_product_ownership.py --apply

也可以临时指定映射（可重复）：
    ... --sku 993163Q01=3163Q --sku 99605401=6054

脚本只改 ``skus.product_id``，不删产品、不改 SKU 编码、不碰组合装组成；
每条变更写一条 ``sku_bundle_reparent`` 审计。
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass

from sqlalchemy import select

from app.core.audit import write_audit
from app.core.database import SessionLocal, engine
from app.modules.product.model import Product, Sku


# 2026-12-08 生产只读扫描确认的 3 个款、4 个 SKU。
# 99W 的 36 个全部已在 758，不在修复范围。
DEFAULT_MAPPING = {
    '993163Q01': '3163Q',
    '99605401': '6054',
    '99605402': '6054',
    '99N0007': '99N',
}


@dataclass(frozen=True)
class Move:
    sku_id: int
    sku_code: str
    from_product_id: int
    from_product_name: str
    to_product_id: int
    to_product_name: str
    to_style_code: str


async def build_plan(session, mapping: dict[str, str]) -> list[Move]:
    """只读校验并生成迁移计划；任何一条不明确都整体拒绝。"""
    plan: list[Move] = []
    for sku_code, style_code in mapping.items():
        sku = await session.scalar(select(Sku).where(Sku.sku_code == sku_code))
        if sku is None:
            raise ValueError(f'SKU 不存在：{sku_code}')
        if sku.deleted_at is not None:
            raise ValueError(f'SKU 已删除：{sku_code}')
        if sku.jst_bundle_code != sku_code:
            raise ValueError(f'SKU 不是聚水潭组合装：{sku_code}')

        target = await session.scalar(
            select(Product).where(
                Product.jst_style_code == style_code,
                Product.deleted_at.is_(None),
            )
        )
        if target is None:
            raise ValueError(f'目标款号没有有效产品：{style_code}（{sku_code}）')
        if sku.product_id == target.id:
            continue

        source = await session.get(Product, sku.product_id)
        if source is None:
            raise ValueError(f'SKU {sku_code} 的当前产品不存在：{sku.product_id}')
        plan.append(Move(
            sku_id=sku.id,
            sku_code=sku_code,
            from_product_id=source.id,
            from_product_name=source.name,
            to_product_id=target.id,
            to_product_name=target.name,
            to_style_code=style_code,
        ))
    return plan


async def apply_plan(session, plan: list[Move]) -> None:
    """按计划迁移；并发改动过就整批回滚，不覆盖别人的写入。"""
    for move in plan:
        sku = await session.get(Sku, move.sku_id, with_for_update=True)
        if sku is None or sku.deleted_at is not None:
            raise ValueError(f'SKU 状态已变化：{move.sku_code}')
        if sku.product_id != move.from_product_id:
            raise ValueError(f'SKU 归属已变化，停止：{move.sku_code}')
        target = await session.get(Product, move.to_product_id, with_for_update=True)
        if target is None or target.deleted_at is not None:
            raise ValueError(f'目标产品已变化：{move.to_product_name}')

        before = {'sku_id': sku.id, 'sku_code': sku.sku_code, 'product_id': sku.product_id}
        sku.product_id = move.to_product_id
        await write_audit(
            session,
            operator_id=None,
            action='sku_bundle_reparent',
            business_type='product',
            business_id=move.to_product_id,
            before=before,
            after={'sku_id': sku.id, 'sku_code': sku.sku_code, 'product_id': sku.product_id},
            source='INTEGRATION',
        )
    await session.commit()


def parse_mapping(values: list[str]) -> dict[str, str]:
    if not values:
        return dict(DEFAULT_MAPPING)
    mapping: dict[str, str] = {}
    for value in values:
        if '=' not in value:
            raise ValueError(f'映射格式应为 SKU=款号：{value}')
        sku_code, style_code = (part.strip() for part in value.split('=', 1))
        if not sku_code or not style_code:
            raise ValueError(f'映射格式应为 SKU=款号：{value}')
        mapping[sku_code] = style_code
    return mapping


async def main(apply: bool, mapping: dict[str, str]) -> int:
    try:
        async with SessionLocal() as session:
            plan = await build_plan(session, mapping)
            if not plan:
                print('没有需要修复的组合装归属。')
                return 0

            print(f'计划迁移 {len(plan)} 个组合装 SKU：')
            for move in plan:
                print(
                    f'  {move.sku_code}: {move.from_product_id}「{move.from_product_name}」'
                    f' -> {move.to_product_id}「{move.to_product_name}」'
                    f'（款号 {move.to_style_code}）'
                )
            if apply:
                await apply_plan(session, plan)
                print(f'已提交 {len(plan)} 条归属修复。')
            else:
                print('预览结束；确认后加 --apply 执行。')
    finally:
        await engine.dispose()
    return 0


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='修复组合装 SKU 的父产品归属')
    parser.add_argument('--apply', action='store_true', help='提交修复，不加此参数只预览')
    parser.add_argument('--sku', action='append', default=[], metavar='SKU=款号',
                        help='临时指定映射，可重复')
    args = parser.parse_args()
    try:
        mapping = parse_mapping(args.sku)
    except ValueError as error:
        parser.error(str(error))
    raise SystemExit(asyncio.run(main(args.apply, mapping)))
