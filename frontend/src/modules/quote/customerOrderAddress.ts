// Only split explicit administrative names. Preserve the original text on ambiguity.
export function customerOrderAddress(value?: string | null) {
  const address = value?.trim() ?? ''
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

export function pastedOrderAddress(value: string) {
  const text = value.replace(/[：:]/gu, ' ').replace(/\s+/gu, ' ').trim()
  const mobile = /(?<!\d)(?:\+86[ -]?)?(1[3-9]\d{9})(?!\d)/u.exec(text)
  const cleaned = text.replace(/(?:收货人|收件人|联系人|手机号码|联系电话|手机号|手机|所在地区|收货地址|详细地址|地址)\s+/gu, ' ')
  const withoutMobile = mobile ? cleaned.replace(mobile[0], ' ') : cleaned
  const regionIndex = withoutMobile.search(/北京市|上海市|天津市|重庆市|内蒙古自治区|广西壮族自治区|西藏自治区|宁夏回族自治区|新疆维吾尔自治区|(?:河北|山西|辽宁|吉林|黑龙江|江苏|浙江|安徽|福建|江西|山东|河南|湖北|湖南|广东|海南|四川|贵州|云南|陕西|甘肃|青海|台湾)省/u)
  if (regionIndex < 0) return null
  const delivery = customerOrderAddress(withoutMobile.slice(regionIndex))
  if (!delivery.district || !delivery.address) return null
  const name = withoutMobile.slice(0, regionIndex).replace(/^[\s,，;；]+|[\s,，;；]+$/gu, '')
  return {
    ...delivery,
    ...(/^[\p{Script=Han}·]{2,12}$/u.test(name) ? { receiver_name: name } : {}),
    ...(mobile ? { receiver_phone: mobile[1] } : {}),
  }
}
