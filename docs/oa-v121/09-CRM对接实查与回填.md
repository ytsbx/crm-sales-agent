# CRM × OA V1.2.1 联调回填
2026-12-16 · 对应 111.md 全部 23 项及 222.md 销售分析与核价补充要求

**首轮尚不能签收。** CRM 本机已验证任务状态变化和回查。公网任务回查落到了首页。先在独立测试域修通代理，再用真实 OA 身份、审批和回执联调。本文中“内部”仅限 CRM 已登录用户，“草案”尚无可调用的 OA 公共接口。附件均为合成样例，不含真实授权或收件证明。

## 第一天 · 双方运维和身份管理员

|项|实查与交付|待办及验收|
|---|---|---|
|D1|基线 master，fa0ed5eaa9334f52b6f025f9dac9d2464991e2eb。线上后端 app 下 331 个 Python 文件与该提交逐文件哈希集合一致，数据库版本 0a121d15b001 与迁移头一致。可核对首轮后端补丁。|文件式部署未提供可信分支标记，无法据此确认整个仓库、运行进程或前端提交。独立 HTTPS 环境部署后另记版本。|
|D2|https://crm.mandla.cn/api/v1/auth/oidc/mode 实测 200，enabled 和 required 均为 false，未复现 404。/sso/callback 和 /tasks/0 返回前端页。GET /integration/v1/tasks/0 公网 200 HTML，直连应用 401 JSON，错误码 40101。|CRM 运维准备独立测试域、库、队列和代理。回调为测试根地址加 /sso/callback，实际域名待分配。OA 登记精确回调和 issuer、企业、客户端。先 true/false，保留原登录。|
|D3|隔离账号 8、9 对应 qa-a、qa-b，仅演练。实际按 issuer、企业、sub 绑定 CRM 账号，待办另映射 person_ref。|OA 给 A/B 的 sub、用户 UUID 和 person_ref。CRM 回填授权客户、任务和数字账号。另测 OA 有权但未绑定、已绑定但无任务权、跨企业。|
|D4|现有会话沿用当前身份，错人先退出再切换。无会话和过期会话测试回原任务。回调失败到 /login?oa_error=1，重开原任务链接。|双方用真实任务留请求号。测 A/B、双设备单退与全退、离职停用。S05 中断时受保护请求应暂停并返回 503，保留本地退出。真实现场待测。|

## 环境就绪后 1–2 天 · 审批和待办并行

|项|CRM 现状|双方要补的证据|
|---|---|---|
|A1|process_code 优先取模板 ID，缺失取 code。整单 sample-6 批准才可登记制作完成。分阶段 inquiry-5 中 sample 批准不放行正式报价，需 quotation。打样单自身审批、寄样审批及已批运费各自核验。保留价格审批和财务会签。|OA 提供两套真实流程码、模板版本和引擎节点。CRM 核对每个按钮及询价到打样动作。|
|A2|04-samples/sample-whole.json 和 evidence.json 分别示范整单与分阶段。CRM 提交时冻结设计版本、实物轮次、按上传顺序的附件摘要，规范化计算 intent_hash。重送重新冻结并区分提交次数。|独立申请人提交两张测试单，A 审批。保留原单号、external_ref、模板与业务版本、轮次、摘要、审批 UUID 及请求号。|
|A3|CRM 查 OA 的 /integration/v1/approval-evidence/{approval_id}，时钟容差 120 秒。已登记规则下改图、旧摘要、撤回、缺节点、超时或轮次不符时暂停对应动作。未登记流程沿用原规则。|启用前 CRM 业务负责人盘点在途单，逐张核验或重提。不得用旧批准补造证据。|
|T1|附件 source.example.json 是登记模板。sales、crm.followup、crm_task、followup。GET /integration/v1/tasks/{task_id} 用专用 Bearer，200 裸快照、401 未授权、404 无记录、409 冲突。员工打开 /tasks/{object_id}。配置齐全后调度周期 20 秒。|实际企业 source、投递器运行状态、真实回执未核实。OA 核 Worker、Beat 和收件，CRM 核代理与投递日志。|
|T2|当前出口覆盖带客户的 followup，按任务 ID、revision、经办人、due_at 和状态取证。报价反馈、报价逾期、客户久未跟进和合同到期可能进入通用跟进。contract_signed_upload 不在此范围。|交期风险、应收、打样未核到独立 OA 任务出口。分别确认原单动作、派发人、期限及终态后再登记。生产事实等 MES。|
|T3|09-task-events.json 为本机事务生成的 8 个事件。71 开始后办结，72 从 A 改派 B 后办结，73 取消。可观测 CRM 生成和业务终态。外发、OA 收件、处理均待真实回执，员工已读未观测。|409 时 CRM 对接人暂停该条重推，与 OA 值班人按事件号、版本、经办人查快照。修复映射后按原事件 ID 重投，验证不重复、不倒退、前任不可办。|

## 第二轮 · 订单负责人

