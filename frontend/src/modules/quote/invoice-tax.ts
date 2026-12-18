export function invoiceTaxRateError(rate: string): string | undefined {
  if (!rate.trim()) return '请填写税点'
  if (/^-?\d+(?:\.\d+)?$/.test(rate) && (Number(rate) < 0 || Number(rate) > 100)) {
    return '税点须在 0 至 100 之间'
  }
  if (/^\d+\.\d{3,}$/.test(rate)) return '税点最多保留两位小数'
  if (!/^\d+(?:\.\d{1,2})?$/.test(rate)) return '请输入数字，例如 8 或 8.5'
}

export function previewInvoiceTax(goods: string, rate: string, included = false): string | undefined {
  if (!/^\d+(?:\.\d{1,2})?$/.test(goods) || invoiceTaxRateError(rate)) return undefined
  const scale=(s:string)=>{const [a,b='']=s.split('.');return BigInt(a)*100n+BigInt(b.padEnd(2,'0'))}
  const points = scale(rate)
  const divisor = included ? 10000n + points : 10000n
  const cents = (scale(goods) * points + divisor / 2n) / divisor
  return `${cents/100n}.${String(cents%100n).padStart(2,'0')}`
}
