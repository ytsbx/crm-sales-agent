// 单价四位、数量三位。整行金额只在最后按分四舍五入。
function scaled(raw: string, scale: number) {
  const match = /^\+?(\d*)(?:\.(\d*))?$/.exec(raw.trim())
  if (!match || !/\d/.test(raw)) return null
  const whole = match[1].replace(/^0+/, '')
  const fraction = (match[2] || '').replace(/0+$/, '')
  if (whole.length > 16 - scale || fraction.length > scale) return null
  return BigInt(whole + fraction.padEnd(scale, '0'))
}

function fixed(value: bigint, digits: number) {
  const text = (value < 0n ? -value : value).toString().padStart(digits + 1, '0')
  return (value < 0n ? '-' : '') + text.slice(0, -digits) + '.' + text.slice(-digits)
}

export function previewLine(quantity: string, price: string, cost?: string) {
  const qty = scaled(quantity, 3)
  const unit = scaled(price, 4)
  if (!qty || !unit) return null
  const amount = fixed((qty * unit + 50000n) / 100000n, 2)
  const base = scaled(cost ?? '', 4)
  if (base == null) return {amount}
  const gain = unit - base
  const rate = ((gain < 0n ? -gain : gain) * 10000n + unit / 2n) / unit
  return {amount, gain: fixed(gain, 4).replace(/(\.\d\d)0+$/, '$1').replace(/(\.\d{3})0$/, '$1'),
    rate: fixed(gain < 0n ? -rate : rate, 2), loss: gain < 0n}
}
