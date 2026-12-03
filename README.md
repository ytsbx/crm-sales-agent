# 报价驱动型销售 CRM + Sales Agent V1.1

面向国内销售团队（人民币、中文）的销售 CRM，核心是把
**客户 → 商机 → 选品 → 核价 → 报价（多版本 + 审批）→ 跟进 → 成交 → 订单 → 回款**
这条链管住，上面再盖一层能查数据、算价、提议动作的 Sales Agent（DeepSeek）。

**规模**：107 张 ORM 表、36 个后端业务模块、33 个前端页面组件；
回归清单见 `ops/check_suites.txt`，单元测试见 `backend/tests`，UI 冒烟见 `ops/smoke_ui.mjs`，另有 GitHub Actions CI
（接口对账用 `ops/api_gap.py`）。

## 先读哪份文档

| 你是谁 | 读这份 |
|---|---|
| **新接手的开发者 / agent** | 本 README 的启动与验证说明；质量审查与改动纪律见 [AGENTS](./AGENTS.md)；当前实现以代码、测试和 Git 提交为准 |
| 想知道当前质量状态和已修问题 | [QUALITY_GOAL](./QUALITY_GOAL.md)（目标与固定业务约束）、[QUALITY_PROGRESS](./QUALITY_PROGRESS.md)（逐轮记录） |
| 想知道整体设计与主流程 | [开发总设计文档](./CRM-Sales-Agent-V1.1-开发总设计文档.md)；需求 / 数据模型 / 接口 / UI / 架构基线见 01–05 号文档 |
| 要用它 / 给别人演示的人 | 本 README 的「启动」「演示账号」；界面自查与验收见 [31-前端视觉优化-接手说明](./31-前端视觉优化-接手说明.md) |
| **要写前端页面** | [30-前端约定-灰按钮要解释为什么](./30-前端约定-灰按钮要解释为什么.md)（禁用控件一律用 `GuardedButton`） |
| 要知道报价 / 核价口径 | [CRM完整实现方案](./CRM完整实现方案.md)；接口细节见 [03-API](./03-API-V1.1-接口设计文档.md) |
| OA、询价与打样的当前口径 | `docs/OA_QUOTATION_STAGE.md`、`docs/全流程走查与撤回点-20261125.md`；部门对照见 [天初OA部门对照](./天初OA部门对照-20261123.md) |
| 需求 / 数据模型 / 接口 / UI / 架构基线 | 01–05 号文档（source of truth） |

> 历史修复记录和交接快照不再单独保留在根目录；需要追溯时用
> `git log --all -- <文件路径>` 查看。当前有效的专项说明集中在 `docs/`。

---

## 目录结构

```text
CRM-Sales-Agent-V1.1/
├── 01…05 设计文档      PRD / ER / API / UI / 技术架构
├── 30 / 31            前端约定与视觉优化接手说明
├── QUALITY_*          质量目标与逐轮审查记录
├── CRM完整实现方案.md  业务口径与实现方案（代码注释有引用）
├── CRM-Sales-Agent-V1.1-开发总设计文档.md  总体设计基线
├── docs/              当前专项说明、验收与截图证据（OA、报价精度、售后流程）
├── backend/            FastAPI + SQLAlchemy(async) + Alembic
│   ├── app/core/       配置、数据库、统一响应、错误码、认证、审计、数据范围、
│   │                   相似度打分、引用校验、取号、定时调度
│   ├── app/modules/    33 个业务模块（model + schema + router + service）
│   ├── scripts/        seed.py 主数据 / seed_demo.py 全链路演示数据 / check_* 回归套件
│   └── tests/          pytest 纯函数单元测试（不连库不连网）
├── frontend/           React 19 + TypeScript + Vite + Semi Design
│   └── src/            app/ 路由菜单布局 · modules/ 页面 · shared/ 接口与组件
├── ops/                run_checks.sh（本地一键，与 CI 同清单）、smoke_ui.mjs、
│                       docker-compose.yml、*.ps1（仅 Windows）
└── stitch_remix_of_semi_design_sales_crm/   24 屏设计稿，只作视觉基线
```

