# 2026-12-09 一期落地证据摘要

- 分支/提交：feat/shipment-ledger-20261209 = 5204bfb7 → fd319c21 → e5d39dd0；主工作区 release/product-list-polish-20261205 快进到 e5d39dd0；均已推 github（不推 origin）。
- 后端全量：2834 passed / 0 failed（pytest -q，隔离 sqlite 替身会话）。
- 新增回归：tests/test_shipment_ledger.py（范围/金额关/归属/重跑幂等/作废保留/认领回填/API 权限）6 条；tests/test_product_writeback.py（差量入箱/身份门槛/清空语义/失败重试/防回环结构断言）5 条。
- 迁移演练：alembic heads 单一 d8f0b2c4e6a3；c7e9a1b3d5f2 与 d8f0b2c4e6a3 离线 DDL 在隔离 sqlite 执行成功，四表+出箱表列与 ORM 完全一致，products 新增 short_name/remark 验证通过。
- 前端：npm run build（tsc -b + vite）exit 0；oxlint 0 errors（63 warnings 均为存量）。
- 桥接写权限依据：旧网关空参探测 jushuitan.itemsku.upload 返回 130（有权限）；字段规则依官方 docId=4 / 2242（不传不动、传空清空、≤150 条、sku_id+i_id 不存在会新建 → 身份不全不入箱）。
- 未部署、未改生产；两个新开关默认 False。
