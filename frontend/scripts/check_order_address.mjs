import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import ts from 'typescript'
const require = createRequire(import.meta.url)
require.extensions['.ts'] = (module, filename) => module._compile(ts.transpileModule(readFileSync(filename,'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,esModuleInterop:true}}).outputText,filename)
const {pastedOrderAddress: parse} = require('../src/modules/quote/customerOrderAddress.ts')
const base = {province:'湖南省',city:'衡阳市',district:'',address:''}
for (const input of ['湖南省衡阳','湖南衡阳','衡阳','衡阳市','湖南省 衡阳市']) {
  assert.deepEqual({...base,district:'旧区',address:'旧街道',...parse(input)},base)
}
assert.deepEqual(parse('湖南省'),{...base,city:''})
assert.deepEqual(parse('湖南省衡阳市祁东县'),{...base,district:'祁东县'})
assert.deepEqual(parse('湖南衡阳祁东县测试路5号'),{...base,district:'祁东县',address:'测试路5号'})
assert.deepEqual(parse('张三 13800000000 湖南省衡阳市祁东县测试路5号'),{...base,district:'祁东县',address:'测试路5号',receiver_name:'张三',receiver_phone:'13800000000'})
assert.deepEqual(parse('北京市朝阳区'),{province:'北京市',city:'北京市',district:'朝阳区',address:''})
assert.equal(parse('湖南省衡'),null)
assert.deepEqual(parse('湖南省衡阳县'),{...base,district:'衡阳县'})
assert.deepEqual(parse('全球 191821 湖南省祁东县哈哈哈镇店'),{...base,district:'祁东县',address:'哈哈哈镇店',receiver_name:'全球',receiver_phone:''})
assert.deepEqual(parse('湖南祁东县'),{...base,district:'祁东县'})
assert.deepEqual(parse('浙江省义乌市稠城街道'),{province:'浙江省',city:'金华市',district:'义乌市',address:'稠城街道'})
assert.equal(parse('江苏省鼓楼区测试路'),null)
assert.equal(parse('无效内容'),null)

const {customerAddressToSave, customerOrderAddress} = require('../src/modules/quote/customerOrderAddress.ts')
for (const text of ['湖南省 衡阳市 祁东县 测试路5号', '北京市 朝阳区 示例街1号']) {
  const location = customerOrderAddress(text)
  assert.equal(customerAddressToSave({...location, receiver_name:'测试', receiver_phone:'13800000000'}),text)
  assert.deepEqual(customerOrderAddress(customerAddressToSave(location)),location)
  assert.equal(customerAddressToSave({...location, district:''}),'')
  assert.equal(customerAddressToSave({...location, address:'***'}),'')
}
const shortRegion = {province:'湖南',city:'衡阳',district:'祁东',address:'测试路1号'}
assert.deepEqual(customerOrderAddress(customerAddressToSave(shortRegion)),shortRegion)
for (const phone of ['13800000000', '1380000000']) {
  assert.deepEqual(parse('浙江省义乌市国际商贸城，张小明，' + phone), {
    province:'浙江省', city:'金华市', district:'义乌市', address:'国际商贸城',
    receiver_name:'张小明', receiver_phone:phone.length === 11 ? phone : '',
  })
}

for (const text of ['浙江省义乌市', '浙江义乌市', '浙江省 义乌', '浙江义乌']) {
  for (const address of ['', '国际商贸城']) {
    const expected = {province:'浙江省',city:'金华市',district:'义乌市',address}
    assert.deepEqual(parse(text + address),expected)
    assert.deepEqual(customerOrderAddress(text + address),expected)
  }
}
assert.deepEqual(parse('浙江省桐庐县测试路'),{province:'浙江省',city:'杭州市',district:'桐庐县',address:'测试路'})
assert.deepEqual(parse('浙江省金华市义乌市国际商贸城'),parse('浙江义乌国际商贸城'))
assert.equal(customerOrderAddress('江苏省鼓楼区测试路').city,'')

const { deliveryErrors, orderErrorMessage } = require('../src/modules/quote/orderValidation.ts')
const both = deliveryErrors({ landline: '1', receiver_zip: '1' })
assert.match(both.landline, /固话/)
assert.match(both.receiver_zip, /6位数字/)
assert.equal(orderErrorMessage('参数校验失败：landline、receiver_zip'), '未提交，' + both.landline + '；' + both.receiver_zip)
assert.deepEqual(deliveryErrors({ landline: ' ', receiver_zip: '' }), {})
assert.deepEqual(deliveryErrors({ landline: '(0579) 8888-8888', receiver_zip: '012345' }), {})
assert.deepEqual(Object.keys(deliveryErrors({ landline: '123-456', receiver_zip: '' })), ['landline'])
assert.deepEqual(Object.keys(deliveryErrors({ landline: '', receiver_zip: '12345a' })), ['receiver_zip'])
assert.equal(orderErrorMessage('请按原编号回查'), '提交未确认，请按原编号回查')
assert.equal(orderErrorMessage('参数校验失败：manual_payment.amount'), '未提交，请核对手工支付信息')

for (const text of ['19100001212', '手机号：191 0000 1212', '+86 191-0000-1212']) {
  assert.deepEqual(parse(text), {receiver_phone: '19100001212'})
}
for (const text of ['1910000121', '191000012123', '19100001212 13800000000', '191****1212']) {
  assert.equal(parse(text), null)
}
for (const text of ['19100001212。湖南祁东', '19100001212， 湖南祁东', '湖南祁东。19100001212','191 0000 1212\n湖南祁东']) {
  assert.deepEqual(parse(text), {...base, district:'祁东县', receiver_phone:'19100001212'})
}

const changed = parse('迁移 湖南永州   光年镇')
assert.deepEqual({...base, district:'祁东县',receiver_name:'旧姓名', ...changed},
  {province:'湖南省',city:'永州市',district:'',address:'光年镇',receiver_name:'迁移'})
assert.deepEqual(parse('张三 19100001212。湖南祁东 测试路'),{...base,district:'祁东县',address:'测试路',receiver_name:'张三',receiver_phone:'19100001212'})
assert.deepEqual(parse('湖南永州 光年镇'),{province:'湖南省',city:'永州市',district:'',address:'光年镇'})

const oldDelivery = {...base, district:'祁东县', address:'光明镇', receiver_name:'千游', receiver_phone:'19100001211'}
for (const text of ['千 19100001212', '千，19100001212', '19100001212 千', '收货人：千\n手机：191 0000 1212', '千19100001212']) {
  assert.deepEqual({...oldDelivery, ...parse(text)}, {...oldDelivery, receiver_name:'千',receiver_phone:'19100001212'})
}
assert.deepEqual(parse('张三 +86 191-0000-1212'), {receiver_name:'张三',receiver_phone:'19100001212'})
assert.deepEqual(parse('千 19100001212 湖南祁东 光明镇'), {...oldDelivery,receiver_name:'千',receiver_phone:'19100001212'})
assert.equal(parse('千 1910000121'),null)
assert.equal(parse('光明镇 19100001212'),null)
assert.equal(parse('千 19100001212 13800000000'),null)