## 依赖与端口

**只需要 PostgreSQL。** Redis 依赖已移除（零使用），单实例部署唯一真相源就是 PostgreSQL。

| 服务 | 地址 | 说明 |
|---|---|---|
| PostgreSQL | **127.0.0.1:5432**，库 `crm_sales_agent`，账号 `crm / crm123456` | 这台 Mac 上是原生安装 |
| 开发测试后端 | `127.0.0.1:8009` | FastAPI，使用独立开发数据库配置 `.env.development.local` |
| 生产后端 | 服务器 `crm-sales.service`，监听 `8010` | 通过 `https://crm.mandla.cn` 访问；开发测试不重启此服务、不写其数据库 |
| 开发前端 | `5275` | Vite，`/api` 代理到 8009（用 `VITE_API_PROXY_TARGET` 指定）；日常修改和界面检查使用此端口 |
| 生产前端 | `https://crm.mandla.cn` | nginx 托管发布构建；发布流程见 `ops/deploy/RELEASE.md` |

`ops/docker-compose.yml` 提供一套**可选的**独立容器（PG 5433 + Redis 6381），
用于"不想用本机数据库"或多人隔离的场景——**当前 .env 没用它**，要用的话把
`DATABASE_URL` 端口改成 5433 并删掉 `REDIS_URL`。

## 启动

### 后端

```bash
cd backend
cp .env.example .env.development.local    # 改 DATABASE_URL，指向独立开发库
uv venv --python 3.12 .venv               # 或 python -m venv .venv
uv pip install --python .venv/bin/python -r requirements.lock.txt
# 让迁移与种子使用同一份开发配置（不读取领导环境的数据库连接）
set -a
source .env.development.local
set +a
.venv/bin/python -m alembic upgrade head
.venv/bin/python -m scripts.seed          # 角色权限、部门账号、示例客户/产品/价格
.venv/bin/python -m scripts.seed_demo     # 可选：跑通报价→审批→订单→应收→回款，演示用
PYTHONPATH=. .venv/bin/python -m uvicorn app.main:app --env-file .env.development.local --host 127.0.0.1 --port 8009
```

`.env.development.local` 必须指定独立开发数据库；迁移、种子和接口回归也要显式指向开发库或一次性测试库。
Windows 把 `.venv/bin/` 换成 `.venv\Scripts\`。开发接口文档：<http://127.0.0.1:8009/docs>（仅 `DEBUG=true`）。

运行依赖以 Python 3.12 的 `backend/requirements.lock.txt` 为准。调整 `backend/requirements.txt` 后，在仓库根目录更新锁文件并提交两份文件。

```bash
uv pip compile backend/requirements.txt --python-version 3.12 --universal \
  --no-annotate --output-file backend/requirements.lock.txt
```

**改 Python 代码必须重启后端**（没有 `--reload`）。

### 前端

```bash
cd frontend && pnpm install && VITE_API_PROXY_TARGET=http://127.0.0.1:8009 pnpm dev --port 5275     # http://127.0.0.1:5275
```

### 让局域网同事访问

```bash
# 后端：--host 0.0.0.0
PYTHONPATH=. .venv/bin/python -m uvicorn app.main:app --env-file .env.development.local --host 0.0.0.0 --port 8009
```

`frontend/vite.config.ts` 已配 `host: true` + `allowedHosts: true`；
开发联调打开 `http://<本机IP>:5275`（Vite 代理走服务端转发，后端不必暴露也能用界面）。
给领导展示时直接使用生产站点 `https://crm.mandla.cn`，不要在开发库上造演示数据。

> ⚠️ 演示账号是弱口令（`admin123` / `123456`），局域网内任何人都能登进去改数据。
> 只发必要账号，别发 admin。

## 演示账号

