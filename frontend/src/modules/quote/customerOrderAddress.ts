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
