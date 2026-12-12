import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { runInNewContext } from 'node:vm'
import test from 'node:test'
const require = createRequire(new URL('../frontend/package.json', import.meta.url))
const ts = require('typescript')
const source = readFileSync(new URL('../frontend/src/modules/logistics/freight-quantity.ts',import.meta.url),'utf8')
const exports = {}
runInNewContext(ts.transpileModule(source,{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022}}).outputText,{exports})
const plan = exports.freightQuantityPlan

test('单件每件一包，按商品原单位显示',()=>{
 const p=plan('single','27','','套')
 assert.equal(p.full,27);assert.equal(p.tail,0);assert.equal(p.totalPackages,27)
 assert.match(p.summary,/27 套/)
})
test('整箱27件、每箱10件，拆成2整箱和7件尾箱',()=>{
 const p=plan('carton','27','10')
 assert.equal(p.full,2);assert.equal(p.tail,7);assert.equal(p.totalPackages,3)
 assert.match(p.summary,/1尾箱 × 7 件/)
})
test('整箱精确装满不多算尾箱；少于一箱只需要尾箱',()=>{
 const whole=plan('carton','20','10');assert.equal(whole.full,2);assert.equal(whole.tail,0)
 const tail=plan('carton','7','10');assert.equal(tail.full,0);assert.equal(tail.tail,7);assert.equal(tail.totalPackages,1)
})
test('缺少装箱数、无效数量和超量不静默取整或默认装箱',()=>{
 for(const n of ['', '0','-1','2.5','Infinity','100001']) assert.ok(plan('single',n,'').error)
 for(const box of ['', '0', '2.5', '100001']) assert.ok(plan('carton','27',box).error)
})
test('非计件单位不把商品数量当包数，手动按包仍可试算',()=>{
 assert.ok(plan('single','20','','米').error)
 assert.equal(plan('manual','20','','米').totalPackages,20)
})