| 账号 | 密码 | 角色 | 数据范围 | 实际能用的页面 |
|---|---|---|---|---|
| admin | admin123 | 管理员 | 全部 | 全部 + 系统设置（唯一入口） |
| lisi | 123456 | 销售主管 | 本部门及下级 | 业务全部 + 审批 + 价格中心 + 企业微信 |
| zhangsan | 123456 | 业务员 | 仅本人 | 线索/客户/商机/核价/报价/跟进/任务/订单 |
| wangwu | 123456 | 财务 | 全部 | **只有订单中心和回款中心**（其余无权限） |

## 怎么验证（改完必须跑）

```bash
# 必须显式指定「一次性隔离库的后端 + 一次性库」——不给就拒跑（2026-10-08 起）：
API_BASE=http://127.0.0.1:8009/api/v1 \
DATABASE_URL=postgresql+asyncpg://crm:***@127.0.0.1:5432/crm_iso_test \
  bash ops/run_checks.sh        # 静态检查 + pytest + 全部回归套件（与 CI 同清单）
node ops/smoke_ui.mjs           # 28 页 + 4 交互逐页截图、抓控制台报错（不依赖 Playwright）
```

**截图要人眼看一遍**——历史上靠截图抓到过"接口正常但界面出错"的问题。

> ⚠️ `scripts/check_*.py` 会**清库**，并且会留下 `CHK*` 前缀的测试数据、把价格权限改成 5%。
> **不要在验收/演示环境随手跑。**
>
> 2026-10-08 起，套件与 `run_checks.sh` 都**必须先过防呆**：`API_BASE` 不许指向
> 生产后端或开发联调后端（名单以 `backend/scripts/_test_support.py` 为准）、`DATABASE_URL` 必须是一次性库
> （`crm_iso*` / `crm_check*` / `crm_test*` 开头，或 `_test` 结尾），否则直接退出。
> 判据只有一处：`backend/scripts/_test_support.py`。真要在开发环境上临时跑一次，加
> `ALLOW_DEV_TARGETS=1`（明知故犯，会大声提醒）。
> 之前"不显式指定就直接跑"，等于在开发库上跑测试——开发库里因此留下过测试角色、
> 测试账号和订单残渣。
>
> **2026-10-09 补：`crm_prod` 也列入禁止名单。**
> 它在这之前**能通过防呆**（既不在黑名单、又不像一次性库），于是审查脚本直接打在
> 它上面，留下了 `Independent C3 audit ...` 这类夹具客户，混进了给人看的演示数据。
> 现在两个库都禁：`crm_sales_agent`（生产）、`crm_prod`（开发联调的演示库）。
> **要跑测试就新建一个一次性库**（`crm_check_xxx`），跑完删掉：
>
> ```bash
> createdb -h 127.0.0.1 -p 5432 -U crm crm_check_xxx    # 或用 psql 的 CREATE DATABASE
> cd backend && PYTHONPATH=. DATABASE_URL=postgresql+asyncpg://crm:crm123456@127.0.0.1:5432/crm_check_xxx \
>   .venv/bin/python -m alembic upgrade head && PYTHONPATH=. DATABASE_URL=... .venv/bin/python -m scripts.seed
> # 起一个指向它的后端（如 8009），然后把 API_BASE/DATABASE_URL 指过去跑套件
> ```
>
> 原因很直接：**演示库是给人看的，不是给脚本写删的。**
> `scripts/check_*.py` 会清库、会留 `CHK*` 夹具、会把价格权限改成 5%——
> 打在演示库上，界面里就会冒出测试数据，而且**只有跑测试的那个人知道怎么清**。

## 约定

- 多个会话并行开发时，先检查工作区差异，按文件或修改块提交；不要覆盖、还原或一并提交其他会话的修改。
- 历史修复记录、交接快照和测试截图已从工作目录清理；需要追溯时通过 `git log --all -- <文件路径>` 查看历史。

