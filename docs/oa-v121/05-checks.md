# 本地验收结果

2026-12-16，OA 参考提交 f19b4bf。未使用真实员工、客户、生产密钥或正式库。

| 项目 | 结果 | 证据范围 |
|---|---|---|
| 登录 | 通过 | 模拟发现文档与令牌端点，用临时 RSA 密钥签验，覆盖 PKCE、错误 state、nonce、签名、签发方、受众、过期、未映射、跨企业、撤权、超时、两设备及旧会话切换 |
| 审批 | 通过 | 合成询价，模拟 OA 证据，覆盖整单、阶段、缺节点、重复节点、摘要冲突、撤回、旧轮、错误阶段和超时 |
| 待办 | 通过 | 内存 SQLite 及独立 PostgreSQL 验证首派、改派、取消、回滚。模拟查证、404 原文重投和应用回执。四种状态与交付事件样例通过 OA task_snapshot.schema.json 格式验证 |
| 数据库 | 通过 | 新建私有套接字 PostgreSQL 实例，空库升级至 0a121d15b001，退回 b417dcd1a681 再升级，已关闭实例 |
| 前端 | 通过 | TypeScript 编译及 Vite 临时目录构建，尚未实机点击 |
| 专项回归 | 413 通过 | 含新增 26 项。测试替身有未等待协程警告，未作为双端通过证据 |

在 backend 目录运行本地回归

```sh
.venv/bin/python -m pytest tests/test_oa_*.py tests/test_auth_session_expiry.py tests/test_task_*.py tests/test_native_oa_account_binding.py tests/test_inquiry_oa_submission.py tests/test_customer*.py -q -o addopts=''
```

## 待双方实测

1. 同一员工在 OA 内嵌和 CRM 直达进入同一原单，验证当前设备退出、全部退出、撤权及跨企业拒绝。
2. 同一测试单核对提交摘要、真实审批 UUID 和实际节点，执行改图、迟到、撤回及查证失败。独立记录生产放行依赖。
3. 首派、改派、办结与撤销分别收集事件编号和真实回执。验证同号异文、乱序、缺人员、旧链接及回查服务不可用。
4. 测试记录保留版本、请求号、原单号、预期、实测和责任端。排除登录码、密钥及客户敏感内容。

## 2026-12-16 首轮交接复测

- 在 backend 执行 `.venv/bin/python -m scripts.check_oa121_readiness`。只读配置，未满足时返回 1，不能替代端到端验收。按本次建议的整单打样和分阶段询价模板检查。当前本机 13 项待核对，未开启强制登录。
- 在 backend 执行 `.venv/bin/python -m pytest tests/test_oa*.py tests/test_native_oa_account_binding.py tests/test_inquiry_oa*.py tests/test_task*.py -q -o addopts=''`，263 项通过，隔离测试。类型检查、Vite 构建通过。
- 本机具备 Chrome 和 Node 可解析的 playwright-core 时，从仓库根目录执行 `node ops/qa/oa121-browser.cjs 前端构建目录`。请求全部模拟，任务 7 在无会话、过期会话下经换码回到原任务，有效会话直达。已改派时拒绝，换码失败提示，禁用时保留原登录。6 项通过。
- 测试部署单独确认 HTTPS 回调和 /tasks/* 均落前端，/api/ 与 /integration/v1/tasks/ 转到后端。确认实际迁移版本与 0a121d15b001 对齐，检查在途单及投递队列，按[首轮联调清单](06-OA首轮联调配合清单.md)记录真实证据。
