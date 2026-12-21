# OA 负责人对接清单｜CRM × OA V1.2.1

**2026-12-16 · 首轮测试环境联调 · 供 OA 负责人回填**

首轮目标是让同一位测试员工从 OA 打开 CRM，在 OA 审批一张 CRM 原单，并在 OA 收到、打开和处理一条 CRM 跟进待办。OA 代码基线 `f19b4bf` 已包含这三类接口。请先核实实际部署版本，复用现有实现，优先完成环境配置、登记和联调。

CRM 侧已完成首轮本地开发和模拟测试，尚未做双端实测。以下仅用于测试环境。示例域名、人员、模板和来源均需替换。请勿在回填表、聊天或截图中附密钥、授权码、Cookie 或客户资料。

## 1　先交换这些信息

| 顺序 | 责任方 | 交付事项 |
|---|---|---|
| 1 | OA | 回填第 6 节的测试域名、代码版本、企业、可用员工和可联调时间。分别确认登录、审批、外部待办三个功能是否已启用 |
| 2 | CRM | 提供实际 HTTPS 回调、任务查证与打开地址，提供 CRM 测试用户 ID、业务范围、流程代码及样单。通过受控渠道交付任务回查凭据 |
| 3 | OA | 登记应用、审批模板、待办来源和人员，按下文回传登记结果。通过受控渠道分别交付换码、会话核验、审批查证和待办收件凭据 |
| 4 | 双方 | 按第 5 节跑同一批样例，双方记录相同的业务编号和请求号。失败项注明负责方和复测时间 |

**建议先准备两名同企业、可相互改派的测试员工 A 和 B，一名未授权员工及一个跨企业测试身份。** A 需能在两台设备登录。CRM 的客户、价格和导出权限由 CRM 复核，OA 不代替 CRM 授权。

## 2　统一登录与撤权

OA 实现说明见 OA 仓库 `backend/sso/README.md`。

- [ ] 确认测试库迁移完成，启用 `OA_SSO_ENABLED`。核对 HTTPS issuer、企业 UUID、客户端白名单和签名密钥。签名私钥仅保存在 OA。
- [ ] 核实 `GET /.well-known/openid-configuration` 返回的授权、换码、公钥地址均从 CRM 测试环境可达，且与 issuer 同源。
- [ ] 登记测试客户端，建议用 `crm-web-test`。回调为 CRM 提供的完整 HTTPS 地址，路径固定为 `/sso/callback`。使用授权码、PKCE S256、openid、RS256 和 client_secret_basic。
- [ ] OA 应用入口打开 CRM 的 `/api/v1/auth/oidc/start?next=/workbench`。直达和 OA 入口使用同一套登录。先用系统浏览器验证，再验证手机内嵌环境的跳转、Cookie 和原单返回。
- [ ] 授权 A、B，保留未授权身份。提供每人的稳定 sub 和所属企业 UUID，CRM 按 issuer、企业、sub 绑定已有账号。另行核对待办 person_ref。
- [ ] 为客户端配置独立 S05 服务令牌。核验 `POST /api/v1/sso/session-check` 接收 client_id、sid、subject、tenant_id、auth_version，并返回 active、current_version。
- [ ] 从 OA 发起 S06 `POST /api/v1/sso/logout`，分别测试 current_device 和 all_devices，同一次重试复用幂等键。原生设备如需浏览器关联，按 OA 说明先完成设备绑定。CRM 在下次受保护请求或续期时复核。CRM 本地退出只撤销本地会话。

**回传**　issuer、发现地址、client_id、登记回调、企业 UUID、员工映射与授权结果、两类凭据的交付状态。正式客户端与测试客户端分开登记。

## 3　定制打样和报价审批

OA 实现说明见 `deploy/CRM_APPROVAL_EVIDENCE.md`。先提供一条整单模板和一条分阶段模板，业务动作由双方确认后登记。

- [ ] 核对 `CRM_INTEGRATION_ORGANIZATION_ID`。保留既有签名建单、查询和撤回接口 `/api/v1/integrations/crm/approvals/` 及其详情和撤回路径。
- [ ] 在 `CRM_APPROVAL_EVIDENCE_TEMPLATES` 登记真实模板 UUID、版本、模式、阶段码到引擎节点的映射。整单 whole 使用空阶段映射。分阶段 staged 分别核对 sample 打样、quotation 正式报价对应的节点。不能用打样批准替代寄样许可。
- [ ] 确认建单时顶层 external_ref 与 evidence 同轮绑定，详情返回 business_stages 和 evidence_scope。CRM 负责冻结原单和计算摘要，OA 不从可变表单重算。
- [ ] 配置独立 `CRM_APPROVAL_EVIDENCE_TOKEN`，供 CRM 以 Bearer 和 X-Request-ID 调用 `GET /integration/v1/approval-evidence/{approval_id}`。approval_id 使用真实审批 UUID。
- [ ] 对照 external_ref、template_ref、template_version、business_version、round_no、intent_hash 六项参数，回传当前 revision、mode、state、stages、evidence_ref、verified_at 和原关联字段。此处 round_no 为审批提交轮次，实物轮次单独核对。
- [ ] 清点在途旧单。CRM 启用某类模板后，缺冻结证据的旧单可能暂停放行。双方逐单确认兼容范围后再切换。

