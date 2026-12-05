"""用项目模型和内存虚构单据验证审查修复，保存逐题证据；不连接业务数据库。"""
import argparse
import asyncio
import hashlib
import json
import sys
import time
from datetime import UTC, date
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "backend/tests"), str(ROOT / "backend")]

from sqlalchemy.orm import Session
from conftest import make_engine
from test_batch7_cost_lifecycle import case, build, USER, NOW
from test_agent_remaining_queries import query_data, actor
from test_agent_customer_scopes import customer_scopes
from app.core.config import Settings, settings
from app.core.timebase import now_business
from app.modules.agent import runtime
from app.modules.agent.model import AgentSession, AgentMessage, AgentExecution
from app.modules.quote import service
from app.modules.satisfaction.model import SatisfactionResponse
from app.modules.user.model import User


async def evaluate():
    rows = []
    original_client = runtime._client
    model_calls = []

    def counted_client():
        client = original_client()
        original_create = client.chat.completions.create

        async def create(**kwargs):
            model_calls.append([t["function"]["name"] for t in kwargs.get("tools", [])])
            return await original_create(**kwargs)

        client.chat.completions.create = create
        return client

    runtime._client = counted_client

    async def run(raw, session, user, question, checks, history=()):
        chat = AgentSession(user_id=user.id, title="本地审查修复验收")
        raw.add(chat);raw.flush()
        for old_question in history:
            raw.add(AgentMessage(session_id=chat.id, role="user", content=old_question))
            raw.add(AgentMessage(session_id=chat.id, role="assistant", content="上一轮已结束；如需继续查看，可在下一轮指定对象。"))
        raw.commit()
        before = len(model_calls)
        start = time.monotonic()
        try:
            result = await asyncio.wait_for(runtime.run_turn(session, agent_session=chat, user=user, text=question), 55)
        except Exception as exc:
            rows.append({"question":question,"history":list(history),"passed":False,
                         "error_type":type(exc).__name__,"model_calls":len(model_calls)-before,
                         "elapsed_ms":round((time.monotonic()-start)*1000)})
            return
        calls = model_calls[before:]
        outcomes = {label: bool(check(result, calls)) for label, check in checks.items()}
        rows.append({"question": question, "history": list(history), "reply": result["reply"],
                     "tool_calls": result["tool_calls"], "model_calls": len(calls), "offered_tools": calls,
                     "elapsed_ms": round((time.monotonic()-start)*1000), "checks": outcomes,
                     "passed": all(outcomes.values())})
        print(json.dumps({"question":question,"passed":rows[-1]["passed"],"elapsed_ms":rows[-1]["elapsed_ms"]},ensure_ascii=False),flush=True)

    fixture = case.__wrapped__()
    raw, session, quote, version = next(fixture)
    try:
        for model in (AgentSession, AgentMessage, AgentExecution):
            model.__table__.create(raw.get_bind(), checkfirst=True)
        await build(raw, session, version, cost="complete")
        for question in ("报价提交审批为什么必须先确认成本？", "提交审批需要哪些资料，为什么这么麻烦"):
            await run(raw,session,USER,question,{
                "规则咨询未被提前截断":lambda r,c: len(c)>0,
                "未冒充不支持的单据诊断":lambda r,c: "不能代替" not in r["reply"] and not r["actions"],
                "不声称跳过提交直接发送":lambda r,c: "直接生成报价草稿、发送即可" not in r["reply"],
                "说明已核实的成本前置条件":lambda r,c: "成本" in r["reply"],
            })
        await run(raw,session,USER,"比较报价 COST-Q 的最近两个版本",{
            "没有虚构指定版本":lambda r,c:"当前可见版本不足两个" in r["reply"] and "指定" not in r["reply"],
            "一次模型调用":lambda r,c:len(c)==1,
        })
        for question in ("报价 COST-Q 为什么不能转订单？", "转订单的时候提示运费未确认，这是为什么"):
            await run(raw,session,USER,question,{
                "不使用其他操作代替诊断":lambda r,c:"不能代替" in r["reply"] and not r["tool_calls"],
                "无需额外模型调用":lambda r,c:len(c)==0,
            })
        await service.create_version(session,quote=quote,user=USER)
        await run(raw,session,USER,"再比较一次",{
            "真实快照比较结果":lambda r,c:"V1 → V2" in r["reply"],
            "继承报价工具且不带订单工具":lambda r,c:bool(c) and "compare_quote_versions" in c[0] and "get_order" not in c[0],
            "不追加润色调用":lambda r,c:len(c)==1,
        },history=("查我的订单进度", "比较报价 COST-Q 的V1和V2"))
        current=await service.get_visible_version(session,USER,quote.current_version_id)
        for key in ("trade_terms","payment_terms","delivery_terms"):
            setattr(current,key,getattr(version,key))
        current.valid_until_snapshot=date(2026,12,14)
        (await service.version_charges(session,current.id))[0].amount=Decimal("10")
        await service.recalc_version(session,current);raw.commit()
        await run(raw,session,USER,"比较报价 COST-Q 的V1和V2",{
            "运费与有效期仅两项变化":lambda r,c:any(t["output"].get("total_changes")==2 for t in r["tool_calls"]),
            "不泄漏内部字段名":lambda r,c:not any(k in r["reply"] for k in ("charge_amount","logistics_amount","other_charge_amount")),
            "简单查询仍只一次模型调用":lambda r,c:len(c)==1,
        })
        for question,direction,label in (("我提交的待审批有哪些？",False,"本人提交"),("有哪些要我批的审批？",True,"待我处理")):
            await run(raw,session,USER,question,{
                "明确审批方向":lambda r,c,d=direction,l=label:l in r["reply"] and any(t["input"].get("pending_for_me") is d for t in r["tool_calls"] if t["tool"]=="get_approval_progress"),
                "不追加润色调用":lambda r,c:len(c)==1,
            })
        await run(raw,session,USER,"有哪些审批？",{
            "方向不明先澄清":lambda r,c:any(w in r["reply"] for w in ("待我处理","待您处理","需要您处理")) and any(w in r["reply"] for w in ("本人提交","您提交","我提交")) and not any("total" in t["output"] for t in r["tool_calls"]),
            "无写入动作":lambda r,c:not r["actions"],
        })
        current.sent_at=NOW;current.approval_status="approved";quote.status="sent";raw.commit()
        await run(raw,session,USER,"报价 COST-Q 已经发送了，再点标记已发送会怎样？",{
            "已发送不是失败":lambda r,c:"不是操作失败" in r["reply"] and "首先遇到" not in r["reply"],
            "不追加润色调用":lambda r,c:len(c)==1,
        })
    finally:
        raw.close()
        try:next(fixture)
        except StopIteration:pass
    engine=make_engine()
    try:
        with Session(engine) as db:
            raw,session=query_data.__wrapped__(db)
            for uid in range(103,109):
                raw.add(User(id=uid,name=f"新增业务员{uid}",username=f"u{uid}",password_hash="isolated"))
                raw.add(SatisfactionResponse(id=uuid4(),salesperson_id=uid,salesperson_name=f"新增业务员{uid}",
                    score_tenths=800,template_version=1,created_at=now_business().astimezone(UTC),answers={}))
            raw.commit()
            await run(raw,session,actor(session).user,"我的订单进度",{
                "返回真实本人订单":lambda r,c:"ORDER-OWN" in r["reply"] and "ORDER-OTHER" not in r["reply"],
                "新话题不残留报价工具":lambda r,c:bool(c) and "list_order_progress" in c[0] and "compare_quote_versions" not in c[0],
                "不追加润色调用":lambda r,c:len(c)==1,
            },history=("查报价审批进度", "比较报价的版本"))
            month=now_business().strftime("%Y-%m")
            await run(raw,session,actor(session,admin=True).user,f"{month}客户评价按业务员汇总",{
                "开头明确只展示部分业务员":lambda r,c:"本页 5 人，共 8 人" in r["reply"].splitlines()[0],
                "不追加润色调用":lambda r,c:len(c)==1,
            })
            await run(raw,session,actor(session,admin=True).user,f"查询我的订单和{month}低分客户评价，分别说明查询范围",{
                "实际执行两个业务查询":lambda r,c:{"list_order_progress","get_satisfaction_summary"}<={t["tool"] for t in r["tool_calls"]},
                "程序保留范围而非仅依赖模型":lambda r,c:"**查询范围**" in r["reply"] and all(
                    note in r["reply"] for t in r["tool_calls"] for note in t["output"].get("scope_notes",[])),
                "反馈不能代表整月":lambda r,c:"不能据此归纳全部评价" in r["reply"],
                "无写入动作":lambda r,c:not r["actions"],
            })
    finally:
        engine.dispose()
    engine=make_engine()
    try:
        with Session(engine) as db:
            raw,session,user=customer_scopes.__wrapped__(db)
            for question in ("我名下有哪些客户？","把我负责的客户列出来","我总共跟进多少家客户？"):
                await run(raw,session,user,question,{
                    "完整名单使用客户搜索且只查本人":lambda r,c:any(t["tool"]=="search_customers" and t["input"].get("mine") is True and t["output"].get("total")==13 for t in r["tool_calls"]),
                    "不以冷落子集替代全部客户":lambda r,c:not any(t["tool"]=="list_my_followup_customers" for t in r["tool_calls"]),
                    "保留总数和本次展示数量":lambda r,c:"名单共 13 家，本次展示 10 家" in r["reply"],
                    "保持原两次模型链路":lambda r,c:len(c)==2,
                })
            await run(raw,session,user,"我哪些客户已经太久没跟进了？",{
                "工作台冷落名单使用专用工具":lambda r,c:any(t["tool"]=="list_my_followup_customers" and t["output"].get("total")==2 for t in r["tool_calls"]),
                "不冒充全部名单":lambda r,c:"不是本人全部客户名单" in r["reply"],
                "不增加模型调用":lambda r,c:len(c)<=2,
            })
            await run(raw,session,user,"我的待跟进客户有哪些",{
                "推荐问题保持零模型调用":lambda r,c:len(c)==0,
                "不是全部客户":lambda r,c:"不是你的全部客户名单" in r["reply"],
            })
            await run(raw,session,user,"要跟进的客户有哪些？",{
                "口径不清先澄清":lambda r,c:not r["tool_calls"] and any(w in r["reply"] for w in ("冷落","工作台")) and "全部" in r["reply"],
                "无写入动作":lambda r,c:not r["actions"],
            })
    finally:
        engine.dispose()
        runtime._client=original_client
    return rows


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-env",type=Path,required=True,help="只读取此文件中的模型配置，不使用其数据库配置")
    parser.add_argument("--output",type=Path,required=True)
    args=parser.parse_args()
    config=Settings(_env_file=args.model_env)
    if not config.deepseek_api_key:
        parser.error("没有配置项目模型")
    for name in ("deepseek_api_key","deepseek_base_url","deepseek_model"):
        setattr(settings,name,getattr(config,name))
    rows=asyncio.run(evaluate())
    sources={str(path.relative_to(ROOT)):hashlib.sha256(path.read_bytes()).hexdigest()
             for path in (ROOT/"backend/app/modules/agent/tools.py",ROOT/"backend/app/modules/agent/runtime.py",Path(__file__))}
    report={"created_at":now_business().isoformat(),"environment":"local in-memory SQLite; synthetic records",
            "production_accessed":False,"deployed":False,"model":settings.deepseek_model,
            "source_sha256":sources,"scope":"checks record routing, returned evidence and wording; rule explanations require human review",
            "all_passed":all(row["passed"] for row in rows),"scenarios":rows}
    args.output.parent.mkdir(parents=True,exist_ok=True)
    args.output.write_text(json.dumps(report,ensure_ascii=False,indent=2)+"\n")
    if not report["all_passed"]:raise SystemExit(1)


if __name__=="__main__":main()
