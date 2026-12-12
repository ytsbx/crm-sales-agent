import { useState } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { Button } from '@douyinfe/semi-ui'
import QuoteInvoiceEditor from '../../modules/quote/QuoteInvoiceEditor'
import type { QuoteVersion } from '../../shared/api/quote'
import { api } from '../../shared/api/client'
import '../../index.css'
const calls:unknown[]=[]
Object.assign(window,{invoiceCheckCalls:calls})
api.put=async (url,payload)=>{calls.push({url,payload});return {} as never}
function Check(){
 const [open,setOpen]=useState(true),[saved,setSaved]=useState(false)
 const version={id:7,invoice_type:'special',invoice_tax_rate:'8'} as QuoteVersion
 return <main style={{padding:32}}><h2>报价开票税费</h2><p>产品不含税货款 ¥1,000.00</p><Button onClick={()=>{setOpen(true);setSaved(false)}}>开票与税费</Button>{saved&&<p>开票设置已保存</p>}
 {open&&<QuoteInvoiceEditor version={version} goods="1000.00" hasManualTax={new URLSearchParams(location.search).has('legacy')} onClose={()=>setOpen(false)} onSaved={()=>{setSaved(true);setOpen(false)}}/>}</main>
}
createRoot(document.getElementById('root')!).render(<QueryClientProvider client={new QueryClient()}><Check/></QueryClientProvider>)
