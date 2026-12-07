"""套件之间共用的测试辅助（不是业务代码，不进任何接口路径）。

只放**多个套件真正重复、且写错一次就会全体踩坑**的东西：

1. `align_id_sequences` —— 把自增序列只向前推（见下）；
2. `require_api_base` / `require_isolated_db` —— **防呆**，见「防呆」一节。

## 防呆：测试一律不许打到开发后端 / 正式库（2026-10-08 加）

起因：套件从前直接写默认值
`os.environ.get("API_BASE", "http://127.0.0.1:8000/api/v1")`，而 `backend/.env`
里的 `DATABASE_URL` 指向开发库 `crm_sales_agent`。于是**不显式指定就等于"在正式库上
跑测试"**：2026-09-28 ~ 10-06 之间，开发库里陆续留下一个探针角色（还挂在张三账号上）、
4 个 `chk_*` 测试账号、两条测试线索、一张已取消订单和一个复购商机。

现在规则只有这一处：

- `API_BASE` 必须**显式给**，不给就退出 —— 不许再用"默认 8000"；
- 地址不许指到 **8000**（开发后端），也不许不是本机；
- `DATABASE_URL` 必须**显式给**，且库名必须是**一次性库**
  （`crm_iso*` / `crm_check*` / `crm_test*` 开头，或 `_test` 结尾）。

⚠️ 关键点：这里读的是**环境变量**，不是 `app.core.config` 里的值。
`backend/.env` 的 `DATABASE_URL` 只会被 pydantic 读进 settings，**不会**进
`os.environ` —— 所以"`os.environ` 里没有 `DATABASE_URL`"恰好等价于
"调用方没有明确指定一个测试库"，正是要拦的那一种。也因此这两个函数必须在
`import app.*` **之前**调用：settings 在 import 时就决定了连哪个库。

真要拿开发库/开发后端临时验一次，设 `ALLOW_DEV_TARGETS=1`（明知故犯，会大声提醒）。

## `align_id_sequences` 为什么值得抽出来

这段 SQL 原先在两个套件里各写了一遍，写法是
`setval(seq, max(id) + 1, false)` —— 看上去没问题，其实是**双向**的：
它把游标设到"当前最大 id 之后"，**不管游标原本已经走到哪里**。

只要库里发生过"插了又删"（回归套件天天这么干），`max(id)` 就会**小于**序列
已经走过的位置。这时 `setval(max(id) + 1)` 是把游标**往回拨**，于是接下来新建的
行会去复用一批"历史上用过、后来删掉"的 id。id 复用本身不致命，但它会让**没有外键
的历史留痕**（如 `customer_merge_logs`）与新数据撞号——查询按 id 去捞留痕，捞到的
是上一轮留下的记录，业务逻辑据此得出一堆莫名其妙的结论（实测症状：回收站套件的
"最终有效客户"解析成 `None`，约 2~4 次全量回归红 1 次，且单独跑永不复现）。

正确写法是**只向前推**：取 `greatest(max(id) + 1, 序列当前值 + 1)`。
这样无论序列是被谁、以什么顺序动过，新 id 永远高于历史峰值，不可能撞上旧记录。
"""

import os
from urllib.parse import urlparse

from sqlalchemy import text

__all__ = ["align_id_sequences", "require_api_base", "require_isolated_db"]

#: 非一次性后端（**不该被测试打到**）：生产 8000 + 开发联调 8008
DEV_PORTS = {8000, 8008}
#: 非一次性库（**不该被测试连上**）：
#:   crm_sales_agent  生产/领导用
#:   crm_prod         开发联调用（5274 那套），**里面是给人看的演示数据**
#:
#: ⚠️ `crm_prod` 是后补的（2026-10-09）。在这之前它既不在黑名单、也不像一次性库
#: （不带 `crm_iso`/`crm_check`/`crm_test` 前缀，也不以 `_test` 结尾），于是**被放行** ——
#: 实测留下了 `Independent C3 audit ...` 这类审查夹具客户，混进了给领导/自己看的演示数据。
#: 规则：**测试一律用一次性库**；演示库是给人看的，不是给脚本写删的。
#: 绝不能被**探针/测试**写入的库。
#:
#: ⚠️ 主人 2026-10-14 明确过："5173 那个是给 leader 用的，所有改动先对 5274 弄，
#: 不要往 5173 丢垃圾数据"。对应关系：
#:   · **5173** = 生产静态服务 + 后端 8000 → 库 `crm_sales_agent`（leader 在用）；
#:   · **5274** = 开发服务（vite） + 后端 8008 → 库 `crm_prod`（随便造）。
#: 所以"验收/探针"一律打 5274（或一次性隔离库），**不要打 5173**。
#: 我自己就在 5173 上造过两条"上线核对-分配"客户，直到主人指出才清掉 ——
#: 这个名单就是防那件事再发生。
DEV_DATABASES = {"crm_sales_agent", "crm_prod"}
#: 一次性库的命名规则（前缀或后缀命中其一即可）
ISOLATED_DB_PREFIXES = ("crm_iso", "crm_check", "crm_test")
ISOLATED_DB_SUFFIXES = ("_test",)
#: 逃生口：显式声明"我知道那是开发环境，我非要打"
ALLOW_ENV = "ALLOW_DEV_TARGETS"
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def _escape_hatch_on() -> bool:
    return (os.environ.get(ALLOW_ENV) or "").strip() == "1"


