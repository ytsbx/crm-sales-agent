# 首轮接口与配置

以下 crm-test.example.invalid 和 oa-test.example.invalid 均为占位域名。凭据通过独立安全渠道配置。OA_BASE_URL 为 OA HTTPS 服务根地址。

## 登录

- CRM 登录页 GET /login。OA 直达使用 GET /api/v1/auth/oidc/start?next=/tasks/7，顶层浏览器打开。GET /api/v1/auth/oidc/mode 返回 enabled 和 required。回调登记为 https://crm-test.example.invalid/sso/callback ，需前端 SPA 回退支持，代理不得记录授权码。OA 内嵌浏览器需实机验证 Cookie。
- 回调页 POST /api/v1/auth/oidc/exchange，JSON 包含 code、state 两个字符串，依赖五分钟 HttpOnly Secure 流程 Cookie。成功时 CRM 标准响应 data 中含 access_token、token_type 和 next。身份不符 401，停用 403，服务故障 503。CRM 本地退出仍用 POST /api/v1/auth/logout。
- OA_OIDC_ISSUER 提供 /.well-known/openid-configuration。OA_OIDC_CLIENT_ID 测试建议 crm-web-test，正式另行登记。OA_OIDC_CALLBACK 必须与登记完全一致。OA_OIDC_CLIENT_SECRET 仅用于 client_secret_basic。OA_SSO_SERVICE_TOKEN 用于 POST /api/v1/sso/session-check，独立 Bearer 和 X-Request-ID。
- S05 请求含 client_id、sid、subject、tenant_id 字符串与整数 auth_version。active 必须为 true 且 current_version 匹配。OA 发起 S06，CRM 下次请求或续期核验撤权。本地登出仅注销 CRM。
- OA_OIDC_ENABLED 开放入口。OA_OIDC_REQUIRED 拦截旧会话和其他登录，完成绑定及测试后再启用。未强制时旧入口仍保留，不能视为全员统一撤权。

## 审批

原 POST /api/v1/integrations/crm/approvals/ 与查回、撤回沿用 OA_INTEGRATION_SECRET 签名。登记模板增加 evidence，六个查询字段见样例。GET /integration/v1/approval-evidence/{approval_id} 使用 OA_APPROVAL_EVIDENCE_TOKEN 和 X-Request-ID。approval_id 为真实实例 UUID。校验关联字段、revision、mode、state、stages、evidence_ref、verified_at。时间容差暂设 120 秒，需双方校时。超时、撤回、缺节点或范围不符暂停相关动作，重试时重新查询。CRM 原寄样审批继续独立生效。

## 待办

- CRM 每 20 秒扫描已启用来源的待投递事件。POST /api/v1/connectors/events 使用 OA_TASK_TOKEN、X-Request-ID、Idempotency-Key 等于事件 id，媒体类型 application/cloudevents+json。每次变更生成新 id，同次重投沿用原正文。
- 202 或 200 只表示收到响应，检查 processing_status。超时按 source 和 id 查询 GET /api/v1/connectors/receipts，404 同号重投。409 进入人工核对。收到、应用、已读和 CRM 办结分开，当前未获取员工已读记录。
- OA 通过 GET https://crm-test.example.invalid/integration/v1/tasks/{task_id} 查证，独立 OA_TASK_LOOKUP_TOKEN Bearer，代理需单独转发 /integration/v1/ 到 CRM 后端。成功直接返回事件 data 形状。未授权 401，未登记 404，当前事实不符 409。用户打开 https://crm-test.example.invalid/tasks/{object_id} ，使用本人会话及 CRM 原有任务权限。
