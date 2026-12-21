# CRM 员工只读接口交接

使用员工本人通过 OA OIDC 登录后建立的受管 CRM 会话。每次请求由 CRM 复核统一身份平台绑定修订、OA 会话和 CRM 当前业务权限。普通钉钉、旧 OA 登录关联、共享归档密钥及自报员工编号均不具备读取授权。其他员工的独立 CRM 登录由 `OA_OIDC_REQUIRED` 单独控制。

## 启用前

在同企业先验证 OA OIDC 客户端、回调、人员绑定和会话复核。启用需要 `OA_OIDC_ENABLED=true`、`IDENTITY_PLATFORM_BINDINGS_ENABLED=true` 及 `OA_EMPLOYEE_VIEW_ENABLED=true`。员工只读开关默认关闭，配置变更后重启 CRM 生效。此接口不增加数据库迁移，原有服务归档和审批接口仍使用各自配置。

## 读取

从受信任的 CRM 会话上下文使用标准 CRM 鉴权访问。请勿把员工 CRM 登录令牌写入 URL、日志或转交给其他系统作后台共享凭据。OA 若仅支持服务端凭据，双方还需要对齐员工委托方式。以下均为 GET，成功结果位于 data，禁止跨用户缓存。

| 路径 | 结果与权限 |
|---|---|
| /api/v1/oa/employee/overview | order_page 和 quote_page 分别从 1 起，每页 20 条，more 指示后续页。按 order:view、quote:view 分别返回 orders 和 quotes。出库按原单归组，当前报价在有订单权限时附下单回执进度，待出库不计已出库。 |
| /api/v1/oa/employee/sales-net | 需要 customer:view 和 order:view。按本人可见范围统计，默认北京时间本月截至今日。start 和 end 为 YYYY-MM-DD，左闭右开，最多 366 天。仅 complete 有完整净额，缺数不可填零。 |
| /api/v1/oa/employee/quotes/{quote_id}/comparison | 使用 overview 的报价 id 与 base、current 版本号。必须能查看报价和两版明细并具备 price:manage。当前版本变更后重新获取。参考成本缺凭证或工艺不可比时保留原因。 |
| /api/v1/oa/employee/orders/{order_id}/shipment | 使用聚水潭内部单号。按订单权限读取具备完整映射的原行数量与出库量。拆合单、缺凭证或归属冲突不得推断。出库不代表已签收或已结清。 |

OA 内嵌跳转到 CRM 原单时，报价使用 `overview.quotes.items[].id` 打开 `/quotes/{id}`，订单使用 `overview.orders.items[].order_no` 打开 `/orders/jst/{orderId}`。这两个页面继续由 CRM 按当前登录人复核原单权限。归档 `quote_ref` 和销售对账 `evidence_refs` 仍按各自契约处理。

每次重读均依据当前 CRM 记录和权限，不需配置日期或业务单号白名单。分页是当前视图，不能作为增量流水累加。权限变化、切换身份或读取失败时清除之前显示的数据。此通道没有写入、推送、后台代查或工资核算权限。正式归档与更正仍沿用原有独立凭证流程。
