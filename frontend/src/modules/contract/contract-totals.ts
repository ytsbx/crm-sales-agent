import { previewInvoiceTax } from '../quote/invoice-tax'

// 与服务端一致：先把每行货款到分，再合计并计算税费。
export function contractTotals(items:{单价:string;数量:string}[],rate:string) {
  const scaled=(text:string,digits:number)=>{
    if(!new RegExp(`^\\d+(?:\\.\\d{0,${digits}})?$`).test(text))return 0n
    const [a,b='']=text.split('.')
    return BigInt(a)*10n**BigInt(digits)+BigInt(b.padEnd(digits,'0'))
  }
  const money=(cents:bigint)=>`${cents/100n}.${String(cents%100n).padStart(2,'0')}`
  const subtotalCents=items.reduce((sum,row)=>sum+(scaled(row.单价,4)*scaled(row.数量,3)+50000n)/100000n,0n)
  const subtotal=money(subtotalCents)
  const tax=previewInvoiceTax(subtotal,rate)||'0.00'
  return {subtotal,tax,total:money(subtotalCents+scaled(tax,2)),qty:items.reduce((sum,row)=>sum+Number(row.数量||0),0)}
}
