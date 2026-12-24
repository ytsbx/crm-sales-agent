import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Button, Modal, Toast } from '@douyinfe/semi-ui'
import { Link } from 'react-router-dom'
import { api } from '../../shared/api/client'
import { usePermissions } from '../../shared/hooks/permissions'
import { formatMoney } from '../../shared/components/money'
import SectionCard from '../../shared/components/SectionCard'
import { IconComment, IconLink } from '@douyinfe/semi-icons'

interface Candidate {
  quote_id: number
  quote_no: string
  version_id: number
  version_no: number
  amount: string
  prices_match: boolean
  special: boolean
  discount_alert?: string | null
  discount_review?: boolean
  lower_prices?: string[]
  comparable: boolean
  already_used: boolean
  accepted_later: boolean
  goods_match: boolean
  amount_match: boolean
}
interface Match { missing_items?: boolean; notice?: string; linked: Candidate | null; candidates: Candidate[] }

export default function JstQuoteLink({ root }: { root: string }) {
  const { can } = usePermissions()
  const client = useQueryClient()
  const path = `/orders/jst/${root}/quote-link`
  const key = ['jst-quote-link', root]
  const query = useQuery({ queryKey: key, queryFn: () => api.get<Match>(path), enabled: can('quote:view') })
  const confirm = useMutation({
    mutationFn: (id: number) => api.post<Match>(`${path}/${id}`, {}),
    onSuccess: result => {
      client.setQueryData(key, result)
      void client.invalidateQueries({ queryKey: ['purchase-signals'] })
      void client.invalidateQueries({ queryKey: ['quote-jst-orders'] })
      void client.invalidateQueries({ queryKey: ['quotes'] })
      void client.invalidateQueries({ queryKey: ['quote-version'] })
      void client.invalidateQueries({ queryKey: ['jst-orders'] })
      void client.invalidateQueries({ queryKey: ['jst-receivables'] })
      Toast.success('已关联成交版本')
    },
    onError: () => {
      Toast.error('关联失败，请刷新后核对订单和报价版本')
      void query.refetch()
    },
  })
  if (!can('quote:view')) return null
  if (query.isError) return <Button onClick={() => void query.refetch()}>重新读取成交报价</Button>
  if (!query.data) return null
  const { linked, candidates } = query.data
  if (query.data.notice) return <p className="jst-orders-muted">{query.data.notice}</p>
  if (!linked && !candidates.length) return <p className="jst-orders-muted">当前没有可查看的成交报价</p>
  return <SectionCard title={
    <span className="ds-head">
      <span className={`ds-icon ${linked ? 'tone-purple' : 'tone-orange'}`}>{linked ? <IconComment size="small" /> : <IconLink size="small" />}</span>
      <span className="ds-head-title">{linked ? '成交报价' : '待确认报价'}</span>
    </span>
  }>
    {query.data.missing_items && <p className="jst-orders-muted">聚水潭原订单缺少商品明细，暂时无法核对报价</p>}
    {(linked ? [linked] : candidates).map(item => {
      const title = `${item.quote_no} · V${item.version_no}`
      return <div key={item.version_id} style={{display:'flex', alignItems:'center', gap:16, flexWrap:'wrap', padding:'6px 0'}}>
        <Link to={`/quotes/${item.quote_id}?version=${item.version_id}`}>{title}</Link>
        <strong>{formatMoney(Number(item.amount), 'CNY')}</strong>
        <span>{item.goods_match ? '商品和数量一致' : '需核对商品和数量'}</span>
        {!linked && item.already_used && <strong style={{color:'var(--semi-color-warning)'}}>已成交，仅供查阅</strong>}
        {!linked && item.accepted_later && <span>报价确认晚于下单</span>}
        {item.special && <span>含套装拆行或赠品</span>}
        <span>{item.prices_match ? '单价一致' : '单价待核对'}</span>
        <span>{item.amount_match ? '应付一致' : '需核对应付'}</span>
        {(!item.already_used || linked) && (item.discount_alert || item.discount_review) &&
          <strong style={{color:'var(--semi-color-warning)'}}>{item.discount_alert || '优惠归属或金额待核对'}</strong>}
        {(!item.already_used || linked) && item.lower_prices?.map(line =>
          <strong key={line} style={{color:'var(--semi-color-danger)'}}>成交单价低于报价 · {line}</strong>)}
        {!linked && !item.already_used && item.comparable && !item.lower_prices?.length &&
          !item.discount_alert && !item.discount_review && can('order:manage') && <Button size="small" disabled={confirm.isPending}
          onClick={() => Modal.confirm({
            title: `将订单 ${root} 关联到 ${title}？`,
            content: '确认后，所有出库批次共用这版报价。不会修改聚水潭订单或应收金额',
            okText: '确认关联', cancelText: '取消', onOk: () => confirm.mutateAsync(item.version_id).then(() => undefined),
          })}>关联这版</Button>}
      </div>
    })}
  </SectionCard>
}
