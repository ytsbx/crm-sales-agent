/** 出货台账 / 出货业绩两页共用的单元格与字典，避免两份拷贝各自漂移。 */
import type { ReactNode } from 'react'

/** 金额/张数单元格：右对齐＋等宽数字。全站表格默认居中且带 !important，
    故用块级 span 的内联对齐压过单元格继承，保证小数点纵向对齐。 */
export const numCell = (text: string): ReactNode => (
  <span style={{ display: 'block', textAlign: 'right', fontVariantNumeric: 'tabular-nums' }}>{text}</span>
)
export const numTitle = (text: string): ReactNode => (
  <span style={{ display: 'block', textAlign: 'right' }}>{text}</span>
)
/* 榜与看单子表共用同一套百分比列宽：两表容器同宽，列线逐条重合；
   不用像素宽＋横向滚动（窄屏会把操作列滚出屏外，父子表一滚就错开）。 */
export const BOARD_GRID = ['20%', '15%', '24%', '28%', '13%']
export const ellipsisCell = (text: string): ReactNode => (
  <span title={text} style={{ display: 'block', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{text}</span>
)

export const ATTR_LABEL: Record<string, { text: string; color: 'green' | 'blue' | 'orange' }> = {
  auto: { text: '自动归属', color: 'green' },
  claimed: { text: '人工认领', color: 'blue' },
  unattributed: { text: '未归属', color: 'orange' },
}
/* 「无」＝聚水潭源单未带金额（正常态，不是漏填、无需补价），2026-12-09 主人拍板。 */
export const AMOUNT_LABEL: Record<string, { text: string; color: 'green' | 'orange' | 'red' | 'grey' }> = {
  verified: { text: '金额已核', color: 'green' },
  pending: { text: '待核', color: 'orange' },
  anomaly: { text: '异常', color: 'red' },
  no_price: { text: '无', color: 'grey' },
}
export const STATUS_LABEL: Record<string, string> = {
  Confirmed: '已确认', WaitConfirm: '待确认', Delete: '已作废',
  Cancelled: '已取消', OuterConfirming: '外部确认中', Archive: '已归档',
}