| CRM 流程代码 | OA 模板 UUID / 版本 | 模式 | 阶段码 → 实际节点 | 允许动作及范围 | 测试审批 UUID |
|---|---|---|---|---|---|
| 待 CRM 提供 | 待填 | whole | 无 | 待确认 | 待填 |
| 待 CRM 提供 | 待填 | staged | 待填 | 待确认 | 待填 |

**联调限制**　CRM 当前测试依赖预登记设计版本、文件摘要和实物轮次，打样先用单明细。设计回传 F02a、MES 放行 F02b 另行联调。OA 只负责提供实际审批证据。

## 4　销售跟进待办进入 OA

OA 实现说明见 `backend/connectors/README.md`。首批只接关联客户的 followup 任务。CRM 保存业务状态，OA 展示待办并打开 CRM 原任务。

- [ ] 启用 `OA_CONNECTORS_ENABLED`，确认 `OA_CONNECTORS_ENVIRONMENT`、Celery Beat 和 Worker 正常。验证手机与电脑的「待办 → 外部待办」入口。
- [ ] 用随附的 `source.example.json` 替换测试值后登记来源。单独转发 CRM 的 `/integration/v1/` 由 CRM 负责。OA 需验证服务端回查和员工浏览器打开均可达。
- [ ] 用来源 UUID 和接入密钥生成收件凭据，通过受控渠道交给 CRM。另将 CRM 提供的回查密钥注入 OA 的 `OA_CONNECTOR_LOOKUP_CRM`。两者不可混用。
- [ ] 为 A、B 登记 person_ref、OA 用户 UUID 和 scope_ref。默认 person_ref 为 `crm-user-<CRM用户ID>`。不得把 unassigned 绑定到员工。
- [ ] 验证首次收件 202、原文重投 200 且沿用回执、同号改文 409。按 processing_status 判断应用结果。收件、已读和 CRM 办结分开记录，未提供已读数据时注明未观测。

| 登记项 | 值 |
|---|---|
| source / scope_ref | 示例 urn:tongxu:demo:crm / sales。demo 为来源企业编码，与登录企业 UUID 分开核对 |
| route_key / object_ref.kind / action_code | crm.followup / crm_task / followup |
| 状态 | pending → open，doing → in_progress，done → done，cancelled → cancelled |
| 收件 | POST /api/v1/connectors/events，application/cloudevents+json，Idempotency-Key 等于事件 id，每次调用独立 X-Request-ID |
| 回执 | GET /api/v1/connectors/receipts/{receipt_id} 或 GET /api/v1/connectors/receipts?source=…&id=… |
| OA 服务端回查 | https://crm-test.example.invalid/integration/v1/tasks/{task_id}，独立 Bearer，成功返回任务 data 对象 |
| 员工打开原任务 | https://crm-test.example.invalid/tasks/{object_id}，使用员工本人登录态 |

## 5　双方验收表

| 编号 | 操作 | 通过条件 | 实测结果 / 证据编号 |
|---|---|---|---|
| L1 | A 从 OA 与 CRM 分别登录 | 同一 CRM 账号，能返回原任务。未授权、跨企业身份被拒绝 | 待测 |
| L2 | A 双设备单退、全退，再模拟离职 | 单退仅对应设备失效，全退和离职后两端旧会话均无法继续读写或续期 | 待测 |
| L3 | 测试环境模拟 S05 不可达 | 敏感访问和写入暂停，仍可退出 CRM | 待测 |
| A1 | 整单审批、分阶段仅批准打样 | 整单按整体结果判断，分阶段只放行对应动作，报价仍受限 | 待测 |
| A2 | V2 改图、V1 迟到、缺节点、撤回、超时 | 旧证据和不完整证据均不能放行。记录审批 UUID、版本和请求号 | 待测 |
| T1 | 指派 A、改派 B、B 办结，另起一条取消 | A 的旧待办失效，原链接重新验权。OA 状态与 CRM 一致，可查终态凭证 | 待测 |
| T2 | 重投、同号改文、乱序、缺人员映射 | 不重复建任务、不回退状态、不误派。补齐映射后按原回执重推并留痕 | 待测 |

## 6　请 OA 负责人复制回填

```text
OA 技术联系人 / 可联调时间 =
测试地址 / 部署分支 / 提交号 =
测试企业 UUID / 待办来源企业编码 =
OIDC issuer / 发现地址 / client_id / 已登记回调 =
测试员工代号 / sub / OA 用户 UUID / person_ref / 授权结果 =
整单与阶段模板登记表 = 见第 3 节
任务 source / 来源 UUID / scope_ref / 已登记路由 =
换码、S05、审批证据、事件收件凭据交付状态 = 只写别名或状态
CRM 回查密钥接收状态 / 连通情况 =
已通过编号 / 待解决编号 / 请求号或回执号 =
阻塞事项 / 负责方 / 预计复测时间 =
```

## 7　后续并行准备

OA 负责手机和电脑订单看板、外部待办入口及获权展示。请提供清单所需的原单、行级字段、下钻入口、权限角色与页面验收样例。CRM 提供订单评审稿、履约汇总、核价历史对比和销售指标。MES 提供生产事实。首轮验收不代表这些链路已通过。

销售看板按财务确认的实收回款额降序排列大客户，同列展示成交额和已核毛利。业务提成、利润、推广占比、大客户贡献度由 CRM 统一计算。OA 分别确认看板、OKR 与 AI 使用范围，未授权人员不得通过差额、比例或下钻反推底价。
