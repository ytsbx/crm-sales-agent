import test from 'node:test'
import assert from 'node:assert/strict'
import { amountGap, marginGap, paymentGap } from '../frontend/src/modules/order/verification.ts'

test('order amount distinguishes missing snapshot, restricted access and unsupported currency', () => {
  assert.equal(amountGap({has_order_snapshot: true}), '缺应付金额')
  assert.equal(amountGap({has_order_snapshot: false}), '未取得原单应付')
  assert.equal(amountGap({order_snapshot_restricted: true}), '原单受限')
  assert.equal(amountGap({unsupported_currency: true}), '仅支持人民币')
})

test('receipt issues do not turn an unknown payment into unpaid', () => {
  assert.equal(paymentGap([], 'paid'), '实付金额待核')
  assert.equal(paymentGap([], 'due'), '应付金额待核')
  assert.equal(paymentGap(['拆单实付异常，应付金额不符'], 'paid'), '拆单实付异常')
  assert.equal(paymentGap(['历史订单关联不明确，未显示付款信息'], 'due'), '订单关联待核')
  assert.equal(paymentGap(['拆单尚未核对到聚水潭原订单'], 'paid'), '拆单待核对')
})

test('service groups, zero sales and zero profit are distinct from missing amounts', () => {
  for (const actual of [true, false]) {
    assert.equal(marginGap({count: 2, service_count: 2, net: null}, actual), '—')
    assert.equal(marginGap({net: null, net_missing: 3}, actual), '3 单净额待核')
    assert.equal(marginGap({net: '0.00'}, actual), '商品成本待核')
  }
  assert.equal(marginGap({net: '10', product_gross: '0.00'}, true), '待运费结算')
})
