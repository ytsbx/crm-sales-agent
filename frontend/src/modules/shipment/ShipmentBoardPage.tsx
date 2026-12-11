import { AppPagination, useRememberedPageSize } from '../../shared/components/AppPagination'
/** 出货业绩（每日出货榜）：2026-12-09 主人拍板从台账页拆出独立菜单页，
    看业绩在这里、查单去出货台账，互不打扰。
    2026-12-10 补完看单：点人名能看到「哪张单 / 发了什么 / 算了多少钱」三件事，
    明细不再截断（分页 20 张），货值与榜同口径（明细货值），应付另列。 */
import { useState } from 'react'
import { Link } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { Button, DatePicker, SideSheet, Spin, Table, Tag, Tooltip } from '@douyinfe/semi-ui'
import { IconInfoCircle } from '@douyinfe/semi-icons'

import {
  getShipment, listShipments, shipmentDailyBoard, type BoardRow, type Shipment, type SupplyRow,
} from '../../shared/api/shipment'
import SectionCard from '../../shared/components/SectionCard'
import { formatMoney, toTwoDecimals } from '../../shared/components/money'
import { AMOUNT_LABEL, BOARD_GRID, STATUS_LABEL, ellipsisCell, numCell, numTitle } from './shipment-shared'
import './shipment-ledger.css'

const DRILL_PAGE_SIZE = 20

/** 明细全文（tooltip 用）：一件一行，「名称 ×数量」。 */
function itemsText(record: Shipment): string {
  const items = record.items ?? []
  if (items.length === 0) return '没有明细'
  return items.map((i) => `${i.name || i.sku_id || '未命名'} ×${i.qty ?? '?'}`).join('\n')
}

