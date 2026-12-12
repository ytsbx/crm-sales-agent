export type FreightMode = 'single' | 'carton' | 'manual'

export function freightQuantityPlan(mode: FreightMode, quantity: string, cartonQty: string, unit = '件'): {
  full: number; tail: number; totalPackages: number; summary: string; error?: string
} {
  const empty = { full: 0, tail: 0, totalPackages: 0, summary: '' }
  const number = Number(quantity)
  if (!/^\d+(?:\.0{1,3})?$/.test(quantity) || number < 1 || number > 100000) return { ...empty, error: '数量请填写1至100000的整数。' }
  if (mode === 'manual') return { full: number, tail: 0, totalPackages: number, summary: `${number} 包相同包装` }
  if (!['件','个','套','只','箱','组','把','张','桶','台','袋','支','双','包'].includes(unit)) {
    return { ...empty, error: `商品按${unit}计量，请使用「按包手填」并填写实际包数。` }
  }
  if (mode === 'single') return { full: number, tail: 0, totalPackages: number, summary: `${number} ${unit}，每${unit}单独1包，共${number}包` }
  const perBox = Number(cartonQty)
  if (!/^\d+(?:\.0{1,3})?$/.test(cartonQty) || perBox < 1 || perBox > 100000) return { ...empty, error: '请补填每箱装数，填写1至100000的整数。' }
  const full = Math.floor(number / perBox)
  const tail = number % perBox
  return { full, tail, totalPackages: full + (tail ? 1 : 0),
    summary: `${number} ${unit} = ${full} 整箱 × ${perBox} ${unit}${tail ? ` ＋ 1尾箱 × ${tail} ${unit}` : ''}` }
}