def _warn_escape_hatch(what: str) -> None:
    """放行了也得让人看见 —— 静默放行等于没有这道闸。"""
    print("!" * 72)
    print(f"!! 明知故犯模式（{ALLOW_ENV}=1）：{what}")
    print("!! 跑测试会真的写进它，后果自己承担。")
    print("!" * 72)


def require_api_base() -> str:
    """取接口地址，守住"不许打到开发后端"。返回去掉尾部斜杠的地址。

    没给就退出（**不给默认值**）：默认值本身才是问题 —— 它会让人以为
    "什么都没配也能跑"，而实际上跑的是开发后端。
    """
    base = (os.environ.get("API_BASE") or "").strip().rstrip("/")
    if not base:
        raise SystemExit(
            "必须显式设置 API_BASE（测试会真的建/改数据，不能默认打到开发后端 8000）。\n"
            "  例：API_BASE=http://127.0.0.1:8001/api/v1 "
            "DATABASE_URL=postgresql+asyncpg://crm:***@127.0.0.1:5432/crm_iso_test \\\n"
            "        PYTHONPATH=. .venv/bin/python scripts/<套件>.py"
        )
    parsed = urlparse(base)
    host = (parsed.hostname or "").lower()
    if host not in _LOOPBACK:
        raise SystemExit(f"API_BASE 不是本机地址，拒绝跑：{base}")
    if parsed.port in DEV_PORTS:
        if not _escape_hatch_on():
            raise SystemExit(
                f"API_BASE 指向 {parsed.port}（开发后端），拒绝跑：{base}\n"
                f"  测试会真的写库。真要临时验一次，设 {ALLOW_ENV}=1。"
            )
        _warn_escape_hatch(f"API_BASE 指的是开发后端 {base}")
    return base


def require_isolated_db() -> str:
    """守住"不许连正式库"，返回库名。

    必须在 `import app.*` **之前**调用：settings 在 import 时就定下了连哪个库，
    那之后再拦已经晚了（引擎已经指过去了）。
    """
    url = (os.environ.get("DATABASE_URL") or "").strip()
    if not url:
        raise SystemExit(
            "必须显式设置 DATABASE_URL（一次性隔离库：库名以 crm_iso / crm_check / "
            "crm_test 开头，或以 _test 结尾）。\n"
            "  不设的话会悄悄读到 backend/.env 里的开发库 crm_sales_agent。"
        )
    name = url.rsplit("/", 1)[-1].split("?")[0]
    if name in DEV_DATABASES:
        if _escape_hatch_on():
            _warn_escape_hatch(f"DATABASE_URL 指的是开发库 {name}")
            return name
        raise SystemExit(
            f"拒绝执行：DATABASE_URL 指向**不能给测试用的库** {name}。\n"
            f"  · crm_sales_agent 是 5173（给 leader 用的那套）的库，只读不写；\n"
            f"  · crm_prod 是 5274（开发）的库，要造数据请用它，或建一次性隔离库。\n"
            f"  要临时验一次，设 {ALLOW_ENV}=1。"
        )
    if not (name.startswith(ISOLATED_DB_PREFIXES) or name.endswith(ISOLATED_DB_SUFFIXES)):
        raise SystemExit(
            f"拒绝执行：库名 {name!r} 不是一次性隔离库"
            f"（须以 {'/'.join(ISOLATED_DB_PREFIXES)} 开头，或以 _test 结尾）"
        )
    return name


