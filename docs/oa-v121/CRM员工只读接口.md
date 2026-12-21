# CRM 员工只读接口交接

使用员工本人通过 OA OIDC 登录后建立的 CRM 会话。用户身份、企业和权限均由 CRM 在请求时解析。不能用普通钉钉会话、共享归档密钥或请求里自报的员工编号代替。无需强制切换其他员工的登录方式。

## 启用前

先开启 IDENTITY_PLATFORM_BINDINGS_ENABLED 和 OA_OIDC_ENABLED，使用记录了有效绑定版本的新会话，在同企业验证 OA OIDC 客户端、回调、人员绑定和会话复核，再配置 OA_EMPLOYEE_VIEW_ENABLED=true 并重启 CRM。默认关闭。关闭该开关并重启可停止此通道。原有服务归档配置与审批接口保持不变。

## 读取

从受信任的 CRM 会话上下文使用标准 CRM 鉴权访问。请勿把员工 CRM 登录令牌写入 URL、日志或转交给其他系统作后台共享凭据。OA 若仅支持服务端凭据，双方还需要对齐员工委托方式。以下均为 GET，成功结果位于 data，禁止跨用户缓存。

| 路径 | 结果与权限 |
|---|---|
| /api/v1/oa/employee/overview | order_page 和 quote_page 分别从 1 起，每页 20 条，more 指示后续页。按 order:view、quote:view 分别返回 orders 和 quotes。出库按原单归组，当前报价在有订单权限时附下单回执进度，待出库不计已出库。 |
| /api/v1/oa/employee/sales-net | 需要 customer:view 和 order:view。按本人可见范围统计，默认北京时间本月截至今日。start 和 end 为 YYYY-MM-DD，左闭右开，最多 366 天。仅 complete 有完整净额，缺数不可填零。 |
| /api/v1/oa/employee/quotes/{quote_id}/comparison | 使用 overview 的报价 id 与 base、current 版本号。必须能查看报价和两版明细并具备 price:manage。当前版本变更后重新获取。参考成本缺凭证或工艺不可比时保留原因。 |
| /api/v1/oa/employee/orders/{order_id}/shipment | 使用聚水潭内部单号。按订单权限读取具备完整映射的原行数量与出库量。拆合单、缺凭证或归属冲突不得推断。出库不代表已签收或已结清。 |

每次重读均依据当前 CRM 记录和权限，不需配置日期或业务单号白名单。分页是当前视图，不能作为增量流水累加。权限变化、切换身份或读取失败时清除之前显示的数据。此通道没有写入、推送、后台代查或工资核算权限。正式归档与更正仍沿用原有独立凭证流程。

OA 内嵌跳转到 CRM 原单时，报价使用 `overview.quotes.items[].id` 打开 `/quotes/{id}`，订单使用 `overview.orders.items[].order_no` 打开 `/orders/jst/{orderId}`。这两个页面继续由 CRM 按当前登录人复核原单权限。归档 `quote_ref` 和销售对账 `evidence_refs` 仍按各自契约处理。

## 业务核对

- 已知报价号时，向 overview 传入 quote_no 精确查找报价。该参数只筛选报价列表。再用返回的 id 和版本号查 comparison。base_lines、current_lines 是两个版本各自的报价明细编号。缺工艺凭据时只返回参考信息和不可比原因。
- /api/v1/oa/employee/customers 返回可见的已关联客户，按销售净额排序。unassigned 单列未关联金额。不可见客户不返回名称和明细。missing_dates 表示缺少建单日期、没有计入的单据数。
- /api/v1/oa/employee/customers/{customer_id}/orders 按出库单列出聚水潭订单号 order_id、出库单号 io_id、建单时间、销售净额和已确认退款。同一原单可能分多批，按 CRM 客户贡献明细核对。销售净额已经扣除退款，禁止再扣一次。缺原单时保留空值。
- 客户两个接口均要求 customer:view 和 order:view，日期规则同 sales-net，按出库单建单日计算，含待出库。page 从 1 起，每页 20 条，total_rows 为记录总数。实际出库量另查 shipment。未核实金额保留空值。restricted 仅显示可见业绩中档案不可见的合计。与 CRM 客户贡献一致，获权查看贡献即可查看毛利，不返回商品底价、成本或运费明细。两版参考核价另需 price:manage。毛利沿用 CRM 的商品净成本、确认退款和实际运费，缺成本或账单不按零计算。
- 客户贡献按当前员工可见数据计算。公司历史归档的 evidence_refs 不能用实时查询替代。未新增归档服务、薪资、提成、推广或 AI 授权。