- 接口统一返回 `{ "code": 0, "message": "ok", "data": ... }`，非 0 即业务错误；
  错误码 = HTTP 状态 × 100 + 序号（40302 越数据范围、42204 版本锁定、42901 登录过于频繁…）
- 所有写接口都要校验权限并写审计日志；
- 业务数据按角色数据范围（self / department / department_and_sub / all）过滤，**禁止只靠前端隐藏**；
- 报价类数据必须存快照，已发送或已审批的版本不可原地修改；
- 数据库变更一律走 Alembic，禁止手改表结构；
- 未配置的外部集成一律明确报错，**不返回"看起来成功"的空结果**。
- 前端：**灰掉的控件必须解释为什么**（主人 2026-10-12 定）。写页面一律用
  `<GuardedButton>`（`shared/components/GuardedButton.tsx`）—— 一个标签同时做到
  "旁边常驻一行灰字"与"点一下弹提示"，不要手写包装 div；细节与例外清单见
  [30 号文档](./30-前端约定-灰按钮要解释为什么.md)。

完整约定与踩坑见 [30 号文档](./30-前端约定-灰按钮要解释为什么.md) 与
[31-前端视觉优化-接手说明](./31-前端视觉优化-接手说明.md)。

## 文件存储

本地磁盘（`backend/data/files`），但字段按对象存储设计（`storage_provider` + `object_key`）：

```text
STORAGE_PROVIDER=local
FILE_ROOT=data/files
MAX_UPLOAD_MB=20
```

换 MinIO/OSS 只需在 `app/modules/file/storage.py` 加一个适配器，业务表不用动。

## Sales Agent（DeepSeek）

```text
DEEPSEEK_API_KEY=sk-...
DEEPSEEK_BASE_URL=https://api.deepseek.com
DEEPSEEK_MODEL=deepseek-chat
```

未配置 Key 时明确提示"还没有配置模型"，其余功能不受影响。
20 个工具带三级风控：L1 自动执行（查询/核价）、L2 用户确认后执行（记跟进、建任务、建报价）、
L3 审批后执行（低价报价提交审批，Agent 自己批不了）。
每次调用写 `agent_executions`（含**当时的角色与数据范围快照**），写动作再写 `audit_logs`（来源 `AGENT`）。

## 企业微信 / ERP 集成（代码就绪，等凭据）

企微：部门与成员同步、外部联系人同步、待归一、离职继承、事件回调都已实现；
缺凭据时同步接口返回 `50202` 并点名缺哪个变量，**不会静默返回"成功 0 条"**。
回调地址：`https://<公网域名>/api/v1/webhooks/wecom/events`（企微要求公网 HTTPS）。

ERP：`SalesOrder → erp/service.py → ErpAdapter → 聚水潭/ERP321`，
CRM 订单状态固定六个值、由各 Adapter 的映射表翻译对方状态词，**换 ERP 时业务与前端都不用动**；
幂等靠 `erp_order_id` + `external_mappings` + 请求体 `idempotency_key`；未配置返回 `50203`。
还差聚水潭的 `sign` 签名算法（公司已有的 `erp-bridge` 里有一份可抄）。

## 应用发布

生产应用发布统一使用 [统一发布入口](ops/deploy/RELEASE.md)：同一 Git SHA 构建前后端，默认只预检；正式执行需明确授权并加 `--apply`，验证两端文件、公网入口和后端健康后才记成功，失败恢复两端。不要以单独上传前端或推送 Git 作为完整发布成功的依据。

## 用脚本测接口时的两个坑

1. **Windows PowerShell 5.1 发中文 JSON 必须显式转 UTF-8**，否则服务端收到乱码，
   看起来像"明明有华东费率却匹配不到"。排查先用纯 ASCII 值跑一遍。
2. **不要同时留多个后端进程**：两个 supervisor 会各起一个 uvicorn，
   一个绑定失败却仍在跑，表现为"代码是新的、接口返回旧的"。
