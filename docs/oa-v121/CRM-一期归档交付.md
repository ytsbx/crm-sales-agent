# CRM V1.2.1 一期归档交付

CRM 基线为远端 master 的 `06eea6e9`。本轮在独立分支 `codex/oa-v121-crm` 实现三个只读归档接口。OA 负责联调、OKR、工资与提成结算。

## 接口及调用方可见变化

所有请求携带一个 `X-Request-ID` 和一个 `Authorization: Bearer <专用令牌>`。成功返回既有契约的 JSON 对象，金额和数量使用十进制字符串，金额币种为人民币。三个路径都返回 `Cache-Control: no-store`。错误返回 `request_id`、`message_id`、`error_code`、`message`、`retryable`、`retry_after_seconds` 和 `issues`。

| GET 路径 | 参数 | 成功字段和缺失处理 |
| --- | --- | --- |
| `/integration/v1/metrics/sales_net` | `entity_ref`、`period_start`、`period_end`、`rule_version`、`purpose` | `tenant_id`、`metric_code`、上述参数中的对象、期间和规则版本、`value`、`unit`、`status`、`reason`、`as_of`、`evidence_refs`、`result_id`、`correction_of`。`partial/missing/pending_review` 的 `value` 为 null。未发布归档返回 404 `NOT_FOUND`。 |
| `/integration/v1/commercial-fulfillments/{order_no}` | `from_revision`，初次用 0 | `order_no`、`revision`、`as_of`、`complete`、`lines`、`finance_cleared`、`commercial_status`。行内包含原行、单位、应发、未分配、份额、已发、原签收与尚未发货。每个份额包含来源、分配、发运、原签收、补发签收、豁免、确认状态及凭证。请求修订不高于当前修订时返回完整快照；超前返回 409。 |
| `/integration/v1/quote-comparisons/{quote_ref}` | `base_version`、`current_version`、`purpose=display` 或 `ai` | `quote_ref`、历史和当前版本、`revision`、`as_of`、`comparable`、`reason`、`base`、`current`。成本对象包含 SKU、版本、批次引用、依据、单位、单位材料量、单位成本、币种、含税口径和证据。CRM 此路径提供报价快照成本，`basis=reference`，未知批次与材料量为 null。 |

履约和核价在 CRM 主应用从原先的 404 变为默认关闭时的 403 `CAPABILITY_DISABLED`，启用后才按范围读取。未找到完整归档返回 404 `EVIDENCE_REQUIRED`。履约和核价令牌错误返回 401，指标延续原 403 行为。查询超范围返回 403。外部调用方需按业务错误码及状态展示。还未发布归档的单据显示待核。

一期 `order_no` 使用聚水潭 `o_id` 十进制字符串，OA 需映射来源单号。成本比较仅在当前报价版本仍对应归档时可读。OA 使用 `comparable` 控制涨跌展示，缺工艺证据时保留原因并禁止计算差额。

## 指标和业务来源

| 指标 | CRM 可核实来源及口径 | 一期范围 |
| --- | --- | --- |
| 销售净额 `sales_net` | 与 CRM 出货业绩一致。以聚水潭出库建单日按北京时间左闭右开统计。按有效出库、原单和首批归并，同一原单只计一次。优先用原单最终应付，按现有规则使用线下出库应付及供销核对金额，已确认退货与仅退款扣回原销售月。日期或金额缺失时不提供净额，零额只有在凭证齐备时才可归档。 | 规则 1，仅公司级、配置的期间和用途。属于销售业绩，财务到账与发薪另有口径。 |
| 提成 | CRM 可提供上面的销售基数及可追溯证据。正式人员归属、比例阶梯、退补、结算期间需 OA 与业务确认。 | 由 OA 核定及结算。CRM 未提供提成金额字段。 |
| 利润 | 报价单的有效成本快照可作报价参考。实际利润需要成交、出库、退补、实际成本及纳入费用逐单关联，并确认含税与分摊规则。 | 仅支持单 SKU 报价参考成本对比。实际利润待逐单对账。 |
| 推广占比 | 本轮核对未找到可与销售订单核实关联的推广归因凭证。需确认采用推广归因成交占比还是推广费率，以及渠道、归因窗口、扣退款与分母。 | 未发布。 |
| 大客户贡献度 | CRM 有客户等级和客户关联，但等级不自动等同于大客户。需确认客户名单、生效期、关联补齐及销售净额分母。 | 未发布。 |

