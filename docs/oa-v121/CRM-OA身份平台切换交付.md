# CRM 接入 OA 身份平台

OA 维护统一绑定及应用授权，CRM 继续管理本地账号、部门落地、角色及业务数据范围。

## 建立绑定与切换

- `GET /api/v1/auth/oa/identity-accounts` 在切换前即可用于核对 CRM 账号。本单企业 CRM 实例使用 `OA_INTEGRATION_SECRET`，与 OA 的 `CRM_INTEGRATION_SECRET` 配对。请求头为 `X-CRM-Timestamp`、`X-CRM-Signature`，使用 Unix 秒、90 秒容差及 HMAC-SHA256 十六进制签名，签名正文为 `oa-crm-identity-accounts-v1\n{timestamp}`，其中 `\n` 是换行。响应禁止缓存。
- 返回 `data.accounts`，每条仅有 `id`（十进制字符串）、`name`、`username`、`department`（无则空串）、`active`。包含停用账号供核对。切换前在 OA 管理中心新建并核对绑定、分配应用授权。CRM 历史关联不导出、不导入，也不参与托管切换后的账号匹配。
- `IDENTITY_PLATFORM_BINDINGS_ENABLED=false` 为 CRM 默认配置。两端在隔离环境确认账号和应用授权后，再一起切到托管模式。CRM 按普通 OIDC 客户端向 OA 的 `POST /api/v1/identity-platform/bindings/resolve/` 发送 `client_id` 与 `subject` 或 `account_id`，使用 `OA_SSO_SERVICE_TOKEN` 和 `X-Request-ID`。成功回包为 `subject, account_id, revision`。404 表示当前没有可用绑定。OA 不可用、服务鉴权失败或回包不合约时，CRM 返回 503，保留可重试的 CRM 会话。
- 受管 OIDC 登录保存绑定修订。以后每次请求复核 OA 当前账号、修订、S05 登录态及本地活跃账号。解绑、换绑或修订变化返回 401。受管绑定只控制身份匹配。仅开启 `OA_OIDC_REQUIRED` 才强制全员 OA 登录，保持关闭时保留独立登录和钉钉入口。员工只读另由 `OA_EMPLOYEE_VIEW_ENABLED` 控制，仅接受经受管绑定、S05 校验的 OA 登录会话。旧关联和独立登录均不能读取这组接口。此增量未新增 CRM 迁移。工作树原有迁移链中的历史解绑记录仅用于 CRM 旧模式兼容，不导入 OA 身份平台。

## 业务与内嵌界面

合同、独立打样和定制询价使用 OA 反向查询得到的实时申请人处理模板、附件和提交。发单前再次校验申请人，登录会话的申请人须与其已验证 OA 员工及绑定修订一致。换绑后重试旧的未发单轮次需先确认原申请。现有状态轮询、F02c、历史审批关联和业务权限继续按原协议处理。OA 模板监控与部门同步也从当前反向绑定取得员工标识。托管态的 CRM 待办以经办人的 CRM 账号编号生成 `assignee_ref=crm-user-{id}`，并带 `optional_hint=crm.identity-platform.v1`。OA 用现行账号绑定和应用授权解析员工，同时检查已登记的 CRM 来源、环境及路由范围。托管态忽略 CRM `OA_TASK_ASSIGNEES` 和 OA 旧连接器员工映射。旧引用即使恰好长得像 CRM 账号，也不能继续投递或显示给员工。

对已有 Outbox 的未完成客户跟进任务，可使用同一个内部命令追加托管修订。先核对 OA 平台绑定、来源与范围，再在 `backend` 运行：

```sh
python -m scripts.backfill_oa_followups --refresh-managed --source urn:tongxu:example:crm \
  --scope sales --assignee 101=crm-user-101
```

默认只预览，核对后才加 `--apply`。只处理原来源和范围一致、已有旧快照且当前仍可处理的任务。执行时重新验证 OA 平台绑定并加锁复核。新修订保留原任务编号和业务状态，原业务记录和旧事件均保留。没有首条快照的任务走同一命令的默认模式。

OA 原生客户端使用 `/api/v1/auth/oidc/start?embed=1&next=...`。CRM 将模式保存在签名登录流程并写入会话，前端从经过鉴权的 `/api/v1/auth/me` 获取 `oa_embedded`，隐藏独立退出和个人账号切换式操作。独立浏览器也经 OA OIDC 登录，提供普通退出和个人账号操作。参数仅影响界面。OA 退出仍依赖既有会话失效链路。

## 旧关联接口复查

| 路径或旧来源 | 托管模式行为 |
| --- | --- |
| `PATCH /api/v1/users/{id}/oa-binding`、`POST /api/v1/oa/users`、`GET /api/v1/oa/members` | 禁止本地绑定、解除、OA 目录选人开户。设置页隐藏对应入口，保留普通建号和角色分配 |
| `/api/v1/dingtalk/sync-users`、`/api/v1/dingtalk/provision-user`、`/api/v1/dingtalk/members` | 禁止写钉钉关联或通过旧目录开户，隐藏本地同步入口 |
| `GET /api/v1/auth/oa/members`、`GET /api/v1/auth/dingtalk/oa-authorize` | 退役的 OA 钉钉关联入口返回 410。回调里的旧 `oa-bind` 分支只返回提示页 |
| `POST /api/v1/auth/oa/exchange` 及旧 OA grant 会话 | 拒绝旧票据并要求 OA OIDC，前端先清理旧 CRM 会话，避免失败后继续使用其他员工的会话 |
| 老钉钉审批人工核定、补发、同步、撤回 | 对历史钉钉来源禁止外部操作，保留 CRM 历史记录 |
| `users.oa_user_id` 和 `OA_OIDC_BINDINGS` | 保留旧数据和关闭开关时的兼容。新账号目录不返回旧关联。托管态不读取旧关联来决定登录、模板或审批身份 |
| 独立 CRM 钉钉扫码、账号密码 | 仅在 OA_OIDC_REQUIRED 开启时强制统一登录。受管绑定或员工只读单独开启时，沿用原有登录方式 |
| 历史审批中的钉钉人员编号 | 托管时保留当时快照和姓名，关闭按旧钉钉人员关联反填姓名 |

仅使用本地隔离数据验证。本轮未提交、推送、部署或读取生产。

CRM 登录、审批、员工管理、旧钉钉审批状态机和待办定向回归共 453 项通过。TypeScript 类型检查和 Vite 生产构建通过。隔离 PostgreSQL 验证旧快照停止投递，续投使用现行账号引用、仅追加一次修订，原单逐字段不变。两边新候选待 OA 双服务复验。 [隔离数据库验证记录](/tmp/crm-oa-backfill.ITTreVmd/probe.log)
