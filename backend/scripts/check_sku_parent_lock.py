#!/usr/bin/env python
"""SKU 创建入口与「产品删除」的并发互斥（回收站复审返修 RB03 的后半段）。

守的问题
--------
回收站那批（提交 73c648d）给「嵌套新增 SKU」加上了产品行锁，**扁平新增入口没跟着改**：

- 扁平新增 `POST /skus`

这个入口是"先读一眼产品在不在 → 再把 SKU 插进去"，中间不持锁。而产品删除是
「软删产品 + 连带软删它名下 SKU」。两边同时进行时各看各的旧世界，收尾就留下
**挂在已删产品下的有效 SKU**：产品列表里看不见它，SKU 详情却还打得开。

产品与 SKU 的 CSV 批量导入已按业务要求下线，本脚本不再覆盖导入取锁顺序。

## 为什么必须真库真接口

这两件事只有真库能证明：

1. `SELECT ... FOR UPDATE` 的互斥 —— SQLite 直接忽略 FOR UPDATE；
2. "产品被删"这件事必须由**另一个并发事务**制造出来，不是靠 mock。

## 跑法（必须显式给 API_BASE，且不能指向 8000 开发后端）

    cd backend
    API_BASE=http://127.0.0.1:8001/api/v1 \\
    DATABASE_URL=postgresql+asyncpg://crm:...@127.0.0.1:5432/crm_iso_test_x \\
      PYTHONPATH=. .venv/bin/python scripts/check_sku_parent_lock.py

「删除方」用一个**独立的、长期不提交的事务**扮演：先锁住产品行、把它标成已删除，
然后才发被测请求。这样才能确定性地复现"请求读到的是旧状态、真正插入时才撞上删除"，
而**不是靠 sleep 碰运气** —— 等待是靠轮询 `pg_stat_activity` 的
`wait_event_type='Lock'` 确认的。
"""

import asyncio
import json
import sys
import time
import urllib.error
import urllib.request

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool
from _test_support import require_api_base

from app.core.config import settings

BASE = require_api_base()
if not BASE:
    raise SystemExit(
        "必须显式设置 API_BASE（本套件会写夹具并调接口，不能默认打到开发后端 8000）"
    )
if "8000" in BASE:
    raise SystemExit(f"API_BASE 指向 8000（开发后端）很可能是误传：{BASE}")

PREFIX = "CHKSKULK"
STAMP = str(int(time.time()))
FAILURES: list[str] = []

#: 扮演"另一个正在删产品的事务"用的连接。
#:
#: 用 NullPool 而不是默认池：这个连接要**长期占着一个未提交的事务**，
#: 万一被连接池借给别的查询，那些查询会读到未提交的中间状态 —— 排查起来
#: 会像"数据莫名其妙自己变了"。
engine = create_async_engine(settings.database_url, poolclass=NullPool)


# ------------------------------------------------------------------ 基础工具


def check(label: str, actual, expected) -> None:
    good = actual == expected
    print(f'  {"OK  " if good else "FAIL"} {label}: {actual!r}（期望 {expected!r}）')
    if not good:
        FAILURES.append(label)


def check_true(label: str, condition: bool, detail: str = "") -> None:
    print(f'  {"OK  " if condition else "FAIL"} {label}' + (f"：{detail}" if detail else ""))
    if not condition:
        FAILURES.append(label)


def call(method: str, path: str, token: str | None = None, body=None, files=None):
    """发一个请求。`files` 非空时走 multipart（表单字段从 `body` 取）。"""
    data = None
    headers = {}
    if files is not None:
        boundary = "----CHKSKULK" + STAMP
        parts = []
        for name, (filename, content) in files.items():
            parts.append(f"--{boundary}\r\n")
            parts.append(
                f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
            )
            parts.append("Content-Type: text/csv\r\n\r\n")
            parts.append(content)
            parts.append("\r\n")
        for name, value in (body or {}).items():
            parts.append(f"--{boundary}\r\n")
            parts.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n')
            parts.append(str(value))
            parts.append("\r\n")
        parts.append(f"--{boundary}--\r\n")
        data = "".join(parts).encode("utf-8")
        headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
    elif body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(BASE + path, data=data, method=method)
    for key, value in headers.items():
        req.add_header(key, value)
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read().decode()
            return resp.status, (json.loads(raw) if raw.strip().startswith("{") else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"code": None, "message": raw[:200]}