async def align_id_sequences(session, tables) -> None:
    """把 `tables` 各自的 id 自增序列**只向前**推到现有数据之后。

    `session` 由调用方提供（本函数不 commit：跟着调用方的事务一起提交）。
    表名由调用方以**字面量**给出（不接收外部输入），因此可以安全地拼进 SQL。

    对每一张表做的是：

        setval(seq,
               greatest(coalesce(max(id), 0) + 1,
                        coalesce(pg_sequence_last_value(seq), 0) + 1),
               false)

    - `coalesce(max(id), 0) + 1`：序列至少要高于现有数据，否则紧接着的
      自增插入会撞主键（这是原写法**想**解决的问题）；
    - `pg_sequence_last_value(seq) + 1`：序列原本走到哪儿就至少停在哪儿，
      不再回拨（这是原写法**没**考虑到的另一半）；
    - 取两者的较大值，两种毛病一起解决。

    表没有 id 序列时（`pg_get_serial_sequence` 返回 NULL）直接跳过，不报错。
    """
    for table in tables:
        sequence = (
            await session.execute(
                text("select pg_get_serial_sequence(:t, 'id')"), {"t": table}
            )
        ).scalar_one_or_none()
        if sequence is None:
            continue
        await session.execute(
            text(
                "select setval("
                "  pg_get_serial_sequence(:t, 'id'),"
                "  greatest("
                f"    coalesce((select max(id) from {table}), 0) + 1,"
                "    coalesce(pg_sequence_last_value("
                "      pg_get_serial_sequence(:t, 'id')::regclass), 0) + 1"
                "  ),"
                "  false"
                ")"
            ),
            {"t": table},
        )


def confirm_freight_before_submit(call, token: str, version_id: int, amount: str = "0"):
    """提交审批**之前**先把运费确认掉（2026-10-12 口径：运费闸前置到这一环）。

    ## 为什么套件都要走这一步

    从前"确认运费"只在「标记已发送」那一刻硬校验，而版本一提交审批就锁死、
    费用入口只对草稿开放 —— 报批时没填运费的单一律死锁（发送时才发现，
    撤回又只对「审批中」有效），只能新建版本重走审批。闸门提前之后，
    **正规流程变成"先确认运费、再提交审批"**，所以套件也要照这个顺序走。

    ⚠️ **别把这个助手当成"绕过校验"**：它不是改库、不是关开关，
    而是照真实业务的顺序多做一个正当动作（0 元运费也要显式填 0）。
    运费闸本身有没有生效，由 `check_freight_deadlock.py` 专测。

    用法（把原来的提交调用换成它）：

        status, res = confirm_freight_before_submit(call, token, version_id)
    """
    return call(
        "POST",
        f"/quote-versions/{version_id}/charges",
        token,
        {"charge_type": "logistics", "description": "实际运费（套件夹具）", "amount": amount},
    )


async def force_sample_review(session, sample_id: int, status: str, *, reason: str | None = None) -> None:
    """把打样单置为指定审批结果（approved / rejected）——套件造审批态用。

    ## 为什么需要它

    打样审批自 bdd6efc9 起统一收口到天初 OA（本地 POST /samples/{id}/approve|resubmit
    一律 409「打样审批统一在天初 OA 办理」），approved/rejected 只由 OA 审批同步写入。
    接口套件没有外部 OA 可用，造审批结果走**直插**：样品状态 + 一条 approved/rejected
    的 OA 审批记录（`require_sample_approved` 闸门查的是 oa_instances，光改
    sample_requests.status 过不了闸 —— smoke_ui 踩过）。

    ⚠️ 这不是"绕过校验"：顺序守卫本身（没批准不能登记制作/寄样）由各套件照旧断言，
    这里只负责把"审批结果"这个**前置事实**造出来（等价 OA 同步写入）。
    只动 pending/rejected 的样品（状态机合法入口）；0 行更新抛错，不静默。

    用法（把原来的 approve/reject 调用换成它）：

        await force_sample_review(session, sample_id, 'approved')
        await force_sample_review(session, sample_id, 'rejected', reason='规格没写清')
    """
    from datetime import UTC, datetime
    from uuid import uuid4

    from sqlalchemy import text

    if status not in ("approved", "rejected"):
        raise ValueError(f"status 只能是 approved/rejected，收到 {status!r}")
    now = datetime.now(UTC)
    row = (
        await session.execute(text("SELECT version FROM sample_requests WHERE id=:id"), {"id": sample_id})
    ).first()
    if row is None:
        raise RuntimeError(f"样品 {sample_id} 不存在")
    result = await session.execute(
        text(
            "UPDATE sample_requests SET status=:st, approved_at=:now, reject_reason=:rr "
            "WHERE id=:id AND status IN ('pending','rejected')"
        ),
        {"st": status, "now": now, "rr": reason, "id": sample_id},
    )
    # 阶段小条（91cf2fc5 B09-01）：闸门不再认「整体大章 approved」，
    # result.business_stages.sample.status 必须是 approved 才放行正式动作。
    milestone = (
        '{"business_stages": {"sample": {"status": "approved"}}}' if status == "approved" else None
    )
    await session.execute(
        text(
            "INSERT INTO oa_instances "
            "(inquiry_id, inquiry_version, oa_type, idempotency_key, submit_round, provider, status, result, created_at, updated_at) "
            "VALUES (:sid, :ver, 'sample', :key, 1, 'self_oa', :st, CAST(:result AS jsonb), :now, :now)"
        ),
        {
            "sid": sample_id,
            "ver": int(row.version or 1),
            "key": f"chk-review-{sample_id}-{uuid4().hex}",
            "st": status,
            "result": milestone,
            "now": now,
        },
    )
    if result.rowcount != 1:
        raise RuntimeError(f"样品 {sample_id} 未能置为 {status}（状态不是 pending/rejected）")
    if status == "approved":
        # 2026-11-26 起，现有产品的寄样还有一道 CRM 内「寄样审批」。
        # 这里只给**非定制件**补一条 approved 审批实例；定制件仍走原询价 OA 闸门。
        await force_sample_ship_approval(session, sample_id)
    await session.commit()


