import divisions from 'china-division/dist/pca.json'
import destinations from '../../../../backend/app/modules/pricing/freight_destinations.json'

// Only split explicit administrative names. Preserve the original text on ambiguity.
export function customerOrderAddress(value?: string | null) {
  const address = value?.trim() ?? ''
  const stored = address.match(/^(.+?) ／ (.+?) ／ (.+?) ／ (.+)$/u)
  if (stored) return { province: stored[1], city: stored[2], district: stored[3], address: stored[4] }
  const inferred = omittedCity(address)
  if (inferred) return inferred
  const fallback = { province: '', city: '', district: '', address }
  const region = address.match(/^(北京市|上海市|天津市|重庆市|内蒙古自治区|广西壮族自治区|西藏自治区|宁夏回族自治区|新疆维吾尔自治区|[\u4e00-\u9fff]{2,3}省)[\s,，/]*(.+)$/u)
  if (!region) return fallback
  const [, province, rest] = region
  const municipality = province.endsWith('市')
  const place = municipality
    ? rest.replace(new RegExp('^' + province + '[\\s,，/]*'), '')
    : rest
  const city = municipality ? province : place.match(/^([\u4e00-\u9fff]{2,12}?(?:市|自治州|地区|盟))/u)?.[1]
  if (!city) return fallback
  const area = (municipality ? place : place.slice(city.length)).match(/^[\s,，/]*([\u4e00-\u9fff]{1,12}?(?:区|县|市|旗))[\s,，/]*(.*)$/u)
  if (!area || !area[2] || /[区县市旗]/u.test(area[1].slice(0, -1))) return fallback
  return { province, city, district: area[1], address: area[2] }
}

// 只补全字典中的完整地名，不能从“衡阳”推断收件人所在区县。
const regions: Record<string, string> = {
  北京: '北京市', 天津: '天津市', 上海: '上海市', 重庆: '重庆市',
  广西: '广西壮族自治区', 内蒙古: '内蒙古自治区', 宁夏: '宁夏回族自治区',
  新疆: '新疆维吾尔自治区', 西藏: '西藏自治区',
}
const cities = Object.entries(destinations).flatMap(([key, names]) => {
  const province = regions[key] ?? key + '省'
  return names.map(name => {
    const city = /(?:自治州|地区|盟|自治县|林区)$/u.test(name) ? name
      : ['定安', '屯昌', '澄迈', '临高'].includes(name) ? name + '县' : name + '市'
    return { key, province, name, city }
  })
})

// 省内区县唯一时才补市，避免把同名区县寄到错误的城市。
function omittedCity(text: string) {
  for (const [province, groups] of Object.entries(divisions)) {
    const key = cities.find(c => c.province === province)?.key
    const prefix = text.startsWith(province) ? province : key && text.startsWith(key) ? key : ''
    if (!prefix) continue
    const rest = text.slice(prefix.length).replace(/^[\s,，/]+/u, '')
    if (!rest) return null
    const entries = Object.entries(groups as Record<string, string[]>)
    // 明写地级市优先，避免把“衡阳”误当成“衡阳县”。
    if (entries.some(([city]) => rest.startsWith(city))) return null
    const matches: { city: string; district: string; length: number }[] = []
    for (const [city, districts] of entries) {
      for (const district of districts) {
        if (!district || district === '市辖区') continue
        if (rest.startsWith(district)) {
          matches.push({ city, district, length: district.length })
        } else if (/[市县]$/u.test(district) && district.length >= 3) {
          const short = district.slice(0, -1)
          if (rest.startsWith(short) && !/^[市县区旗路街巷村镇乡]/u.test(rest.slice(short.length))
            && !entries.some(([parent]) => parent === short + '市')) {
            matches.push({ city, district, length: short.length })
          }
        }
      }
    }
    const full = matches.filter(m => m.length === m.district.length)
    const candidates = full.length ? full : matches
    if (candidates.length !== 1) return null
    const { city, district, length } = candidates[0]
    if (/直辖县级|直辖行政/u.test(city)) return null
    return { province, city: province.endsWith('市') ? province : city, district,
      address: rest.slice(length).replace(/^[\s,，/]+/u, '') }
  }
  return null
}

function partialAddress(input: string) {
  const text = input.replace(/^[\s,，/]+|[\s,，/]+$/gu, '')
  const exactCities = cities.filter(item => item.city === text || item.name === text)
  if (exactCities.length === 1 && !cities.some(item => item.key === text && !item.province.endsWith('市'))) {
    const { province, city } = exactCities[0]
    return { province, city, district: '', address: '' }
  }
  for (const { key, province, name, city } of cities) {
    const explicit = text.startsWith(province)
    const hasProvince = explicit || text.startsWith(key)
    const rest = text.slice(explicit ? province.length : key.length).replace(/^[\s,，/]+/u, '')
    const municipality = province.endsWith('市')
    if (hasProvince && !rest) return { province, city: municipality ? province : '', district: '', address: '' }
    if (!hasProvince) continue
    const area = municipality ? rest.replace(new RegExp('^' + province), '')
      : rest.startsWith(city) ? rest.slice(city.length)
      : rest.startsWith(name) ? rest.slice(name.length) : null
    if (area == null) continue
    const districtText = area.replace(/^[\s,，/]+/u, '')
    if (/^[县区旗]/u.test(districtText) && !rest.startsWith(city)) return null
    if (!districtText) return { province, city, district: '', address: '' }
    const match = districtText.match(/^([\u4e00-\u9fff]{1,12}?(?:区|县|市|旗))[\s,，/]*(.*)$/u)
    if (match) return { province, city, district: match[1], address: match[2] }
    return { province, city, district: '', address: districtText }
  }
  return null
}