|项|现状与待确认|
|---|---|
|O1|手机评审稿见 CRM 仓库 docs/prototypes/t01/T01-offline.html。实际 CRM 在 /orders 查聚水潭订单。可查内部单号、首批出库、客户名、业务员、渠道、商品、分批、售后、应付与实付。缺原单保留已确认出库。稳定客户 ID、原行 ID、图片及报价版本未保证同包返回。无 OA 专用详情授权。|
|O2|GET /integration/v1/commercial-fulfillments/{order_no} 暂缺。草案中 from_revision 为上次已收版本，revision 为本次版本，as_of 为截至时间，complete 表示事实齐备，lines 按原行列批次。资料不全时建议 complete=false。规范要求 finance_cleared 为布尔值、commercial_status 为字符串，两者必填且均不得传 null。结清证据不足时的返回和展示方式待双方确认，不能据此判定未结清。完全无权拒绝。生产批次等 MES。|
|O3|接单看有效原单，发齐看原行累计有效发货，交付看签收，结清看财务确认，商业完结还需核对售后。按原单汇总、出库单去重，缺原行不猜配。隔离例 900 两批，应付 236.00，聚水潭实付 100.00，待收 136.00，客户未认领。不能据此确认到账。|
|O4|客户合并迁移报价、CRM 销售单及任务，来源客户软删除。合并清单未直接列聚水潭出库与买家关联，历史归属待验证。验收需对照合并前后 ID、回款、排行总额和两人下钻权限，防重计与越权。|

## 第二轮 · CRM 数据负责人、财务和 OA 分析负责人

|项|可供对账的事实及限制|
|---|---|
|S1|CRM 仅按权限提供销售归属、订单金额、确认退款、确认到账和已核毛利等业务事实，附期间、来源及更正依据。缺证据标明原因，聚水潭实付与确认到账分列。OA 负责提成规则、计算和工资核算。CRM 不输出提成金额。数据接口尚未联调。|
|S2|已有毛利，按销售额扣确认售后、商品出厂成本和实际物流费用，代收运费不得重复加。缺成本或运费标待核。税及推广费是否已计入待财务核定，不发布净利。隔离例 12 月 8 日业务员 8，订单 100，出库 10，单位成本 10、运费 5、确认退款 7，已核毛利 68.00。次日发货不重复算。明细只返回前 50 条。|
|S3|暂无可靠推广占比。建议同期同店已核推广费除以净业绩。店铺覆盖、费用来源及分母待确认。缺来源或分母为零返回 null 和原因，无权拒绝。|
|S4|大客户优先按确认实收降序，同时列成交额和已核毛利。建议客户实收除以同范围总实收。大客户名单、分母、到账来源及合并 ID 待签认，不能用聚水潭实付代替。|
|S5|GET /integration/v1/metrics/{metric_code} 暂缺。请求须带 entity_ref、period_start、period_end、rule_version 和 purpose（display、okr、payroll、ai）。响应使用 value、status、rule_version，修订按 result_id 和 correction_of 关联。两类查询均须 X-Request-ID。建议 sales_net、cash_received、gross_profit_verified 分列。业绩按北京时间首张有效出库单建单日，含待出库，取消作废剔除。分批只计一次最终应付，确认退货退款扣回原销售月，免费补发不重复算。拆合单需结算和去重依据。公司含未认领，归属不明不分个人。|

## 第二轮 · 报价和授权负责人

|项|现状及建议|
|---|---|
|Q1|内部按 quote_id 查版本及相邻差异。GET /integration/v1/quote-comparisons/{quote_ref} 暂缺。公共规范要求 base_version 和 current_version 均为整数，CRM 版本映射待确认。purpose 仅 display 或 ai。无历史不发请求。响应含 base、current 两个 Cost 对象。撤回或过期仅供历史参考。|
|Q2|CRM 按同 SKU、规格、工艺、单位、批量阶梯、税价和运费判断单价可比，整批另核数量。仅人民币。历史核价快照与预估成本可作参考，缺成本不报成本差额。未确认可交付 BOM，实耗与生产实际成本等 MES。附件含可比、单位不同、无历史。|
|Q3|内部 price:manage 控制成本明细，strip_comparison_cost 仍保留 profit_delta、profit_delta_exact、margin_delta。OA 应在 CRM 服务端按用途白名单输出。F03e 不附加底价、利润或差额。无法安全提供规定成本对象时建议整项拒绝，原单无权拒绝。|
|I1|建议专用服务凭据加可信员工身份和用途，CRM 复核企业、员工、团队、客户、店铺及期间交集。单独传员工 ID 无效。下钻再次检查原单权限。OA 助手同样受限。凭据另交，实际授权方案待签认。|

### 现有内部 GET 查询索引

以下走 CRM 登录及数据范围，不能交给 OA 直接调用。

|路径|权限及参数|结果|
|---|---|---|
|/api/v1/orders/jst|order:view，date_from、date_to、page、page_size 1–100，核有效单显式 include_cancelled=false|按已确认出库查订单，区别于业绩建单日|
|/api/v1/orders/jst/{jst_order_id}|order:view，聚水潭内部单号|has_order_snapshot、order_snapshot_restricted、items、shipments、after_sales，缺原单不补零|
|/api/v1/orders/jst/{root}/quote-link|order:view 和 quote:view|核报价关联|
|/api/v1/receivables/jst|payment:view，order_no、page、page_size|应付、实付、待收，客户名可空|
|/api/v1/shipments/daily-board|order:view，date、include_rankings、sku_status|业绩和排名|
|/api/v1/customer-margin|order:view 和归属，date_from、date_to|by_customer、by_owner、by_shipment，不能直接用作完整明细或 OA 成本授权|
|/api/v1/quotes/{quote_id}/version-comparison|quote:view 和对象范围|versions、latest_version_id、diffs|

草案统一用北京时间左闭右开期间，CNY 元两位小数字符串。真零 0.00，缺数和待核为 null 加原因。部分覆盖单列范围。更正保留旧修订并递增版本，OA 锁期处理待定。建议 400 参数错误、401 身份无效、403 越权、404 无对象、409 版本冲突、503 依赖不可用。业务附件为设计样例，双方确认后另排实现。
