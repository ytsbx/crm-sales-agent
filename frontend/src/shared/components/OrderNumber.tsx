import { IconCopy } from '@douyinfe/semi-icons'
import { Toast } from '@douyinfe/semi-ui'
import { Link } from 'react-router-dom'
import type { MouseEvent } from 'react'
import './order-number.css'

type Props = { id: string; linked?: boolean; prefix?: string; cancelled?: boolean }

export function OrderNumber({ id, linked, prefix = '', cancelled }: Props) {
  async function copy(event: MouseEvent<HTMLButtonElement>) {
    event.stopPropagation()
    const number = String(id)
    try {
      await navigator.clipboard.writeText(number)
      Toast.success('单号已复制')
    } catch {
      window.prompt('请手动复制单号', number)
    }
  }

  return <span className="crm-order-number">
    {linked
      ? <Link to={`/orders/jst/${id}`} aria-label={`查看${cancelled ? '已取消' : '聚水潭'}订单 ${id}`}>{prefix}{id}</Link>
      : <span>{prefix}{id}</span>}
    <button type="button" title="复制单号" aria-label={`复制单号 ${id}`} onClick={copy}>
      <IconCopy size="small" aria-hidden="true" />
    </button>
  </span>
}
