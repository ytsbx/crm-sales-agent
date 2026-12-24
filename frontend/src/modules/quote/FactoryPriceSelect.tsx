import { useQuery } from '@tanstack/react-query'
import { Input, Select } from '@douyinfe/semi-ui'
import { factoryPrices, listCustomInquiries, type FactoryPrice } from '../../shared/api/inquiry'

export default function FactoryPriceSelect({prices, inquiryId, cost, spec, onChange}: {
  prices?: FactoryPrice[]; inquiryId?: number; cost: string; spec?: string; onChange: (value: FactoryPrice) => void
}) {
  const lookup = useQuery({
    queryKey: ['custom-inquiries', 'quote', inquiryId],
    queryFn: () => listCustomInquiries({inquiry_id: inquiryId}),
    enabled: !!inquiryId && !prices,
  })
  const choices = prices ?? factoryPrices(lookup.data?.items.find(item => item.id === inquiryId))
  if (!prices && inquiryId && !lookup.data) return <Input readOnly value={lookup.isError ? '工厂报价读取失败' : '正在读取…'}/>
  if (!choices.length) return <Input readOnly placeholder={inquiryId ? '请先在定制需求登记出厂价' : '选择定制需求后带入'}/>
  const label = (p: FactoryPrice) => (p.spec ? p.spec + ' · ' : '') + '¥' + p.price
  if (choices.length === 1 && Number(cost) === Number(choices[0].price)) return <div title={choices[0].note || label(choices[0])}><Input readOnly value={label(choices[0])}/></div>
  return <Select style={{width:'100%'}} aria-label="选择工厂报价" placeholder="选择规格与单价"
    value={choices.some(p => p.spec === spec && Number(p.price) === Number(cost)) ? spec : undefined} optionList={choices.map(p=>({value:p.spec,label:label(p)}))}
    onChange={v=>{const p = choices.find(item=>item.spec===v); if(p) onChange(p)}}/>
}
