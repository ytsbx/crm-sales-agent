# 2026-12-09 一期落地证据摘要

- 分支/提交：feat/shipment-ledger-20261209 = 5204bfb7 → fd319c21 → e5d39dd0；主工作区 release/product-list-polish-20261205 快进到 e5d39dd0；均已推 github（不推 origin）。
- 后端全量：2834 passed / 0 failed（pytest -q，隔离 sqlite 替身会话）。
- 新增回归：tests/test_shipment_ledger.py（范围/金额关/归属/重跑幂等/作废保留/认领回填/API 权限）6 条；tests/test_product_writeback.py（差量入箱/身份门槛/清空语义/失败重试/防回环结构断言）5 条。
- 迁移演练：alembic heads 单一 d8f0b2c4e6a3；c7e9a1b3d5f2 与 d8f0b2c4e6a3 离线 DDL 在隔离 sqlite 执行成功，四表+出箱表列与 ORM 完全一致，products 新增 short_name/remark 验证通过。
- 前端：npm run build（tsc -b + vite）exit 0；oxlint 0 errors（63 warnings 均为存量）。
- 桥接写权限依据：旧网关空参探测 jushuitan.itemsku.upload 返回 130（有权限）；字段规则依官方 docId=4 / 2242（不传不动、传空清空、≤150 条、sku_id+i_id 不存在会新建 → 身份不全不入箱）。
- 未部署、未改生产；两个新开关默认 False。

## 2026-12-09 下午：映射字典 + 隔离验收（真实只读数据）

- 映射字典提交 58985298（JstSalesLink：单上人名→CRM 员工，字典优先、人工不改判、指认回填同名历史）；主区 --no-ff 合并 a991c4ad、进度归档 880274d1，均推 github。
- 隔离验收库：本地 PG crm_iso_shipment_20261209（新建），alembic 真库升级到 head；种子 scripts/seed.py + 9 名真实姓名员工（与聚水潭/天初 OA 同源截图核对）。
- 真实只读源：rag 桥接 /open/orders/out/simple/query 拉 8 窗（昨天 io_date 全量 + 7 天 modified 逐天）共 346 页，落 acceptance/pages-20261209.json（14MB，只读不写聚水潭）。
- 首轮落账：inserted 2127 / 跨窗重复 451 / 范围外跳过 14472；金额关 verified 1084 / pending 1043 / anomaly 0（供销缺实付→待核，符合 12/8 证据）。
- 闭环验证：挂买家对照后历史单回填翻自动（auto 4→+认领回填 30）；认领 backfilled 30；指认「王松（贰一）→刘帅帅」backfilled 38；二轮重跑 inserted 0（幂等）。证据 acceptance/sync-result.json。
- 验收抓到并修复的两个真问题（SQLite 测不出/原实现缺口）：
  1. 平台加密 shop_buyer_id 超 128 字符 → 迁移 e4c6d8f0a2b5 加宽 512；
  2. 买家/分销对照确认后历史未归属单不回填 → service 增 _backfill_link（认领过的不动），补回归 2 条（test_buyer_link_confirm_backfills_history / test_drp_link_confirm_backfills_history）。
- 前端入口点击截图 8 张：acceptance-ui/01-台账列表 … 08-产品编辑新字段（台账/详情/认领/映射/指认/买家对照/回写队列/编辑新字段）。
- 验收脚本可复跑：backend/scripts/check_shipment_acceptance.py（只读页文件入参，写只落隔离库）。
- 后端全量：2838 条用例两次全跑 exit 0（含新增对照回填 2 条）；台账回归 10 条单跑全过。
- 仍未部署；开关默认 False 不变。

## 二期第 1 步（2026-12-09 晚）：订单接号＋路B兜底

- 分支 feat/order-link-20261209 @ 28bc6475；主仓合并 f628e778；迁移 f5a7c9e1b3d6。
- 路B口径（主人回"B"拍板）：面单业务员空或客户认不出 + o_id 接号 → 订单客户/签单人兜底（basis=order_link）；面单写了业务员不改判；认领过的不动。
- 验收：隔离库真页源重跑，13826021 挂 SO202612090001（张三/宁波宏远/自动归属）；截图 acceptance-ui-orderlink/01~03。
- 测试：台账 13 条、全量 2841 条 exit 0；build/oxlint 干净。未部署。
- 下一步等请示：二期第 2 步订单写回聚水潭。

## 二期第 2 步（2026-12-09，代码完成、测试暂缓）
- 口径：人工入箱／写时选店记住上次／回款映射付款／取消仅未发货同步作废；改单不同步。
- 代码：队列迁移 b2d4f6a8c0e1（隔离库未升级）、helper/service/router/scheduler、前端按钮＋Tag＋弹窗；开关默认关。
- 验证：7 条新回归此前过；本轮 build/oxlint 干净；全量回归与隔离验收按主人指示暂缓（"做完先不测试，放那"）。
- 提交：206d517b（分支）／c319898f（主仓合并），均推 github；未部署。

## 汇总层（2026-12-09，A 口径，已验证）
- 每日出货榜（归属业务员/作废排除/待核异常单列/未归属桶）＋点人展开当日单＋订单核账货款只算一次。
- 验证：新回归 5 过、台账 13 过、全量 2853 绿；隔离库只读：12-08 合计 127546.04/440 张，核账 1824 组。
- 作废影响面分析：void-impact-analysis.md。提交 4122c60c／主仓 f4d1f1b3，推 github；未部署。
