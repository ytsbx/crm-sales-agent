import areas from 'china-division/dist/pca.json' with { type: 'json' }
import routes from '../../../../backend/app/modules/pricing/freight_destinations.json' with { type: 'json' }

export type FreightPlace = { province: string; city: string; district: string }
const divisions: Record<string, Record<string, string[]>> = areas
const empty = { province: '', city: '', district: '' }
const entries = Object.entries(routes).flatMap(([province, cities]) => {
  const full = Object.keys(divisions).find(p => p.startsWith(province)) ?? province
  const groups = divisions[full] ?? {}
  return cities.map(city => {
    const direct = full === city + '市'
    const name = Object.keys(groups).find(k => k === city || k === city + '市')
    const districts = direct ? Object.values(groups).flat() : name ? groups[name] : []
    const county = Object.entries(groups).find(([k]) => k.endsWith('直辖县级行政区划'))?.[1]
    const cityName = direct ? full : name ?? county?.find(k => k === city || k === city + '市' || k === city + '县') ?? city
    return { province, full, city, cityName, direct, districts: districts.filter(d => d !== '市辖区') }
  })
})

export function freightDistricts(province: string, city: string) {
  return entries.find(r => r.province === province && r.city === city)?.districts ?? []
}

// Prefer complete administrative names. A short county name must resolve to a single route.
function matchPlace(text: string): FreightPlace | undefined {
  const region = entries.find(r => text.startsWith(r.full) || text.startsWith(r.province))
  let rest = region ? text.slice(text.startsWith(region.full) ? region.full.length : region.province.length) : text
  const scope = region ? entries.filter(e => e.province === region.province) : entries
  const exactCounties = scope.filter(e => e.districts.some(d => rest.startsWith(d)))
  const route = (exactCounties.length === 1 ? exactCounties[0] : undefined) ?? scope.find(e => (region && e.direct) || rest.startsWith(e.cityName)) ??
    scope.find(e => rest.startsWith(e.city) && (!/^[县区旗路街]/u.test(rest.slice(e.city.length)) || e.districts.some(d => rest.startsWith(e.city + d))))
  if (route) {
    const prefix = [route.cityName, route.city].find(k => rest.startsWith(k))
    if (prefix && !route.districts.some(d => rest.startsWith(d))) {
      const keepSuffix = route.districts.some(d => rest.startsWith(route.city + d))
      rest = rest.slice(keepSuffix ? route.city.length : prefix.length)
    }
  }
  const choices = route ? [route] : scope
  const hits = []
  for (const r of choices) {
    for (const district of r.districts) {
      const short = district.replace(/[区市县旗]$/u, '')
      if (rest.startsWith(district) || (short.length >= 2 && rest.startsWith(short))) {
        hits.push({ province: r.province, city: r.city, district, exact: rest.startsWith(district) })
      }
    }
  }
  const matches = hits.some(h => h.exact) ? hits.filter(h => h.exact) : hits
  if (matches.length === 1) {
    const { province, city, district } = matches[0]
    return { province, city, district }
  }
  if (route) return { province: route.province, city: route.city, district: '' }
  if (region) return { ...empty, province: region.province }
}

export function parseFreightAddress(raw: string): FreightPlace {
  const parts = raw.normalize('NFKC').replace(/(?:收货地址|收件地址|所在地区|详细地址|地址|收件人|收货人|联系人|电话|手机号码|手机号)[:\s]*/gu, ' ')
    .split(/[\s,;。:、/|\d\-]+/u).filter(Boolean)
  const explicit = parts.findIndex(part => entries.some(e => part.startsWith(e.full)))
  if (explicit > 0) return matchPlace(parts.slice(explicit).join('')) ?? empty
  // Do not treat street names later in an address as a second destination.
  for (let i = 0; i < Math.min(parts.length, 3); i++) {
    const result = matchPlace(parts.slice(i).join(''))
    if (result) return result
  }
  return empty
}
