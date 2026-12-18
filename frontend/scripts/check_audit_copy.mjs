import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import ts from 'typescript'
const require = createRequire(import.meta.url)
require.extensions['.ts'] = (module, filename) => module._compile(ts.transpileModule(readFileSync(filename,'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS}}).outputText,filename)
const {auditChangeSummary: summary, auditActionLabel: action, auditFieldValue: value, auditTypeLabel: type} = require('../src/shared/audit-labels.ts')
assert.equal(type('library_shared'), '共享资料')
assert.equal(action('jst_order_submission_reserved'), '发起下单')
assert.equal(action('jst_order_submission_verified'), '下单成功')
assert.equal(action('jst_order_submission_cancelled'), '取消订单')
assert.equal(action('something_not_registered'), '其他操作')
assert.equal(summary({action:'jst_order_submission_cancelled',after_data:{order_id:'7194562'}}),'聚水潭订单 7194562 已取消')
assert.equal(summary({action:'library_bind',after_data:{enabled:false,sku:1}}),'已解除资料与指定商品的关联')
assert.equal(summary({action:'library_trash',after_data:{restore:true}}),'资料已从回收站恢复')
assert.equal(value('customer_id',2553),'2553')
assert.equal(value('size',25091),'24.5 KB')
assert.equal(value('made_at','2026-12-18T02:44:27.104738+00:00'),'2026-12-18 10:44')