export default function ShipmentBoardPage() {
  const [boardDate, setBoardDate] = useState<string>(() =>
    new Date(Date.now() + 8 * 3600_000 - 86400_000).toISOString().slice(0, 10))
  const [drillOwner, setDrillOwner] = useState<string | null>(null)
  const [drillPage, setDrillPage] = useState(1)
  const [drillPageSize, setDrillPageSize] = useRememberedPageSize(DRILL_PAGE_SIZE)
  const [detailId, setDetailId] = useState<number | null>(null)

  const boardQuery = useQuery({
    queryKey: ['shipment-board', boardDate],
    queryFn: () => shipmentDailyBoard(boardDate),
  })
  const drillQuery = useQuery({
    queryKey: ['shipment-board-drill', boardDate, drillOwner, drillPage],
    queryFn: () => listShipments({
      date_from: boardDate, date_to: boardDate, page: drillPage, page_size: drillPageSize,
      exclude_voided: true,
      /* 个人榜口径已排除供销单，看单必须同口径，否则张数对不上 */
      supply_only: false,
      // 桶编码：u:<用户id> / n:<聚水潭名字> / unassigned（2026-12-11）
      sales_owner_id: drillOwner?.startsWith('u:') ? Number(drillOwner.slice(2)) : undefined,
      sales_staff_name: drillOwner?.startsWith('n:') ? drillOwner.slice(2) : undefined,
      /* 名字桶和未归属桶都要求 CRM 没挂人；未归属桶还要求聚水潭名字为空 */
      owner_none: drillOwner !== null && !drillOwner.startsWith('u:') ? true : undefined,
      staff_blank: drillOwner === 'unassigned' ? true : undefined,
    }),
    enabled: drillOwner !== null,
  })
  const detailQuery = useQuery({
    queryKey: ['shipment-detail', detailId],
    queryFn: () => getShipment(detailId as number),
    enabled: detailId != null,
  })

  /* 换人或换日期都回第一页，免得停在上一个人的第 3 页看到空表 */
  const openDrill = (owner: string | null) => {
    setDrillOwner(owner)
    setDrillPage(1)
  }

  const detail = detailQuery.data

  return (
    <SectionCard
      title="出货业绩"
      extra={<Link to="/orders"><Button size="small" theme="light" type="primary">去订单中心</Button></Link>}
    >
      <div className="shipment-ledger">
        <div className="filter-row">
          <DatePicker
            type="date" style={{ width: 160 }} value={boardDate}
            onChange={(_, ds) => { if (typeof ds === 'string' && ds) { setBoardDate(ds); openDrill(null) } }}
          />
          <Tooltip content="口径 A：当天非作废出库单明细货值加总，只算金额已核；待核/异常/无张数单列、金额不进合计；无＝聚水潭源单未带金额（正常态，不是漏填、无需补价）；未归属桶排最后。供销单＝电商渠道供货，单独成栏统计，仍算在对应业务员头上。">
            <IconInfoCircle style={{ color: 'var(--crm-text-3)', fontSize: 16 }} />
          </Tooltip>
          {boardQuery.data && (
            <span style={{ fontSize: 13, color: 'var(--crm-text-2)' }}>
              线下合计 <b style={{ color: 'var(--crm-text-1)', fontVariantNumeric: 'tabular-nums' }}>{formatMoney(toTwoDecimals(boardQuery.data.total_goods_amount), 'CNY')}</b> ／ {boardQuery.data.shipment_count} 张
              {boardQuery.data.supply && (
                <>
                  <span style={{ margin: '0 6px', color: 'var(--crm-text-3)' }}>·</span>
                  供销渠道 <b style={{ color: 'var(--crm-text-1)', fontVariantNumeric: 'tabular-nums' }}>{formatMoney(toTwoDecimals(boardQuery.data.supply.total_goods_amount), 'CNY')}</b> ／ {boardQuery.data.supply.shipment_count} 张
                </>
              )}
            </span>
          )}
        </div>
        {boardQuery.isError ? (
          <Button onClick={() => void boardQuery.refetch()}>读取失败，点击重试</Button>
        ) : boardQuery.isLoading ? (
          <div role="status" style={{ padding: 24, textAlign: 'center' }}><Spin />正在汇总当日出货…</div>
        ) : (
          <Table<BoardRow>
            rowKey={(r) => (r ? r.owner_key : '')}
            size="small" pagination={false} className="board-table"
            expandIcon={() => <span />}
            dataSource={boardQuery.data?.items ?? []}
            empty="当天没有非作废出库单"
            expandedRowKeys={drillOwner === null ? [] : [drillOwner]}
            onExpandedRowsChange={(keys) => {
              const first = (keys ?? [])[0]
              const k = typeof first === 'string' || typeof first === 'number' ? String(first) : null
              openDrill(k)
            }}
            expandedRowRender={() => (
              drillQuery.isLoading && !drillQuery.data ? <div style={{ padding: 12 }}><Spin />正在读取当日单据…</div> : (
                <>
                  <Table<Shipment>
                    rowKey="id" size="small" pagination={false} className="drill-table"
                    dataSource={drillQuery.data?.items ?? []}
                    empty="当天没有单据"
                    columns={[
                      {
                        title: '出库单号', dataIndex: 'io_id', width: BOARD_GRID[0],
                        render: (v: number, r: Shipment) => (
                          <span className="drill-link" onClick={() => setDetailId(r.id)} title="点开看这单的完整明细">{v}</span>
                        ),
                      },
                      {
                        title: '金额关', dataIndex: 'amount_status', width: BOARD_GRID[1],
                        render: (v: string) => { const m = AMOUNT_LABEL[v]; return m ? <Tag color={m.color} size="small">{m.text}</Tag> : v },
                      },
                      {
                        title: numTitle('货值（计入榜）'), width: BOARD_GRID[2], align: 'right' as const,
                        render: (_: unknown, r: Shipment) => {
                          const counted = r.amount_status === 'verified'
                          return (
                            <span style={{ display: 'block', textAlign: 'right' }}>
                              <span style={{
                                fontVariantNumeric: 'tabular-nums',
                                color: counted ? 'var(--crm-text-1)' : 'var(--crm-text-3)',
                              }}>
                                {r.goods_amount ? formatMoney(toTwoDecimals(r.goods_amount), 'CNY') : '—'}
                              </span>
                              <span className="num-sub">
                                {r.pay_amount
                                  ? `${counted ? '' : '未计入 · '}应付 ${formatMoney(toTwoDecimals(r.pay_amount), 'CNY')}`
                                  : (counted ? '' : '未计入')}
                              </span>
                            </span>
                          )
                        },
                      },
                      {
                        title: '发了什么', dataIndex: 'items_brief', width: BOARD_GRID[3],
                        render: (v: string | null, r: Shipment) => (v ? (
                          <Tooltip content={<span style={{ whiteSpace: 'pre', lineHeight: 1.7 }}>{itemsText(r)}</span>}>
                            <span className="drill-items" onClick={() => setDetailId(r.id)}>
                              {/* 两行截断：一屏能读全第一件货和「等N项」，完整清单在 tooltip 和点开的抽屉里 */}
                              <span className="drill-items-text">{v}</span>
                            </span>
                          </Tooltip>
                        ) : <span style={{ color: 'var(--crm-text-3)' }}>—</span>),
                      },
                      {
                        title: '订单', dataIndex: 'crm_order_no', width: BOARD_GRID[4],
                        render: (v: string | null, r: Shipment) => (v && r.crm_order_id
                          ? <Link to={`/orders/${r.crm_order_id}`} title={v}>{ellipsisCell(v)}</Link>
                          : '—'),
                      },
                    ]}
                  />
                  <div className="drill-foot">
                    <span className="drill-foot-hint">
                      共 {drillQuery.data?.total ?? 0} 张（已排除作废）
                    </span>
                    {(drillQuery.data?.total ?? 0) > 0 && (
                      <AppPagination page={drillPage} pageSize={drillPageSize}
                        total={drillQuery.data?.total ?? 0} onPageChange={setDrillPage}
                        onPageSizeChange={(size) => { setDrillPageSize(size); setDrillPage(1) }} />
                    )}
                  </div>
                </>
              )
            )}
            columns={[
              { title: '业务员', dataIndex: 'sales_name', width: BOARD_GRID[0], render: (v: string | null, r: BoardRow) => (r.owner_key === 'unassigned' ? <Tag color="orange" size="small">未归属</Tag> : (v || `#${r.sales_owner_id}`)) },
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
                  const key = r.owner_key
                  openDrill(drillOwner === key ? null : key)
                }}>{drillOwner === r.owner_key ? '收起' : '看单'}</Button>
              ) },
            ]}
          />
        )}
        {(boardQuery.data?.supply?.items.length ?? 0) > 0 && (
          <div className="board-supply">
            <div className="board-supply-head">
              <strong>供销渠道</strong>
              <span className="num-sub">
                分销商在淘宝 / 抖音 / 拼多多等店卖货、向我们要的单；单独成栏，仍算在对应业务员头上
              </span>
            </div>
            <Table<SupplyRow>
              rowKey={(r) => (r ? r.owner_key : '')}
              size="small" pagination={false} className="board-table"
              dataSource={boardQuery.data?.supply?.items ?? []}
              empty="当天没有供销单"
              columns={[
                {
                  title: '业务员', dataIndex: 'sales_name', width: BOARD_GRID[0],
                  render: (v: string | null, r: SupplyRow) => (r.owner_key === 'unassigned'
                    ? <Tag color="orange" size="small">未归属</Tag>
                    : (v || `#${r.sales_owner_id}`)),
                },
                {
                  title: '出库张数', dataIndex: 'shipment_count', width: BOARD_GRID[1],
                  align: 'right' as const, render: (v: number) => numCell(String(v)),
                },
                {
                  dataIndex: 'goods_amount', width: BOARD_GRID[2], align: 'right' as const,
                  title: numTitle('出货额（已核）'),
                  render: (v: string) => numCell(formatMoney(toTwoDecimals(v), 'CNY')),
                },
                {
                  title: '待核 / 异常 / 无', width: BOARD_GRID[3],
                  render: (_: unknown, r: SupplyRow) => (
                    <span style={{ display: 'inline-flex', gap: 6 }}>
                      {r.pending_count > 0 && <Tag color="orange" size="small">待核 {r.pending_count}</Tag>}
                      {r.anomaly_count > 0 && <Tag color="red" size="small">异常 {r.anomaly_count}</Tag>}
                      {r.no_price_count > 0 && <Tag color="grey" size="small">无 {r.no_price_count}</Tag>}
                      {r.pending_count === 0 && r.anomaly_count === 0 && r.no_price_count === 0
                        && <span style={{ color: 'var(--crm-text-3)' }}>—</span>}
                    </span>
                  ),
                },
                { title: '', width: BOARD_GRID[4], render: () => null },
              ]}
            />
          </div>
        )}
      </div>

      <SideSheet
        title={`出库单 ${detail?.io_id ?? ''}`}
        visible={detailId != null}
        placement="right" footer={null}
        /* 宽度跟随窗口：桌面 680，手机/窄窗留 24px 边，明细表不横向滚 */
        width={Math.min(680, (typeof window === 'undefined' ? 1280 : window.innerWidth) - 24)}
        onCancel={() => setDetailId(null)}
      >
        {detailQuery.isLoading ? <Spin /> : detail ? (
          <div style={{ display: 'grid', gap: 12 }}>
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(2, 1fr)', gap: 8, fontSize: 13 }}>
              <div>出库日期：{detail.io_date ? detail.io_date.slice(0, 10) : '—'}</div>
              <div>单据状态：{STATUS_LABEL[detail.status] ?? detail.status}</div>
              <div>业务员：{detail.sales_name || detail.sales_staff_name || '未归属'}</div>
              <div>录单人：{detail.creator_name || '—'}</div>
              <div>客户：{detail.customer_name || '未归属'}</div>
              <div>金额关：{AMOUNT_LABEL[detail.amount_status]?.text ?? detail.amount_status}</div>
              <div>明细货值：{detail.goods_amount ? formatMoney(toTwoDecimals(detail.goods_amount), 'CNY') : '—'}</div>
              <div>应付：{detail.pay_amount ? formatMoney(toTwoDecimals(detail.pay_amount), 'CNY') : '—'}</div>
            </div>
            <Table
              rowKey="ioi_id" size="small" pagination={false} className="shipment-detail-items"
              dataSource={detail.items ?? []}
              columns={[
                { title: 'SKU', dataIndex: 'sku_id', width: 112 },
                { title: '名称', dataIndex: 'name' },
                { title: '数量', dataIndex: 'qty', width: 56, align: 'right' as const },
                { title: '单价', dataIndex: 'sale_price', width: 60, align: 'right' as const },
                { title: '金额', dataIndex: 'sale_amount', width: 76, align: 'right' as const },
              ]}
            />
            <div className="num-sub" style={{ textAlign: 'left' }}>
              共 {detail.items_count ?? 0} 项 / {detail.qty_total ?? '—'} 件；货值＝明细金额合计，与榜上口径一致；应付是单上金额，两者本来不同。
            </div>
          </div>
        ) : <Button onClick={() => void detailQuery.refetch()}>读取失败，点击重试</Button>}
      </SideSheet>
    </SectionCard>
  )
}
