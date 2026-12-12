import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import ExpressFreightPanel from '../../modules/logistics/ExpressFreightPanel'
import '../../index.css'
createRoot(document.getElementById('root')!).render(<QueryClientProvider client={new QueryClient({defaultOptions:{queries:{retry:false}}})}><main style={{padding:24,maxWidth:1440,margin:'auto'}}><h2 style={{fontSize:22,margin:'4px 0 8px'}}>物流试算</h2><p style={{fontSize:13,color:'#7b8798',marginBottom:24}}>按实际外包装比较快递参考价，最终以承运商账单为准</p><ExpressFreightPanel/></main></QueryClientProvider>)
