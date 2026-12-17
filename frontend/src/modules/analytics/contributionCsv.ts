import type { ContributionDetail, ContributionDetailItem } from '../../shared/api/analytics'

export const detailFields = [
  ['created', '建单时间'], ['io_id', '出库单号'], ['order_id', '聚水潭订单号'],
  ['sales', '销售金额'], ['refund', '确认退款'], ['net_sales', '销售净额'],
  ['cost', '商品净成本'], ['freight', '账单运费'], ['gross', '毛利'],
] as const satisfies readonly (readonly [keyof ContributionDetailItem, string])[]

function cell(value: string, money = false) {
  if (money && /^-?\d+(?:\.\d+)?$/.test(value)) return value
  const text = value.replace(/[\x00-\x1f]/g, ' ').replace(/"/g, '""')
  return '"' + (/^\s*[=+@\-＝＋＠－]/.test(text) ? "'" : '') + text + '"'
}

export function contributionCsv({ customer, items }: ContributionDetail) {
  const titles = ['客户编号', '客户名称', ...detailFields.map(([, title]) => title)]
  const rows = items.map(item => [
    cell(String(customer.id)), cell(customer.name),
    ...detailFields.map(([field], i) => cell(String(item[field] ?? (i < 3 ? '—' : '待核实')), i >= 3)),
  ].join(','))
  return '\uFEFF' + [titles.join(','), ...rows].join('\r\n')
}

export function downloadContribution(data: ContributionDetail) {
  const url = URL.createObjectURL(new Blob([contributionCsv(data)], { type: 'text/csv;charset=utf-8' }))
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = ['客户贡献', data.customer.id, data.period.date_from, data.period.date_to].join('_') + '.csv'
  anchor.click()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}
