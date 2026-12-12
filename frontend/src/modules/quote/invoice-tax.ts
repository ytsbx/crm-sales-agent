export function previewInvoiceTax(goods: string, rate: string): string | undefined {
  if (!/^\d+(?:\.\d{1,2})?$/.test(goods) || !/^\d+(?:\.\d{1,2})?$/.test(rate) || Number(rate)>100) return undefined
  const scale=(s:string)=>{const [a,b='']=s.split('.');return BigInt(a)*100n+BigInt(b.padEnd(2,'0'))}
  const cents=(scale(goods)*scale(rate)+5000n)/10000n
  return `${cents/100n}.${String(cents%100n).padStart(2,'0')}`
}
