import test from 'node:test'
import assert from 'node:assert/strict'
import { freightDistricts, parseFreightAddress } from '../src/modules/logistics/freightAddress.ts'
import routes from '../../backend/app/modules/pricing/freight_destinations.json' with { type: 'json' }

for (const [value, province, city, district] of [
  ['浙江省义乌市国际商贸城，收件人，13800000000', '浙江', '金华', '义乌市'],
  ['浙江义乌', '浙江', '金华', '义乌市'],
  ['湖南祁东', '湖南', '衡阳', '祁东县'],
  ['张三 13800000000。湖南祁东', '湖南', '衡阳', '祁东县'],
  ['收货人：王女士\n电话：13800000000\n详细地址：广东省 深圳市 南山区 科技园', '广东', '深圳', '南山区'],
  ['北京市朝阳区朝阳路', '北京', '北京', '朝阳区'],
  ['重庆市云阳县', '重庆', '重庆', '云阳县'],
  ['江苏省苏州市昆山市', '江苏', '苏州', '昆山市'],
  ['浙江省', '浙江', '', ''],
  ['朝阳区', '', '', ''],
  ['13800000000', '', '', ''],
  ['湖南永州', '湖南', '永州', ''],
  ['广西壮族自治区南宁市青秀区','广西','南宁','青秀区'],
  ['海南省定安县','海南','定安',''],
  ['上海市浦东新区','上海','上海','浦东新区'],
  ['义乌市','浙江','金华','义乌市'],
  ['','', '', ''],
]) test(value || '清空', () => assert.deepEqual(parseFreightAddress(value), { province, city, district }))
test('逐一核对目录内省市区县组合及省略地级市时的归属', () => {
  for (const [province, cities] of Object.entries(routes)) {
    for (const city of cities) {
      for (const district of freightDistricts(province, city)) {
        const input = province + (province === city ? '' : city) + district
        assert.deepEqual(parseFreightAddress(input), {province, city, district}, input)
        const inferred = parseFreightAddress(province + district)
        if (inferred.city) assert.equal(inferred.city, city, province + district)
      }
    }
  }
})
