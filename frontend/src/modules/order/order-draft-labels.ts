import type { OrderDraft } from '../../shared/api/order'

export function orderDraftSourceLabel(source: OrderDraft['source_context'] | null | undefined): string {
  if (!source?.no) return '无来源单据'
  return source.version ? `${source.no} V${source.version}` : source.no
}
