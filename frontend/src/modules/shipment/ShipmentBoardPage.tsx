/** 出货业绩（每日出货榜）：2026-12-09 主人拍板从台账页拆出独立菜单页，
    看业绩在这里、查单去出货台账，互不打扰。口径与看单交互保持原样。 */
import { useState } from 'react'
import { Link } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { Button, DatePicker, Spin, Table, Tag, Tooltip } from '@douyinfe/semi-ui'
import { IconInfoCircle } from '@douyinfe/semi-icons'

import { listShipments, shipmentDailyBoard, type BoardRow, type Shipment } from '../../shared/api/shipment'
import SectionCard from '../../shared/components/SectionCard'
import { formatMoney, toTwoDecimals } from '../../shared/components/money'
import { AMOUNT_LABEL, BOARD_GRID, ellipsisCell, numCell, numTitle } from './shipment-shared'
import './shipment-ledger.css'

export default function ShipmentBoardPage() {
  const [boardDate, setBoardDate] = useState<string>(() =>
    new Date(Date.now() + 8 * 3600_000 - 86400_000).toISOString().slice(0, 10))
  const boardQuery = useQuery({
    queryKey: ['shipment-board', boardDate],
    queryFn: () => shipmentDailyBoard(boardDate),
  })
  const [drillOwner, setDrillOwner] = useState<number | 'unattributed' | null>(null)
  const drillQuery = useQuery({
    queryKey: ['shipment-board-drill', boardDate, drillOwner],
    queryFn: () => listShipments({
      date_from: boardDate, date_to: boardDate, page: 1, page_size: 100,
      exclude_voided: true,
      sales_owner_id: typeof drillOwner === 'number' ? drillOwner : undefined,
      attribution: drillOwner === 'unattributed' ? 'unattributed' : undefined,
    }),
    enabled: drillOwner !== null,
  })

  return (
    <SectionCard
      title="出货业绩"
      extra={<Link to="/shipments"><Button size="small" theme="light" type="primary">去出货台账</Button></Link>}
    >
      <div className="shipment-ledger">
        <div className="filter-row">
          <DatePicker
            type="date" style={{ width: 160 }} value={boardDate}
            onChange={(_, ds) => { if (typeof ds === 'string' && ds) { setBoardDate(ds); setDrillOwner(null) } }}
          />
          <Tooltip content="口径 A：当天非作废出库单明细货值加总，只算金额已核；待核/异常/无张数单列、金额不进合计；无＝聚水潭源单未带金额（正常态，不是漏填、无需补价）；未归属桶排最后。">
            <IconInfoCircle style={{ color: 'var(--crm-text-3)', fontSize: 16 }} />
          </Tooltip>
          {boardQuery.data && (
            <span style={{ fontSize: 13, color: 'var(--crm-text-2)' }}>
              当日合计 <b style={{ color: 'var(--crm-text-1)', fontVariantNumeric: 'tabular-nums' }}>{formatMoney(toTwoDecimals(boardQuery.data.total_goods_amount), 'CNY')}</b> ／ {boardQuery.data.shipment_count} 张
            </span>
          )}
        </div>
        {boardQuery.isError ? (
          <Button onClick={() => void boardQuery.refetch()}>读取失败，点击重试</Button>
        ) : boardQuery.isLoading ? (
          <div role="status" style={{ padding: 24, textAlign: 'center' }}><Spin />正在汇总当日出货…</div>
        ) : (
          <Table<BoardRow>
            rowKey={(r) => (r ? (r.sales_owner_id === null ? 'unattributed' : String(r.sales_owner_id)) : '')}
            size="small" pagination={false} className="board-table"
            expandIcon={() => <span />}
            dataSource={boardQuery.data?.items ?? []}
            empty="当天没有非作废出库单"
            expandedRowKeys={drillOwner === null ? [] : [drillOwner === 'unattributed' ? 'unattributed' : String(drillOwner)]}
            onExpandedRowsChange={(keys) => {
              const first = (keys ?? [])[0]
              const k = typeof first === 'string' || typeof first === 'number' ? String(first) : undefined
              setDrillOwner(k === undefined ? null : k === 'unattributed' ? 'unattributed' : Number(k))
            }}
            expandedRowRender={() => (
              drillQuery.isLoading ? <div style={{ padding: 12 }}><Spin />正在读取当日单据…</div> : (
                <Table<Shipment>
                  rowKey="id" size="small" pagination={false} className="drill-table"
                  dataSource={drillQuery.data?.items ?? []}
                  empty="当天没有单据"
                  columns={[
                    { title: '出库单号', dataIndex: 'io_id', width: BOARD_GRID[0] },
                    { title: '客户', dataIndex: 'customer_name', width: BOARD_GRID[1], render: (v: string | null) => ellipsisCell(v || '—') },
                    { dataIndex: 'pay_amount', width: BOARD_GRID[2], align: 'right' as const, title: numTitle('应付金额'), render: (v: string | null) => numCell(formatMoney(toTwoDecimals(v), 'CNY')) },
                    { title: '金额关', dataIndex: 'amount_status', width: BOARD_GRID[3], render: (v: string) => { const m = AMOUNT_LABEL[v]; return m ? <Tag color={m.color} size="small">{m.text}</Tag> : v } },
                    { title: '订单', dataIndex: 'crm_order_no', width: BOARD_GRID[4], render: (v: string | null, rec: Shipment) => (v && rec.crm_order_id ? <Link to={`/orders/${rec.crm_order_id}`} title={v}>{ellipsisCell(v)}</Link> : '—') },
                  ]}
                />
              )
            )}
            columns={[
              { title: '业务员', dataIndex: 'sales_name', width: BOARD_GRID[0], render: (v: string | null, r: BoardRow) => (r.sales_owner_id === null ? <Tag color="orange" size="small">未归属</Tag> : (v || `#${r.sales_owner_id}`)) },
              { title: '出库张数', dataIndex: 'shipment_count', width: BOARD_GRID[1], align: 'right' as const, render: (v: number) => numCell(String(v)) },
              { dataIndex: 'goods_amount', width: BOARD_GRID[2], align: 'right' as const, title: numTitle('出货额（已核）'), render: (v: string) => numCell(formatMoney(toTwoDecimals(v), 'CNY')) },
              { title: '待核 / 异常 / 无', width: BOARD_GRID[3], render: (_: unknown, r: BoardRow) => (
                <span style={{ display: 'inline-flex', gap: 6 }}>
                  {r.pending_count > 0 && <Tag color="orange" size="small">待核 {r.pending_count}</Tag>}
                  {r.anomaly_count > 0 && <Tag color="red" size="small">异常 {r.anomaly_count}</Tag>}
                  {r.no_price_count > 0 && <Tag color="grey" size="small">无 {r.no_price_count}</Tag>}
                  {r.pending_count === 0 && r.anomaly_count === 0 && r.no_price_count === 0 && <span style={{ color: 'var(--crm-text-3)' }}>—</span>}
                </span>
              ) },
              { title: '', width: BOARD_GRID[4], render: (_: unknown, r: BoardRow) => (
                <Button size="small" theme="light" type="primary" onClick={(event) => {
                  // 阻断冒泡：看单/收起只走按钮自身逻辑，不触发任何行级点击行为
                  event.stopPropagation()
                  const key = r.sales_owner_id === null ? 'unattributed' : r.sales_owner_id
                  setDrillOwner(drillOwner === key ? null : key)
                }}>{drillOwner === (r.sales_owner_id === null ? 'unattributed' : r.sales_owner_id) ? '收起' : '看单'}</Button>
              ) },
            ]}
          />
        )}
      </div>
    </SectionCard>
  )
}