"""本地开发库「只加列」补丁：让库结构与当前代码对齐，供页面验收使用。

为什么需要：本地 dev 库可能停在较早的迁移状态，代码新增的列（如 customers.freight_terms、
jst_orders.quote_version_id）在库里没有，接口直接 500（前端显示「错误码 50001」）。

**正规做法是先 `alembic upgrade head`**（2026-12-15 本地库已迁到 head b417dcd1a681）。
本脚本只作为「迁移跑不动时的应急诊断/兜底」，它能告诉你到底缺哪几列，但不会改版本号。

做法：扫 app.modules 下所有模型 → 与 information_schema 比对 → 缺的列 ADD COLUMN（可空、无默认）。
只加不删不改，重复执行安全。默认 dry-run，加 --apply 才真正执行。

用法：
  cd backend && PYTHONPATH=. .venv/bin/python ../ops/qa/sync_local_schema.py           # 只看缺什么
  cd backend && PYTHONPATH=. .venv/bin/python ../ops/qa/sync_local_schema.py --apply   # 真加列
"""

import asyncio
import importlib
import pkgutil
import sys

from sqlalchemy import text
from sqlalchemy.dialects import postgresql

import app.modules  # noqa: F401  触发子模块扫描
from app.core.database import Base, engine

DIALECT = postgresql.dialect()


def load_models():
    """导入所有 app.modules.* 子模块，把模型登记进 Base.metadata。"""
    for info in pkgutil.walk_packages(app.modules.__path__, "app.modules."):
        try:
            importlib.import_module(info.name)
        except Exception:  # noqa: BLE001  个别模块导入失败不影响其他模型
            continue


async def main(apply: bool):
    load_models()
    missing, skipped = [], []
    async with engine.begin() as conn:
        rows = await conn.execute(text(
            "select table_name, column_name from information_schema.columns where table_schema='public'"))
        have = {(t, c) for t, c in rows}
        tables = {t for t, _ in have}

        for table in Base.metadata.sorted_tables:
            if table.name not in tables:
                skipped.append(f"{table.name}（整表不在库里，跳过）")
                continue
            for col in table.columns:
                if (table.name, col.name) in have:
                    continue
                ddl = f'alter table "{table.name}" add column "{col.name}" {col.type.compile(dialect=DIALECT)}'
                missing.append(ddl)

        print(f"缺列 {len(missing)} 个")
        for ddl in missing:
            print("  " + ddl)
        for note in skipped:
            print("  跳过 " + note)

        if apply:
            ok = fail = 0
            for ddl in missing:
                try:
                    await conn.execute(text(ddl))
                    ok += 1
                except Exception as exc:  # noqa: BLE001  单条失败不影响其他列
                    fail += 1
                    print(f"  失败 {ddl} -> {type(exc).__name__}")
            print(f"已执行：成功 {ok}，失败 {fail}")


asyncio.run(main("--apply" in sys.argv))