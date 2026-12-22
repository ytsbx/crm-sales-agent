import test from 'node:test'
import assert from 'node:assert/strict'
import { previewLine } from '../src/modules/quote/quoteLinePreview.ts'

test('整行计算后四舍五入，保留四位单价', () => {
  assert.deepEqual(previewLine('2000', '1.2345', '1'), {amount:'2469.00', gain:'0.2345', rate:'19.00', loss:false})
  assert.equal(previewLine('1.005', '1').amount, '1.01')
  assert.equal(previewLine('0.001', '4.9999').amount, '0.00')
})
test('不显示未授权或缺失的毛利，零成本与缺失分开', () => {
  assert.deepEqual(previewLine('2','40'), {amount:'80.00'})
  assert.deepEqual(previewLine('2','40',''), {amount:'80.00'})
  assert.equal(previewLine('2','40','0').rate, '100.00')
})
test('正负毛利及无效输入', () => {
  assert.deepEqual(previewLine('1000','40','30'), {amount:'40000.00',gain:'10.00',rate:'25.00',loss:false})
  assert.deepEqual(previewLine('1','3','4'), {amount:'3.00',gain:'-1.00',rate:'-33.33',loss:true})
  for (const price of ['', '0', '-1', '0.00001', '1e2']) assert.equal(previewLine('1', price), null)
  assert.equal(previewLine('1.0001','1'), null)
})
