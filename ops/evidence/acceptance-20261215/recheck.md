# 12 月 15 日验收复核

代码 1eab9e2c。本地指 5280 对应的开发库。线上仅核数据库，GitHub 上的工作台修复尚未发布。时间按北京时区。未改业务数据，未触发聚水潭网页采集。以下数量是核查时的快照。

| 序号 | 结论 | 证据和复查路径 |
|---|---|---|
| 1 | 日期差异成立 | 本地查出库单 13827520，raw.created 为 12/05，io_date 为 12/09。12/09 两批已确认，调用 shipment.service.daily_board 当天 0 批。按建单日和首批出库日分别统计，不能直接推断重复计钱。 |
| 2 | 未归属成立，客户身份无依据 | 本地按店铺名前缀查三批，均缺客户和账号。11/20 的 12000 在榜单有姓名分组，另两批无姓名。店名含木棉，业务员字段也含木棉，不能以店名自动绑定。 |
| 3 | 新版修复 | 5280 回款查询 900003 已返回 overpaid_amount 120.00，JstReceivables 显示超付。前轮验收，未验证实际通知。 |
| 4 | 统计来源仍混用 | monthly_jst_orders 为 3734，三张模拟单 3700 另有 34。12/15 daily_board 为 3500，900001 已确认售后 200。_team_net_goods_rows 仍为 333，取自旧 CRM 订单。 |
| 5 | 本地缺原单，线上有 | 7153873 本地出库 108 无订单快照，JstOrdersPage.orderAmount 返回未同步；线上原单应付 108。 |
| 6 | 不同时间依据，未证实同笔错扣 | jst_after_sales.performance_deductions 追原单，analytics.service._settled_returns 按退款或结算日期处理 CRM 退货。未证明相同流水进入两处。 |
| 7 | 路由缺陷 | app/router.tsx 跳 orders?section=performance，OrderCenterPage 只读 tab。 |
| 8 | 阻断条件成立 | shipment.service._assert_board_dates_ready 在选日期前全局检查符合范围的行，缺 created 报 409；现库无缺失。 |
| 9 | 动作翻译缺陷 | WorkbenchPage.humanizeActivityTitle 前缀命中 ship，shipment_claim 缺完整映射。 |
| 10 | 未证实重复渲染 | JstOrdersPage 只输出日期，完整时间写在 title。需浏览器悬停和非悬停对照。 |
| 11 | 标识并存属实 | 本地 Q202611220009 当前版本 50 需审批，两行均不需审批，approval_instances.summary 空。quote.service 支持整单独立触发，具体原因未证实。 |
| 12 | 全空不成立 | 线上 jst_orders 快照线下批发 700 张有 7 张运费大于零，供销 3186 张有 19 张大于零。订单运费不证明物流账单成本。 |
| 13 | 来源唯一不成立 | ops/jst_freight/run.py 有网页账单读取路径，线上 jst_freight_bills 当前 0 行。未确认公开接口完整范围或夜间采集成功。 |
| 14 | 按更新时间有反例 | external_records.order_after_sale 按 order_key 关联 jst_orders，12/08–14 external_updated_at 线下批发 6 笔 Confirmed、2 笔 WaitConfirm。原报告 2929 条筛选未提供，无法同口径复现。 |
| 15 | 不能推广到所有接口 | QUALITY_PROGRESS 有部分接口超 7 天报错记录和 shops.query 共 171 家记录。未复跑报告所用请求。 |
| 16 | 现库已恢复 | 本地 public 137 张基础表，129 张已注册 ORM 表对照 information_schema.columns 缺 0 列。alembic_version 为 b417dcd1a681。 |
| 17 | 仅本地成立 | 本地 customers 名称含麦隆或宁波凯源的两行均有 deleted_at；线上同条件一行未删除。 |
| 18 | 单号存在且包含错误码字串 | 本地 custom_inquiries 命中 XQ202611250001 一行。未获得原验收脚本及响应，不能仅凭子串判接口失败。 |
