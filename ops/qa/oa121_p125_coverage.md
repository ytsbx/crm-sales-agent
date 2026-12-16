# CRM 认领至销售业绩隔离核验

2026-12-16，SQLite 内存库与模拟数据。初验 340 项通过，1 项已知失败。修复后扩大回归，355 项全部通过。未接真实 OA、聚水潭或生产库。

| 环节 | 本轮核验范围 | 结果 |
|---|---|---|
| 客户认领 | 买家与收件人区分、分销商优先、选单回填、后续自动关联、作废过滤 | 通过 |
| 客户合并 | 当前数据范围、价格可见性、冲突处理权限、重复记录结案 | 通过 |
| 合同 | 新建客户至报价确认、合同台账、Word、模拟审批与回签任务 | 通过 |
| 内部报价版本对比 | 价格管理员读取无成本报价 | 已修复，真实零值保留 |
| OA 核价 F03e | 旧版或新版缺成本凭证、明确零成本 | 缺凭证时拒绝，明确零值可返回 |
| 毛利与销售净额 | 销售 100 元、2 件、账单运费 5 元，单件成本分别缺失、0、10 元 | 出库、客户、业务员毛利分别为空、95、75 元。三组 sales_net 均为 100 元，无成本、毛利、净利润字段 |

## 已修复

未维护成本的 SKU 创建报价明细，cost_present_snapshot 为假。价格管理员调用 GET /quotes/{quote_id}/version-comparison 时，backend/app/modules/quote/service.py 的 version_comparison 直接汇总占位值，cost_total、unit_cost、avg_cost 均返回 0。现已按快照完整性返回空值，毛利和跨版差额同步处理。前端不再回退到原始明细零值。当前仅验证路由返回，未核验浏览器渲染、真实 OA 接收和历史库完整性。

## 复跑

仓库根目录用 zsh 或 bash 执行。第二条单跑内部对比。

```sh
PYTHONPATH=backend/tests:backend:ops/qa backend/.venv/bin/python -m pytest -q -o addopts='' --tb=short ops/qa/test_oa121_cost_boundaries.py backend/tests/test_{shipment_board,shipment_ledger,customer_dedup_scope,customer_shipment_history,customer_contract_flow,contract_docx,contract_ledger,oa_contract_flow,quote_cost_gate,batch7_cost_lifecycle,oa_source_mapping,oa_p3_boundaries,oa_sales_metric,sales_review,jst_quotes}.py ops/qa/test_oa121_{customer_to_signature,profit_probe}.py backend/tests/test_reported_security_and_boundaries.py
PYTHONPATH=backend/tests:backend:ops/qa backend/.venv/bin/python -m pytest -q -o addopts='' --tb=short ops/qa/test_oa121_cost_boundaries.py -k internal_comparison
```