def login(username: str, password: str) -> str:
    _, res = call("POST", "/auth/login", body={"username": username, "password": password})
    if res.get("code") != 0:
        raise SystemExit(f"登录失败（{username}）：{res.get('message')}")
    return res["data"]["access_token"]


async def fire(**kwargs):
    """把阻塞的 HTTP 调用丢进线程，返回一个可 await 的 task（用于"并发"）。"""
    return asyncio.create_task(asyncio.to_thread(lambda: call(**kwargs)))


# ------------------------------------------------------------------ 并发观测


async def waiting_for_lock(timeout: float = 15.0) -> int:
    """轮询到"确实有会话在等锁"为止，返回等待中的会话数（超时返回 0）。

    **不用 sleep 猜**：只有真的观察到 `wait_event_type='Lock'` 才算数，
    否则这个套件就成了"睡够了就假定对方在等"的假绿。
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        async with engine.connect() as conn:
            count = (
                await conn.execute(
                    text(
                        "select count(*) from pg_stat_activity "
                        "where datname = current_database() "
                        "and wait_event_type = 'Lock' and state = 'active'"
                    )
                )
            ).scalar_one()
        if count:
            return int(count)
        await asyncio.sleep(0.15)
    return 0


class PendingProductDelete:
    """扮演"另一个事务正在删这些产品，但还没提交"。

    只做两件事：拿住产品行锁、把 `deleted_at` 改掉 —— 目的就是让被测入口卡在
    `lock_product` 上。真实删除（`delete_product`）还会连带软删名下 SKU，
    那部分由 §5 用真接口单独验证，这里不重复。
    """

    def __init__(self) -> None:
        self._conn = None
        self._trans = None

    async def __aenter__(self) -> "PendingProductDelete":
        self._conn = await engine.connect()
        self._trans = await self._conn.begin()
        return self

    async def hold(self, product_id: int, *, mark_deleted: bool = True) -> None:
        """拿住产品行锁；`mark_deleted=True` 时顺带把它标成已删除。"""
        await self._conn.execute(
            text("select id from products where id = :p for update"), {"p": product_id}
        )
        if mark_deleted:
            await self._conn.execute(
                text("update products set deleted_at = now() where id = :p"),
                {"p": product_id},
            )

    async def commit(self) -> None:
        await self._trans.commit()

    async def __aexit__(self, *exc) -> None:
        if self._trans is not None and self._trans.is_active:
            await self._trans.rollback()
        if self._conn is not None:
            await self._conn.close()


# ------------------------------------------------------------------ 查库工具


async def create_product(token: str, name: str) -> int:
    status, res = call("POST", "/products", token=token, body={"name": name})
    if res.get("code") != 0:
        raise SystemExit(f"建产品失败（{status}）：{res.get('message')}")
    return res["data"]["id"]


async def sku_row(sku_code: str):
    """返回 `(id, deleted_at)`；没有这行时返回 None（与 deleted_at 为 NULL 区分开）。"""
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text("select id, deleted_at from skus where sku_code = :c"), {"c": sku_code}
            )
        ).first()
    return None if row is None else (int(row[0]), row[1])


async def live_sku_count(product_name_like: str) -> int:
    async with engine.connect() as conn:
        return int(
            (
                await conn.execute(
                    text(
                        "select count(*) from skus s join products p on p.id = s.product_id "
                        "where s.deleted_at is null and p.name like :p"
                    ),
                    {"p": f"{product_name_like}%"},
                )
            ).scalar_one()
        )


async def cleanup() -> None:
    """按前缀物理删掉本次造的 SKU 与产品（自底向上）。"""
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "delete from skus where product_id in "
                "(select id from products where name like :p)"
            ),
            {"p": f"{PREFIX}%"},
        )
        await conn.execute(text("delete from products where name like :p"), {"p": f"{PREFIX}%"})
        await conn.execute(
            text(
                "delete from audit_logs where business_type in ('product', 'sku') "
                "and (coalesce(before_data::text, '') like :m "
                "or coalesce(after_data::text, '') like :m)"
            ),
            {"m": f"%{PREFIX}%"},
        )


# ------------------------------------------------------------------ 用例


async def concurrent_case(*, product_id: int, request: dict) -> tuple[int, dict, int]:
    """跑一遍「外部事务删产品（不提交）→ 发请求 → 确认卡在锁 → 提交 → 收响应」。

    返回 `(http 状态, 响应体, 等待中的会话数)`。
    """
    async with PendingProductDelete() as pending:
        await pending.hold(product_id)
        task = await fire(**request)
        waited = await waiting_for_lock()
        await pending.commit()
        status, body = await task
    return status, body, waited


async def main() -> int:
    admin = login("admin", "admin123")

    print("== 0. 夹具 ==")

    # ---------------- §1 嵌套新增 × 产品删除（对照：这条本来就加了锁） ----------------
    print()
    print("== 1. 嵌套新增 SKU × 产品删除并发 ==")
    p1 = await create_product(admin, f"{PREFIX}并发嵌套-{STAMP}")
    code1 = f"{PREFIX}N1-{STAMP}"
    status, _, waited = await concurrent_case(
        product_id=p1,
        request=dict(
            method="POST",
            path=f"/products/{p1}/skus",
            token=admin,
            body={"sku_code": code1, "name": "并发嵌套"},
        ),
    )
    check_true("① 观察到真实锁等待（不是靠延时）", waited >= 1, f"等待中的会话 {waited}")
    check("① 删除先提交 → 新增被拒", status, 404)
    check("① 库里没有这个 SKU", await sku_row(code1), None)

    # ---------------- §2 扁平新增 × 产品删除（本次修复的核心） ----------------
    print()
    print("== 2. 扁平新增 SKU × 产品删除并发（POST /skus）==")
    p2 = await create_product(admin, f"{PREFIX}并发扁平-{STAMP}")
    code2 = f"{PREFIX}F2-{STAMP}"
    status, _, waited = await concurrent_case(
        product_id=p2,
        request=dict(
            method="POST",
            path="/skus",
            token=admin,
            body={"product_id": p2, "sku_code": code2, "name": "并发扁平"},
        ),
    )
    check_true("② 观察到真实锁等待（不是靠延时）", waited >= 1, f"等待中的会话 {waited}")
    check("② 删除先提交 → 新增被拒", status, 404)
    check("② 库里没有这个 SKU（修复前这里会留下孤儿）", await sku_row(code2), None)

    # ---------------- §5 新增先完成 → 随后删产品要连带删掉它 ----------------
    print()
    print("== 5. 新增先完成，随后删产品（连带软删）==")
    p5 = await create_product(admin, f"{PREFIX}先后-{STAMP}")
    code5 = f"{PREFIX}S5-{STAMP}"
    status, _ = call(
        "POST",
        "/skus",
        token=admin,
        body={"product_id": p5, "sku_code": code5, "name": "先后用例"},
    )
    check("⑤ 新增成功", status, 200)
    status, _ = call("DELETE", f"/products/{p5}", token=admin)
    check("⑤ 删产品成功", status, 200)
    row = await sku_row(code5)
    check_true(
        "⑤ 随后删产品把它名下的 SKU 一起软删了",
        row is not None and row[1] is not None,
        f"库里那行 = {row}",
    )

    # ---------------- §6 收尾一致性 ----------------
    print()
    print("== 6. 收尾：不该存在「产品已删、SKU 未删」 ==")
    async with engine.connect() as conn:
        orphan_local = int(
            (
                await conn.execute(
                    text(
                        "select count(*) from skus s join products p on p.id = s.product_id "
                        "where p.deleted_at is not null and s.deleted_at is null "
                        "and p.name like :p"
                    ),
                    {"p": f"{PREFIX}%"},
                )
            ).scalar_one()
        )
        orphan_all = int(
            (
                await conn.execute(
                    text(
                        "select count(*) from skus s join products p on p.id = s.product_id "
                        "where p.deleted_at is not null and s.deleted_at is null"
                    )
                )
            ).scalar_one()
        )
    check("⑥ 本次夹具范围内没有孤儿 SKU", orphan_local, 0)
    print(f"  （全库同类记录 {orphan_all} 条，仅供参考，不计入判定）")

    # ---------------- §7 清理 ----------------
    print()
    print("== 7. 清理 ==")
    await cleanup()
    check("⑦ 夹具已清干净", await live_sku_count(PREFIX), 0)

    print()
    if FAILURES:
        print(f"失败 {len(FAILURES)} 项：" + "、".join(FAILURES))
        return 1
    print("全部通过 ✓")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