## 权限、迁移及发布

按部署企业设置 `OA_TENANT_ID`。应用默认 `OA_ARCHIVE_ENABLED=false`。启用后从密钥管理注入至少 32 字符的独立随机 `OA_ARCHIVE_TOKEN`，与待办、审批、登录凭据分离。每个能力均配置明确的 CRM 读取身份与对象范围。以下是合成的 `OA_ARCHIVE_SCOPE` 内容。

```json
{
  "metrics": {"entity_ref":"company","period_start":"2026-12-08","period_end":"2026-12-09","rule_version":1,"purpose":"display"},
  "metric_reader_id":8,
  "orders":["900"],
  "order_reader_id":8,
  "quotes":[["Q1",1,2,"display"]],
  "quote_reader_id":101
}
```

指标须为有效的管理员，或有 task:manage 的销售主管，且具有 customer:view 及全公司范围。履约须有 order:view 及全公司范围。成本须同时具备 quote:view、price:manage，且报价与两个版本当前仍可见。每次请求复核绑定人员的现行状态和权限。企业从受控配置决定，外部请求不可指定企业。当前配置每次授权一个公司指标期间及用途，履约与报价可以配置多条显式授权。

Alembic `0a121d17a001` 在 `0a121d16c001` 上建追加式表 `oa_result_history`，无历史回填。先升级迁移再启用。修订在事务中写入，版本冲突后重新读取最新归档再发布。指标重跑相同结果会去重，更正指向前一结果。应用回退可先关闭读取开关并保留表。执行迁移降级会删除归档表。通过 HTTPS 反向代理时可显式引入 `ops/deploy/oa-archive-lookup.inc`，检查三条路径和禁止缓存后再启用。

归档由有数据库写权限的 CRM 运维在核实证据后运行。在 `backend` 中使用 `python -m scripts.publish_oa_archive <metric|fulfillment|quote> <核实凭证.json>`。三个 GET 均只读已有归档。发布输入字段以下面合成样例为准。

- Metric 输入 `as_of`、`evidence_refs`，按授权期间从 CRM 重新取数。证据编号由操作者填入已核查的聚水潭同步和对账记录。
- Fulfillment 输入 `as_of`、`order_id`、`revision`、`commercial_status`、`finance_cleared`、`finance_evidence_ref`、`allocations`。分配输入包含 `oi_id`、`crm_line_id`、`detail_ids` 和 `portion`。从聚水潭原单行与已确认出库明细校验每笔发运。签收、补发、豁免、商业状态、结清及仓库或 MES 的份额引用来自已核实的外部证据，财务凭证附在份额证据里。缺少任一必要依据不发布。仍需由 OA 与业务确认实际凭据来源及传递方案。拆合单、售后原单和未定位套装组件仍需专项核对。
- Quote 输入 `as_of`、`quote_id`、`base_version`、`current_version`、`revision` 和可选 `process_refs`，键为报价明细 ID，值为已核对工艺凭证。对比要求两版各有一条完整人民币成本快照。换 SKU、单位、规格、批量或缺少同一工艺凭证时标记不可比。多商品报价、MES 实际批次成本、实际材料量与报价计价依据的映射仍待确认。

## 合成样例

请求示例均指定 `X-Request-ID: oa-demo-1` 和专用 Bearer 凭据。以下数据仅用于联调。