export function pastedOrderAddress(value: string) {
  const text = value.replace(/[：:]/gu, ' ').replace(/\s+/gu, ' ').trim()
  const single = text.replace(/[，,。；;]+$/u, '').trim().match(/^(?:(?:手机号码|手机号|手机|联系电话|电话)\s*)?(?:\+86[ -]?)?(1[3-9]\d[ -]?\d{4}[ -]?\d{4})$/u)
  if (single) return { receiver_phone: single[1].replace(/[ -]/g, '') }
  const mobile = /(?<!\d)(?:\+86[ -]?)?(1[3-9]\d[ -]?\d{4}[ -]?\d{4})(?!\d)/u.exec(text)
  const cleaned = text.replace(/(?:收货人|收件人|联系人|手机号码|联系电话|手机号|手机|所在地区|收货地址|详细地址|地址)\s+/gu, ' ')
  // 地址在前时只拆分明确用逗号分隔的姓名和手机号。
  const tail = cleaned.match(/^([^,，;；]+)[,，;；]\s*([\p{Script=Han}·]{1,5})\s*[,，;；]\s*(1[3-9]\d{8,9})$/u)
  const withoutMobile = tail ? tail[1].trim() : mobile ? cleaned.replace(mobile[0], ' ').replace(/^[\s,，。;；]+|[\s,，。;；]+$/gu, '') : cleaned
  let regionIndex = withoutMobile.search(/北京市|上海市|天津市|重庆市|内蒙古自治区|广西壮族自治区|西藏自治区|宁夏回族自治区|新疆维吾尔自治区|(?:河北|山西|辽宁|吉林|黑龙江|江苏|浙江|安徽|福建|江西|山东|河南|湖北|湖南|广东|海南|四川|贵州|云南|陕西|甘肃|青海|台湾)省/u)
  // 姓名与简写地址之间必须有分隔符，避免把地址中的地名当作收件人。
  if (regionIndex < 0) {
    const before = withoutMobile.match(/^[\p{Script=Han}·]{1,12}(?:[\s,，;；。]+\d{3,10})?[\s,，;；。]+/u)
    if (before && cities.some(({ key }) => withoutMobile.startsWith(key, before[0].length))
      && !partialAddress(withoutMobile) && !omittedCity(withoutMobile)) {
      regionIndex = before[0].length
    }
  }
  const input = withoutMobile.slice(Math.max(0, regionIndex)).trim()
  const complete = customerOrderAddress(input)
  const delivery = complete.district ? complete : partialAddress(input)
  if (!delivery) {
    // 仅替换联系人，不返回空地址覆盖当前订单。地址片段不能当作姓名。
    const contact = withoutMobile.trim()
    if (!mobile || !/^\p{Script=Han}{1,5}$/u.test(contact)
      || /(?:省|市|区|县|镇|乡|村|街道?|路|巷|号|栋|室|小区|地址|电话|手机|收货人|收件人)$/u.test(contact)) return null
    return { receiver_name: contact, receiver_phone: mobile[1].replace(/[ -]/g, '') }
  }
  const prefix = withoutMobile.slice(0, Math.max(0, regionIndex)).replace(/^[\s,，;；。]+|[\s,，;；。]+$/gu, '')
  const fragment = !mobile && prefix.match(/(?:^|[\s,，])(\d{3,10})$/u)
  const name = tail ? tail[2] : fragment ? prefix.slice(0, fragment.index).trim() : prefix
  return {
    ...delivery,
    ...(/^[\p{Script=Han}·]{1,12}$/u.test(name) ? { receiver_name: name } : {}),
    ...(mobile ? { receiver_phone: mobile[1].replace(/[ -]/g, '') } : (tail || fragment) ? { receiver_phone: '' } : {}),
  }
}

// 只保存地址，收货人和手机号仍由联系人档案维护。
export function customerAddressToSave(input: ReturnType<typeof customerOrderAddress>) {
  const parts = [input.province, input.city, input.district, input.address].map(v => v.trim())
  if (parts.some(v => !v || /[*＊]/.test(v))) return ''
  const full = parts.join(' ／ ')
  if (parts[0] === parts[1] && /^(北京|天津|上海|重庆)市$/.test(parts[0])) parts.splice(1, 1)
  const text = parts.join(' ')
  const parsed = customerOrderAddress(text)
  return [parsed.province, parsed.city, parsed.district, parsed.address].join(' ／ ') === full ? text : full
}
