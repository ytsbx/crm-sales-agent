# CRM 读取 OA 审批表单与进度

对接分支 `codex/oa-v121-crm`，候选基于 `c966b37`。该接口按 OA 审批读取契约返回员工本人和获授权代办的审批投影，范围限 OA 应用登记的模板与字段。OA 原生提交和 CRM 发起后交给 OA 审批的单统一返回同一投影。

## 配置与迁移

OA 开放平台现按统一应用登记：OA 登录和审批动态获取共用同一个应用 ID 与 Client Secret，开发者文档要求切换时保留各自回调处理并核验权限。CRM 的审批授权使用 `openid approvals.read` 联合 scope，并沿用统一应用的默认回调 `/sso/callback`；前端共享回调页按 state 前缀 `ar_` 区分 OA 登录与审批授权，审批授权由 `POST /oa/approval-read/exchange` 完成换码，不再使用独立审批客户端和独立回调。配置 CRM：

| 环境变量 | 说明 |
| --- | --- |
| `OA_APPROVAL_READ_ENABLED` | 默认 `false`，在隔离环境验证时打开 |
| `OA_APPROVAL_READ_CLIENT_ID` | OA 统一应用 ID（与 OA 登录共用；OA 后台应用详情中的 client_id） |
| `OA_APPROVAL_READ_CLIENT_SECRET` | OA 统一应用的 Client Secret |
| `OA_APPROVAL_READ_CALLBACK` | 统一 HTTPS 回调，必须与 `OA_OIDC_CALLBACK` 一致，路径为 `/sso/callback` |
| `OA_APPROVAL_READ_ENCRYPTION_KEY` | Fernet 密钥，由 `Fernet.generate_key()` 生成，所有 CRM worker 通过私密配置使用同一密钥 |

在 CRM 数据库执行 `alembic upgrade head`。迁移 `0a121d17b001` 增加 `oa_approval_read_states` 表，外键对应现有 CRM 登录会话，历史数据无需回填。隔离环境可回退至 `0a121d17a001`，回退会删除读取授权记录。所有 worker 共用 CRM 数据库和密钥。反代对回调请求的访问日志只记录路径，省略查询串，浏览器响应禁止缓存。

CRM 普通登录仍请求 `openid`。员工按需同意读取，授权流程使用五分钟一次性 state、nonce、PKCE 和 Secure HttpOnly SameSite=Lax cookie。浏览器只持有回调关联 cookie。CRM 以当前会话、员工、企业、发行方及应用绑定授权，服务端加密保存读取用 access token，最长十分钟，无自动续权。CRM 沿用登录会话校验，OA 按读取应用独立核验授权和设备。两客户端各自的 `auth_version` 可不同。旧 HMAC 审批、`oa_instances`、三类业务 OA 发起和 F02c 状态放行沿原入口处理。

## 接口

路径使用默认 CRM API 前缀。

| 方法和路径 | 输入与输出 |
| --- | --- |
| POST `/api/v1/oa/approval-read/authorize` | 当前 CRM Bearer。返回 `data.authorization_url` 并设置流程 cookie。在同一浏览器打开 URL |
| POST `/api/v1/oa/approval-read/exchange` | 共享回调页 `/sso/callback` 转交 `state`、`code` 等参数，核对 cookie、一次性 state 及启动的 CRM 会话后交换授权。成功返回 `data.authorized=true` |
| GET `/api/v1/oa/approval-read/callback` | 旧独立审批客户端兼容入口；统一应用不再使用 |
| GET `/api/v1/oa/approval-read/forms` | 当前 CRM Bearer。返回 `data.results`，包含模板 `id, code, name, version` 及字段 `id, label, type, required` |
| GET `/api/v1/oa/approval-read/approvals` | 当前 CRM Bearer。可选 `template_code, page, page_size`。返回 `count, page, page_size, has_next, has_previous, results` |
| GET `/api/v1/oa/approval-read/approvals/{approval_id}` | 当前 CRM Bearer，参数为 OA 审批 UUID。返回单条进度及 `fields` |

列表和详情的进度字段为 `id, title, template_id, template_code, template_version, status, stage, revision, submitted_at, updated_at, pending_nodes`。节点只含 `stage, name`，详情 `fields` 为 OA 已授权的字段值。如 CRM 凭据失效，返回 401。需员工授权时返回 403 和业务码 `40304`。当前应用或用户被 OA 拒绝读取时返回 403。审批不可见或不存在时返回 404。功能关闭、缺配置或 OA 暂不可用时返回 503。因 OA 撤权导致读取被拒绝时，CRM 清除当时使用的授权；其它会话授权独立。

合成列表请求可使用 `GET /api/v1/oa/approval-read/approvals?template_code=test-form&page=1&page_size=20`，请求头仅携带当前 CRM 会话的 Bearer。授权完成后可取得如下投影：

```json
{
  "code": 0,
  "data": {
    "count": 1, "page": 1, "page_size": 20, "has_next": false, "has_previous": false,
    "results": [
      {
        "id": "e70b19cb-7526-43ad-9c75-29d8fce60885", "title": "合成审批",
        "template_id": "9ae1bc25-3180-44fe-8c9f-8c91541134bc", "template_code": "test-form", "template_version": 1,
        "status": "in_progress", "stage": "sample", "revision": 2,
        "submitted_at": "2026-12-17T07:00:00Z", "updated_at": "2026-12-17T07:05:00Z",
        "pending_nodes": [{"stage": "sample", "name": "审核"}]
      }
    ]
  }
}
```

CRM 经 OA OAuth 读取 `GET /api/v1/integrations/approval-forms/`、`GET /api/v1/integrations/approvals/` 和 `GET /api/v1/integrations/approvals/{approval_id}/`。

## 隔离验收结果

2026-12-17 双服务 HTTPS 验收通过。合同、独立打样和定制询价各从 OA 原生入口和 CRM HTTP 入口发起一张合成单。目录、列表和详情均通过，六张单办理后均读到更新的状态和修订号。

- 实际 PostgreSQL 执行迁移 `0a121d17b001` 后，第二个独立 CRM 进程成功读取第一个进程保存的授权。普通登录使用授权版本 2，审批读取使用授权版本 1。
- 双员工数据隔离、越权详情 404 和字段白名单均通过。撤销员工 A 的读取授权后，其下一次查询失效，员工 B 的授权仍有效。
- 隔离服务已停止。现网启用和正式模板逐字段授权仍待安排。 [OA 双服务联调记录](/Users/mac/Desktop/OA/.runtime/oa-crm-readback/CRM读取双来源审批联调记录.md)