```text
GET /integration/v1/metrics/sales_net?entity_ref=company&period_start=2026-12-08&period_end=2026-12-09&rule_version=1&purpose=display
GET /integration/v1/commercial-fulfillments/900?from_revision=0
GET /integration/v1/quote-comparisons/Q1?base_version=1&current_version=2&purpose=display
```

指标发布输入与示例响应如下。

```json
{"as_of":"2026-12-17T01:00:00Z","evidence_refs":["DEMO-JST-1"]}
```

```json
{"tenant_id":"demo","metric_code":"sales_net","rule_version":1,"entity_ref":"company","period_start":"2026-12-08","period_end":"2026-12-09","value":"100.0000","unit":"CNY","status":"complete","reason":null,"as_of":"2026-12-17T01:00:00.000Z","evidence_refs":["DEMO-JST-1"],"correction_of":null,"result_id":"demo-result-1"}
```

履约发布输入如下。合成单 900 的原行 1 已由出库明细 100 发 2 件，已核实尚未签收且未结清。

```json
{"as_of":"2026-12-17T01:00:00Z","order_id":900,"revision":1,"commercial_status":"shipped","finance_cleared":false,"finance_evidence_ref":"F-900","allocations":[{"oi_id":1,"crm_line_id":51,"detail_ids":[100],"portion":{"portion_ref":"P1","source":"external","scope_ref":"warehouse","allocated":"2","shipped":"2","signed":"0","replacement_signed":"0","waived":"0","confirmed":true,"evidence_refs":["WMS-1"]}}]}
```

```json
{"order_no":"900","revision":1,"as_of":"2026-12-17T01:00:00Z","complete":true,"lines":[{"crm_line_id":51,"unit":"件","effective_qty":"2","unassigned":"0","portions":[{"portion_ref":"P1","source":"external","scope_ref":"warehouse","allocated":"2","shipped":"2","signed":"0","replacement_signed":"0","waived":"0","confirmed":true,"evidence_refs":["WMS-1","F-900","jst-10-100"]}],"shipped":"2","signed":"0","outstanding":"0"}],"finance_cleared":false,"commercial_status":"shipped"}
```

核价发布输入与示例响应如下。

```json
{"as_of":"2026-12-17T01:00:00Z","quote_id":1,"base_version":1,"current_version":2,"revision":1,"process_refs":{"1":"process-A","2":"process-A"}}
```

```json
{"quote_ref":"Q1","base_version":1,"current_version":2,"revision":1,"as_of":"2026-12-17T01:00:00Z","comparable":true,"reason":null,"base":{"item_ref":"ABC","version":1,"lot_ref":null,"basis":"reference","unit":"件","material_per_unit":null,"unit_cost":"11.5000","currency":"CNY","tax_mode":"TAX_EXCLUSIVE","evidence_refs":["quote-item-1","process-A"]},"current":{"item_ref":"ABC","version":2,"lot_ref":null,"basis":"reference","unit":"件","material_per_unit":null,"unit_cost":"12.5000","currency":"CNY","tax_mode":"TAX_EXCLUSIVE","evidence_refs":["quote-item-2","process-A"]}}
```

## 验证和待 OA 配合

- CRM 归档相关回归采用内存 SQLite 和主应用 ASGI。覆盖默认关闭、授权范围、令牌复用拒绝、访问撤权、合成订单指标发布与读取、成本权限、履约明细和归档修订。PostgreSQL 在独立临时实例验证从空库迁移到新 head，再执行本次迁移降级与重升。
- OA 从测试凭据渠道接收服务令牌、企业、公司对象、期间、用途及版本映射。按 403、404、409 和指标的非完整状态验收展示。核价以 `comparable` 为准，履约用 `o_id` 关联并以 `revision` 消费快照。
- OA 与业务确认真实证据转交方式、月末归档和更正机制。先用合成样例完成双方 HTTPS 验证，再配置真实单据、审批和凭据。当前尚未完成跨服务 HTTPS 复测。
