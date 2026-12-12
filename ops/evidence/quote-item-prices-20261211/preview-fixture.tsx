import { useState } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { Button, Input, Modal, Select } from '@douyinfe/semi-ui'
import QuoteItemPrices from '../../modules/quote/QuoteItemPrices'
import { quoteSkuLabel } from '../../shared/sku-label'
import { api } from '../../shared/api/client'
import { type PricingSkuOption } from '../../shared/api/pricing'
import '../../index.css'

const image = 'data:image/svg+xml,' + encodeURIComponent('<svg xmlns="http://www.w3.org/2000/svg" width="160" height="160" viewBox="0 0 160 160"><rect width="160" height="160" fill="#f5f7fa"/><path d="M30 55L80 30l50 25v55l-50 25-50-25z" fill="#d8e7f5" stroke="#426b91" stroke-width="3"/><path d="M30 55l50 25 50-25M80 80v55" fill="none" stroke="#426b91" stroke-width="3"/></svg>')
const skus: PricingSkuOption[] = [
  { id: 1, name: '加厚中空板周转箱 47cm', sku_code: 'DZB22724SK-B', product_name: '系列重复名称', specification: '47cm 重复规格', source_image_url: image },
  { id: 2, name: '防静电收纳箱', sku_code: 'BOX-002' },
  { id: 3, name: '待维护商品', sku_code: 'BOX-003' },
  { id: 4, name: '读取失败商品', sku_code: 'BOX-004' },
]
const calls: unknown[] = []
Object.assign(window, { priceCheckCalls: calls })
api.get = async (url: string, params?: unknown) => {
  calls.push({ url, params })
  const id = Number(url.match(/skus\/(\d+)/)?.[1] || (params as {sku_id?: number})?.sku_id)
  await new Promise((resolve) => setTimeout(resolve, id === 1 ? 400 : 30))
  if (id === 4) throw new Error('隔离模拟错误')
  if (url.endsWith('business-prices')) return {
    factory_price: id === 3 ? null : 58.1234,
    suggested_retail_price: id === 3 ? null : 100,
    factory_price_currency: 'CNY', suggested_retail_price_currency: 'CNY',
  } as never
  const quantity = Number((params as { quantity: string }).quantity)
  return { status: id === 3 ? 'pending' : 'ok', currency: 'CNY',
    source: id === 1 ? 'customer_specific' : 'general',
    unit_price: id === 3 ? null : id === 1 ? (quantity >= 10 ? 85.1234 : 90.1234) : 100,
    unit_price_exact: id === 3 ? null : id === 1 ? (quantity >= 10 ? '85.1234' : '90.1234') : '100.0000',
  } as never
}
function Check() {
  const [id, setId] = useState(1)
  const [quantity, setQuantity] = useState('1')
  const [price, setPrice] = useState<string | undefined>(undefined)
  const sku = skus.find((item) => item.id === id)
  return <Modal title="添加报价明细" visible width={Math.min(900, innerWidth - 24)} okText="保存明细" onCancel={() => {}} onOk={() => {}}>
    <div className="qie">
      <div className="qie-note"><span className="qie-note-icon">i</span><p>选商品后可查看图片和三种参考价，报价可修改；定制件需要填写成本和报价。</p></div>
      <div className="qie-list"><div className="qie-row">
        <div className="qie-row-head"><div className="qie-row-title"><span className="qie-row-index">01</span><span className="qie-mode-pill">现货</span></div><Button theme="borderless" type="danger" size="small">删除</Button></div>
        <div className="qie-grid">
          <div className="qie-field"><span className="qie-field-label">录入方式</span><Select value="sku" optionList={[{value:'sku',label:'现货 SKU'}]} /></div>
          <div className="qie-field qie-field-product"><span className="qie-field-label">现货 SKU</span><Select value={id} onChange={(v) => { setId(Number(v)); setPrice(undefined) }} optionList={skus.map(s => ({value:s.id,label:quoteSkuLabel(s)}))} /></div>
          <div className="qie-field qie-field-qty"><span className="qie-field-label">数量</span><Input aria-label="数量" value={quantity} onChange={setQuantity}/></div>
          <QuoteItemPrices sku={sku} customerId={7} quantity={quantity} value={price} onChange={setPrice}/>
          <div className="qie-field qie-field-remark"><span className="qie-field-label">备注</span><Input placeholder="可选，例如交期、包装要求" /></div>
        </div>
      </div></div>
      <div className="qie-add"><Button theme="borderless" className="qie-add-button">+ 添加一行</Button><span className="qie-add-hint">价格单位：人民币元</span></div>
      {!location.search && <div style={{fontSize:11,color:'#8b93a1'}}>隔离验收：<button onClick={()=>{setPrice(undefined);setId(1)}}>专属价商品</button><button onClick={()=>{setPrice(undefined);setId(2)}}>普通商品</button><button onClick={()=>{setPrice(undefined);setId(3)}}>缺价商品</button><button onClick={()=>{setPrice(undefined);setId(4)}}>错误商品</button><button onClick={()=>{setPrice('88.8888')}}>历史报价</button></div>}
    </div>
  </Modal>
}
createRoot(document.getElementById('root')!).render(<QueryClientProvider client={new QueryClient({ defaultOptions:{queries:{retry:false}} })}><Check/></QueryClientProvider>)
