# CRM 存量跟进待办补投与 OA 统一免登

测试候选位于 `codex/oa-v121-crm` 本地工作树，基线为 `c966b37`。

## 按范围补投历史跟进待办

在 `backend` 目录使用现有 CRM 配置运行。先在 OA 核对来源、环境和已启用的 `crm.followup` 路由，确认 `scope_ref`、收件和回查凭据。按员工核对同企业在职 OA 账号与 CRM 经办人，在 OA 为指定来源登记有效 `PersonMapping`，并授权同一个 `scope_ref`。OA 的受控命令为 `configure_connector map`，接收来源 UUID、`--person` 来源人员引用、`--user` OA 员工 UUID 和 `--scope`。

CRM 的 `OA_TASK_SOURCE`、`OA_TASK_SCOPE`、`OA_BASE_URL`、`OA_TASK_TOKEN` 和 `OA_TASK_LOOKUP_TOKEN` 必须与该对接一致。每条 `--assignee` 显式传入已核对的 `CRM_ID=person_ref`。没有覆盖配置时，人员引用是 `crm-user-{id}`。设置了 `OA_TASK_ASSIGNEES` 时，以实际配置值为准。

```sh
python -m scripts.backfill_oa_followups \
  --source urn:tongxu:example:crm --scope sales --limit 200 \
  --assignee 101=crm-user-101 --assignee 102=sales-102
```

示例中的人员和来源是占位。默认预览，审核后在相同参数后加 `--apply` 才入队。结果返回候选任务 ID、经办人及源状态，还有入队 ID 和执行时已失去资格的 ID。分批时把返回的 `next_after_id` 作为下一批的 `--after-id`，直至返回空值。数据库或操作中断时可从上一批游标重跑，已入队的任务会跳过。

候选来自 CRM `tasks`。客户须为 active 且未软删，经办人须在明确核对范围内、账号在职，并有现行任务查看和办理权限。只收 `pending`、`doing` 的 `followup`，有任一版本 Outbox 的任务都跳过。执行时按账号、客户、任务顺序加锁，再复核当前状态、关联、经办人和已有事件。沿用第一次普通更新的快照格式，以 revision 和对象 version 均为 1 写入现有 `oa_task_events`。定时投递沿旧收件和回查协议处理。原单字段、时间戳和处理历史不变。

## OA 内嵌统一免登

OA 内嵌入口继续使用 CRM `GET /api/v1/auth/oidc/start?next=/workbench` 或指定的 `/tasks/:id` CRM 页面。普通登录只请求 `openid`，OA 需为当前员工和设备提供已授权的 OIDC 流程。CRM 换码后验证签名、发行方、企业和客户端，将 OA 的员工 UUID `sub` 与既有在职 CRM 账号的 `User.oa_user_id` 匹配。已由 OA 目录开户或绑定的员工首次打开即可进入，无需另填 `OA_OIDC_BINDINGS`。

显式配置继续支持既有员工。两种映射指向不同账号、同账号对应不同 OA 身份、账号停用、解除绑定或无匹配时拒绝。换码建会话和后续校验共用同一身份解析，后续仍实时核对 OA 应用授权和设备状态。CRM 角色与页面权限沿用现有规则。有 OA 员工但无 CRM 账号时，可以由管理员在 `POST /api/v1/oa/users` 按已核对的目录人员开户并指定角色，或使用 `PATCH /api/v1/users/{user_id}/oa-binding` 管理既有账号。

身份变更迁移为 `0a121d17c001`。它从已有 OA 绑定审计记录引入历史解绑标记。后续由管理员解绑或换绑时，CRM 在同一事务撤销该员工旧 OA 身份的登录会话并记录解绑，残留的显式映射无法重新放行。受控重新绑定可恢复新登录，已撤销的会话仍然无效。先升级迁移再启用新代码。

## 验证

- CRM OA、登录与现有审批定向回归 337 项通过。已覆盖签名换码直接识别 OA 目录绑定、旧显式绑定、身份冲突、停用与解绑、原生绑定后的审批读取，以及补投范围和覆核。
- 隔离 PostgreSQL 已实际运行预览和入队命令，核对原业务行逐字段不变、授权回查及重复执行。两个会话并发补投只保留一条首事件。正常完成先发生时由旧流程写入事件。补投先发生时正常更新生成 revision 2。
- 2026-12-17 双服务 HTTPS 验收通过。CRM 配置 `OA_OIDC_BINDINGS={}`，从 OA「客户管理」进入 `/workbench`，从 OA 主列表点击任务进入 `/tasks/{id}`，两个入口均按当前 OA 员工免登。浏览器已有员工 B 的 CRM 会话时，仍按当前 OA 员工 A 登录。一次性入场凭证重放被拒绝。
- OA 主列表收到历史跟进待办的首条补投，改派和办结结果均回流。联调使用隔离合成数据，手动触发了现有消费任务。Redis 实时消息、生产自动调度、手机和 Windows 真机 WebView 留待现场验收。 [OA 双服务联调记录](/Users/mac/Desktop/OA/.runtime/oa-crm-task/OA-CRM待办主列表联调记录.md)
- 候选保留在本地工作树，未提交、推送、部署或执行现网补投。

隔离迁移记录包括 `0a121d17c001` 的升级、回退及重升，确认只导入合法且确已解除的 OA 员工绑定。[补投并发记录](/tmp/crm-oa-backfill.C5dOMz94/probe.log) · [免登迁移记录](/tmp/crm-oa-oidc.5o8IflCX/migrate.log)

## CRM 只读核对待办

在 backend 目录运行 `python -m scripts.check_oa_task 任务编号`，按修订查看事件编号、改派、投递状态、OA 处理结果和 CRM 办结状态。命令仅读本地数据库，不补投，不返回任务正文、客户资料或经办人姓名。employee_read 为空表示没有员工阅读凭证。OA 接收或处理成功不能证明员工已读或已办结。

已关联客户的 followup 沿用 crm.followup。若关联打样则显示打样跟进，否则有关联报价则显示报价跟进。既有客户跟进事件仍能回查。按原任务编号投递，超时后先查回执，改派后旧经办人不能通过 OA 入口办理。未新增自动催交货或催款规则。未授权的旧 payment 任务不投递。
