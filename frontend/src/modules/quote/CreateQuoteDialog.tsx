import FactoryPriceSelect from './FactoryPriceSelect'
import { factoryPrices, type FactoryPrice } from '../../shared/api/inquiry'
import RecordSearchSelect from '../../shared/components/RecordSearchSelect'
import { listCustomInquiries, type CustomInquiryRow } from '../../shared/api/inquiry'
import './quote-new.css'
import QuoteItemPrices, { LinePreview } from './QuoteItemPrices'
import { useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { Button, Input, Modal, Select, Toast } from '@douyinfe/semi-ui'

import { getCustomer, listCustomers } from '../../shared/api/customer'
import { listSkusForPricing } from '../../shared/api/pricing'
import { ProductChoice } from '../../shared/components/ProductChoice'
import { quoteSkuLabel } from '../../shared/sku-label'
import { createQuote } from '../../shared/api/quote'
import { usePermissions } from '../../shared/hooks/permissions'
import { optionMatcher, optionsWithCodeOnDuplicate } from '../../shared/components/optionMatch'
import UserSearchSelect from '../../shared/components/UserSearchSelect'
const blankLine = () => ({ custom:false, prices:[] as FactoryPrice[], spec:'', inquiry:undefined as number|undefined, cost:'', sku: undefined as number | undefined, qty: '1', price: undefined as string | undefined })

type Props = {
  onClose: () => void
} & ({ fixedCustomer: {label:string; value:number}; customerFromLink?: never }
  | { fixedCustomer?: never; customerFromLink?: number })

export default function CreateQuoteDialog({ fixedCustomer, customerFromLink, onClose: closeCreate }: Props) {
  const distributionPricing = Boolean(fixedCustomer)
  const { can } = usePermissions()
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const [lines, setLines] = useState([blankLine()])
  const canViewCustomers = can('customer:view')
  const [selectedCustomer, setSelectedCustomer] = useState<{ label: string; value: number } | null>(null)
  const [quoteOwnerId, setQuoteOwnerId] = useState<number | undefined>(undefined)
  const [customerSearch, setCustomerSearch] = useState('')
  const [customerKeyword, setCustomerKeyword] = useState('')
  const [validUntil, setValidUntil] = useState('')
  useEffect(() => {
    const timer = setTimeout(() => setCustomerKeyword(customerSearch.trim()), 250)
    return () => clearTimeout(timer)
  }, [customerSearch])
  const customersQuery = useInfiniteQuery({
    queryKey: ['customers-for-quote', 'ordinary', customerKeyword],
    initialPageParam: 1,
    queryFn: ({ pageParam }) => listCustomers({
      is_distributor: false, keyword: customerKeyword, page: pageParam, page_size: 20,
    }),
    getNextPageParam: (last, pages) =>
      last.items.length > 0 && pages.length * 20 < last.total ? pages.length + 1 : undefined,
    enabled: !fixedCustomer && canViewCustomers,
  })
  const initialCustomerQuery = useQuery({
    queryKey: ['customer', customerFromLink],
    queryFn: () => getCustomer(customerFromLink!),
    enabled: Boolean(customerFromLink) && !fixedCustomer && canViewCustomers,
  })
  const initialCustomer = initialCustomerQuery.data
  const quoteCustomer = fixedCustomer ?? selectedCustomer ?? (initialCustomer?.channels?.ordinary ? { label: initialCustomer.name, value: initialCustomer.id } : null)

  const skus = useQuery({queryKey: ['skus-for-pricing'], queryFn: listSkusForPricing, enabled: can('quote:manage')})
  const options = (skus.data ?? []).map(sku => ({value: sku.id, label: <ProductChoice src={sku.source_image_url} references={sku.reference_images}>{quoteSkuLabel(sku)}</ProductChoice>}))
  const customerOptions = optionsWithCodeOnDuplicate(
    customersQuery.data?.pages.flatMap((result) => result.items) ?? [],
    (item) => item.name,
    (item) => item.id,
  )
  if (quoteCustomer && !customerOptions.some(({ value }) => value === quoteCustomer.value)) {
    customerOptions.push(quoteCustomer)
  }

  const createMutation = useMutation({
    mutationFn: (customerId: number) =>
      createQuote({
        customer_id: customerId,
        owner_id: quoteOwnerId,
        stock_lines: lines.map(line => line.custom
          ? {inquiry_id:line.inquiry!, quantity:line.qty.trim(), quoted_price:line.price!.trim(), unit_cost:line.cost.trim(), spec_snapshot:line.spec || undefined}
          : ({sku_id: line.sku!, quantity: line.qty.trim(), quoted_price: line.price?.trim() || undefined})),
        distribution_pricing: distributionPricing,
        valid_until: validUntil || undefined,
      }),
    onSuccess: (data) => {
      // 缺少已维护售价的需求行不会自动写入报价；服务端会在 warnings 中提示人工定价。
      Toast.success('报价已创建')
      for (const warning of data.warnings ?? []) {
        Toast.warning({ content: warning, duration: 6 })
      }
      // §8.14 复审：主数据未确认的提醒由后端放在**另一个字段** `master_warnings`
      // 里（内容形如「ZX-6040 的「规格、单位」主数据尚未确认」）。原来前端只读
      // `warnings`，这条提示等于没接上 —— 用户看不到缺什么，直到发送被拒。
      for (const warning of data.master_warnings ?? []) {
        Toast.warning({ content: warning, duration: 8 })
      }
      void queryClient.invalidateQueries({ queryKey: ['customer-quotes', fixedCustomer?.value ?? quoteCustomer?.value] })
      closeCreate()
      void queryClient.invalidateQueries({ queryKey: ['quotes'] })
      navigate(`/quotes/${data.quote_id}`)
    },
    onError: (error: Error) => {
      void queryClient.invalidateQueries({ queryKey: ['quotes'] })
      Toast.error(error.message)
    },
  })
  return (
      <Modal
        title={
          <div className="modal-head">
            <span className="modal-head-icon" aria-hidden>
              <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round">
                <path d="M6 3h9l4 4v14H6z" />
                <path d="M14 3v5h5" />
                <path d="M9 13h6M9 17h4" />
              </svg>
            </span>
            <div>
              {distributionPricing ? '新建分销报价' : '新建普通报价'}
              <div className="modal-subtitle">{distributionPricing ? '单价含基础运费，仅用于分销核价，不能从 CRM 下单' : '选客户和商品 → 创建报价 → 核对费用并确认报价'}</div>
            </div>
          </div>
        }
        width="min(860px, 96vw)"
        bodyStyle={{maxHeight:"70vh", overflowY:"auto"}}
        visible
        onCancel={() => { if (!createMutation.isPending) closeCreate() }}
        onOk={() => {
          if (createMutation.isPending) return
          if (!quoteCustomer) {
            Toast.warning('请选择客户')
            return
          }
          if (distributionPricing && lines.some(line => !(Number(line.price) > 0))) {
            Toast.warning('请逐款填写含基础运费的分销单价')
            return
          }
          if (lines.some(l => l.custom && (!l.inquiry || !l.cost.trim() || !(Number(l.cost)>0) || !(Number(l.price)>0)))) {
            Toast.warning('请选择已登记出厂价的定制需求和对应规格，并填写报价单价')
            return
          }
          if (lines.some(l => (!l.custom && !l.sku) || !(Number(l.qty) > 0) || (l.price?.trim() && !(Number(l.price) > 0)))) {
            Toast.warning('请选择商品，数量和已填写的单价须大于零')
            return
          }
          createMutation.mutate(quoteCustomer.value)
        }}
        confirmLoading={createMutation.isPending}
        okButtonProps={{ disabled: !canViewCustomers || !quoteCustomer }}
        okText="创建报价"
      >
        <div className="form-cards">
          <section className="form-card">
            <div className="form-card-grid is-single">
              <div className="full">
                <div className="form-field-label">客户</div>
                {fixedCustomer ? <strong>{fixedCustomer.label}</strong> : canViewCustomers ? <Select
          placeholder="按客户名称搜索"
          value={quoteCustomer?.value}
          onChange={(value) => {
            if (value !== quoteCustomer?.value) setLines(prev=>prev.map(l=>l.custom?{...blankLine(), custom:true}:l))
            setSelectedCustomer(customerOptions.find((option) => option.value === value) ?? null)
          }}
          optionList={customerOptions}
          filter
          remote
          onSearch={setCustomerSearch}
          loading={customersQuery.isFetching}
          outerBottomSlot={customersQuery.isError ? (
            <Button theme="borderless" onClick={() => {
              if (customersQuery.isFetchNextPageError) void customersQuery.fetchNextPage()
              else void customersQuery.refetch()
            }}>加载失败，点击重试</Button>
          ) : customersQuery.hasNextPage ? (
            <Button theme="borderless" loading={customersQuery.isFetchingNextPage} onClick={() => {
              if (!customersQuery.isFetching && customerSearch.trim() === customerKeyword) {
                void customersQuery.fetchNextPage()
              }
            }}>加载更多客户</Button>
          ) : undefined}
          style={{ width: '100%' }}
                /> : <p className="workflow-guide">当前账号没有查看客户的权限</p>}
              </div>
              <div className="full">
                <div className="form-field-label">负责人</div>
                <UserSearchSelect
                  queryScope="quote-owner"
                  enabled
                  placeholder="默认自己，可搜索同事"
                  value={quoteOwnerId}
                  onChange={(value) => setQuoteOwnerId(value)}
                  style={{ width: '100%' }}
                />
              </div>
              <label className="full">
                <div className="form-field-label">有效期至（选填）</div>
                <Input type="date" aria-label="报价有效期至" value={validUntil} onChange={setValidUntil} />
              </label>

            </div>
          </section>
          <section className="form-card">
            <div className="form-card-title">商品明细</div>
            <p className="workflow-guide">{distributionPricing ? '每款填一件代发的含运单价。偏远地区另收的运费不填在这里。' : '现货选商品后自动查价，定制选已审批的需求。报价单价是给客户的价格，运费另计。'}</p>
            {lines.map((line, i) => {
              const patch = (values: Partial<typeof line>) => setLines(prev => prev.map((item, n) => n === i ? {...item,...values} : item))
              return <div key={i} className="quote-new-item">
                {!distributionPricing && <div className="quote-row-mode">
                  <span>明细 {i+1}</span>
                  {['现货','定制'].map((name,n)=><button type="button" key={name} aria-pressed={line.custom===!!n}
                    onClick={()=>{if(line.custom!==!!n) patch({...blankLine(),qty:line.qty,custom:!!n})}}>{name}</button>)}
                </div>}
                <div className={line.custom ? "quote-new-line is-custom" : "quote-new-line is-stock"}>
                {line.custom ? <>
                  <div>定制需求
                    <RecordSearchSelect<CustomInquiryRow> key={quoteCustomer?.value}
                      scope={'quote-inquiry-'+quoteCustomer?.value} enabled={!!quoteCustomer} disabled={!quoteCustomer}
                      placeholder={quoteCustomer?'搜索已审批的需求标题或编号':'请先选择客户'}
                      value={line.inquiry} list={input=>listCustomInquiries({...input,customer_id:quoteCustomer!.value})}
                      labelOf={item=>(item.inquiry_no || item.id)+' · '+item.title}
                      accept={row=>row.oa_price_approved===true && !row.linked_quotes?.length && !row.is_superseded && row.status!=='archived'}
                      onChange={item=>{
                        const prices = factoryPrices(item)
                        const single = prices.length === 1 ? prices[0] : undefined
                        patch({inquiry:item?.id, prices, spec:single?.spec ?? '', cost:single?.price ?? '', price:undefined})
                      }}
                      style={{width:'100%'}}/>
                  </div>
                  <label>数量<Input value={line.qty} onChange={qty=>patch({qty})}/></label>
                  <label>报价单价（元）<Input value={line.price??''} onChange={price=>patch({price})}/></label>
                  <div>出厂单价（元/件）
                    <FactoryPriceSelect inquiryId={line.inquiry} prices={line.prices} cost={line.cost} spec={line.spec}
                      onChange={p=>patch({spec:p.spec,cost:p.price})}/>
                  </div>
                  <div className="quote-cost-guide">
                    {!line.inquiry ? '请先选择该客户已审批的定制需求。没有可选需求时，请先到「定制需求」完成询价审批。'
                      : line.prices.length ? (line.cost ? '已带入成本 ¥' + line.cost + ' / 件，不含税及运费。' : '请选择工厂报价，系统将带入对应成本。')
                      : '该需求尚未登记有效出厂价，请在「定制需求」登记后重新选择。'}
                  </div>
                  <LinePreview quantity={line.qty} price={line.price ?? ''} cost={can('price:manage') ? line.cost : undefined}/>
                </> : <>
                <div style={{minWidth:0}}>商品
                  <Select style={{width:'100%'}} aria-label={'商品'+(i+1)} placeholder="搜索商品名称或编码" filter={optionMatcher}
                    optionList={options} loading={skus.isFetching} value={line.sku} onChange={v => patch({sku:Number(v), price:undefined})}/>
                </div>
                <label style={{minWidth:0}}>数量<Input value={line.qty} onChange={qty => patch({qty})}/></label>
                <QuoteItemPrices preview distributionPricing={distributionPricing} sku={skus.data?.find(s => s.id === line.sku)} customerId={quoteCustomer?.value}
                  quantity={line.qty} value={line.price} onChange={price => patch({price})}/>
                </>}
                <Button className="quote-new-remove" type="danger" theme="borderless" disabled={lines.length === 1} onClick={() => setLines(lines.filter((_, n) => n !== i))}>移除</Button>
                </div>
              </div>
            })}
            {skus.isError && <Button onClick={() => void skus.refetch()}>商品加载失败，重试</Button>}
            <Button disabled={lines.length >= 100} onClick={() => setLines([...lines,blankLine()])}>＋ 添加商品</Button>
            <p className="quote-cost-guide">{distributionPricing
              ? '创建后核对含运单价并确认报价，客户接受后用于分销核价。'
              : '创建后核对运费和其他费用，再确认报价。如需审批，通过后再发给客户。客户接受后可下单。'}</p>
          </section>
        </div>
      </Modal>
  )
}