async def force_sample_ship_approval(session, sample_id: int) -> None:
    """给现有产品打样单造一条 approved 的寄样审批实例（测试夹具）。

    只补前置审批事实，不绕过后续状态机；定制件（有询价来源/明细挂询价）不补，
    因为它们的寄样凭原询价审批，补了反而会让审批中心多出一条无关记录。
    """
    from datetime import UTC, datetime

    from sqlalchemy import text

    now = datetime.now(UTC)
    await session.execute(
        text(
            "INSERT INTO approval_definitions (code, name, business_type, status, created_at) "
            "VALUES ('sample_shipment', '寄样审批', 'sample_shipment', 'active', :now) "
            "ON CONFLICT (code) DO NOTHING"
        ),
        {"now": now},
    )
    await session.execute(
        text(
            "INSERT INTO approval_instances "
            "(definition_id, business_type, business_id, applicant_id, status, current_node, "
            " summary, created_at, finished_at) "
            "SELECT d.id, 'sample_shipment', s.id, s.owner_id, 'approved', 'manager', "
            "       CAST(:summary AS jsonb), :now, :now "
            "FROM sample_requests s "
            "JOIN approval_definitions d ON d.code='sample_shipment' "
            "WHERE s.id=:sid "
            "  AND NOT EXISTS (SELECT 1 FROM approval_instances ai "
            "                  WHERE ai.business_type='sample_shipment' "
            "                    AND ai.business_id=s.id AND ai.status='approved') "
            "  AND COALESCE(s.source_context->>'type','') <> 'inquiry' "
            "  AND NOT EXISTS (SELECT 1 FROM sample_items si "
            "                  WHERE si.sample_request_id=s.id AND si.inquiry_id IS NOT NULL)"
        ),
        {
            "sid": sample_id,
            "summary": '{"carrier":"测试夹具","shipping_fee":null,"note":"测试夹具"}',
            "now": now,
        },
    )


async def ensure_customer_follower(customer_id: int, username: str = "admin") -> None:
    """测试夹具：确保客户至少有一名跟进人（下单/交接的前置条件）。

    仅用于测试准备，不改变业务判据：正式代码仍要求客户有跟进人才能下单。
    """
    from sqlalchemy import select

    from app.core.database import SessionLocal
    from app.modules.customer.model import CustomerFollower
    from app.modules.user.model import User

    async with SessionLocal() as session:
        user_id = (
            await session.execute(select(User.id).where(User.username == username))
        ).scalar_one()
        exists = (
            await session.execute(
                select(CustomerFollower.id).where(
                    CustomerFollower.customer_id == customer_id,
                    CustomerFollower.user_id == user_id,
                    CustomerFollower.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if exists is None:
            session.add(
                CustomerFollower(
                    customer_id=customer_id,
                    user_id=user_id,
                    source="fixture",
                    created_by=user_id,
                )
            )
            await session.commit()
