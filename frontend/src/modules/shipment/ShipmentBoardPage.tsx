import { AppPagination, useRememberedPageSize } from '../../shared/components/AppPagination'
/** 出货业绩（每日出货榜）：2026-12-09 主人拍板从台账页拆出独立菜单页，
    看业绩在这里、查单去出货台账，互不打扰。
    2026-12-10 补完看单：点人名能看到「哪张单 / 发了什么 / 算了多少钱」三件事，
    明细按出库单分页，金额与榜单汇总一致。 */
import { useState } from 'react'
import { Link } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { Button, DatePicker, SideSheet, Spin, Table, Tag, Tooltip } from '@douyinfe/semi-ui'
import { IconInfoCircle } from '@douyinfe/semi-icons'

import {
  getShipment, shipmentDailyBoard, type BoardRow, type Shipment, type SupplyRow,
} from '../../shared/api/shipment'
import { api } from '../../shared/api/client'
import SectionCard from '../../shared/components/SectionCard'
import { formatMoney, toTwoDecimals } from '../../shared/components/money'
import { AMOUNT_LABEL, BOARD_GRID, STATUS_LABEL, ellipsisCell, numCell, numTitle } from './shipment-shared'
import './shipment-ledger.css'

const DRILL_PAGE_SIZE = 20

type ShipmentBoardDetail = Pick<Shipment,
  'id' | 'io_id' | 'amount_status' | 'items_brief' | 'o_id' | 'status'
> & { counted_amount: string | null }

export default function ShipmentBoardPage() {
  const yesterday = new Date(Date.now() + 8 * 3600_000 - 86400_000).toISOString().slice(0, 10)
  const [boardDate, setBoardDate] = useState(yesterday)
  const [drillOwner, setDrillOwner] = useState<string | null>(null)
  const [drillPage, setDrillPage] = useState(1)
  const [drillPageSize, setDrillPageSize] = useRememberedPageSize(DRILL_PAGE_SIZE)
  const [detailId, setDetailId] = useState<number | null>(null)

  const boardQuery = useQuery({
    queryKey: ['shipment-board', boardDate],
    queryFn: () => shipmentDailyBoard(boardDate),
  })
  const drillQuery = useQuery({
    queryKey: ['shipment-board-drill', boardDate, drillOwner, drillPage, drillPageSize],
    queryFn: () => api.get<{ items: ShipmentBoardDetail[]; total: number }>('/shipments/board-details', {
      day: boardDate, view: 'amount', entry: drillOwner ?? undefined, supply_only: false,
      page: drillPage, page_size: drillPageSize,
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
      title={boardDate === yesterday ? '昨日建单榜（出库单）' : boardDate + ' 建单榜（出库单）'}
      extra={<Link to="/orders"><Button size="small" theme="light" type="primary">去订单中心</Button></Link>}
    >
      {!!boardQuery.data?.missing_created_count && (
        <p role="alert" className="workflow-guide">统计不完整。可见范围内有 {boardQuery.data.missing_created_count} 张出库单缺建单日期，暂未计入任何日期。</p>
      )}
      <div className="shipment-ledger">
        <div className="filter-row">
          <span>建单日期</span>
          <DatePicker
            type="date" style={{ width: 160 }} value={boardDate}
            onChange={(_, ds) => { if (typeof ds === 'string' && ds) { setBoardDate(ds); openDrill(null) } }}
          />
          <span>含待出库，确认后不换日期</span>
          <Tooltip content="按出库单建单日期统计，含待出库，作废或取消后扣除。按聚水潭原单最终应付计入首张有效出库单，线下缺原单时取出库单应付。已确认退货及仅退款扣回原销售日。">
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
          <div role="status" style={{ padding: 24, textAlign: 'center' }}><Spin />正在汇总当日建单数据…</div>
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
              drillQuery.isError ? (
                <Button onClick={() => void drillQuery.refetch()}>读取失败，点击重试</Button>
              ) : drillQuery.isLoading && !drillQuery.data ? <div style={{ padding: 12 }}><Spin />正在读取当日单据…</div> : (
                <>
                  <Table<ShipmentBoardDetail>
                    rowKey="id" size="small" pagination={false} className="drill-table"
                    dataSource={drillQuery.data?.items ?? []}
                    empty="当天没有单据"
                    columns={[
                      {
                        title: '出库单号', dataIndex: 'io_id', width: BOARD_GRID[0],
                        render: (v: number, r: ShipmentBoardDetail) => (
                          <span className="drill-link" onClick={() => setDetailId(r.id)} title="点开看这单的完整明细">{v}</span>
                        ),
                      },
                      {
                        title: '核价状态', dataIndex: 'amount_status', width: BOARD_GRID[1],
                        render: (v: string) => { const m = AMOUNT_LABEL[v]; return m ? <Tag color={m.color} size="small">{m.text}</Tag> : v },
                      },
                      {
                        title: numTitle('净业绩'), dataIndex: 'counted_amount', width: BOARD_GRID[2],
                        align: 'right' as const,
                        render: (v: string | null) => numCell(v == null ? '—' : formatMoney(toTwoDecimals(v), 'CNY')),
                      },
                      {
                        title: '单内商品', dataIndex: 'items_brief', width: BOARD_GRID[3],
                        render: (v: string | null, r: ShipmentBoardDetail) => (v ? (
                          <span className="drill-items" onClick={() => setDetailId(r.id)} title={v}>
                            <span className="drill-items-text">{v}</span>
                          </span>
                        ) : '—'),
                      },
                      {
                        title: '聚水潭订单', dataIndex: 'o_id', width: BOARD_GRID[4],
                        render: (v: number | null, r: ShipmentBoardDetail) => !v ? '—' : r.status === 'Confirmed'
                          ? <Link to={`/orders/jst/${v}`} title={String(v)}>{ellipsisCell(String(v))}</Link>
                          : ellipsisCell(String(v)),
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
              { title: '建单张数', dataIndex: 'shipment_count', width: BOARD_GRID[1], align: 'right' as const, render: (v: number) => numCell(String(v)) },
              { dataIndex: 'goods_amount', width: BOARD_GRID[2], align: 'right' as const, title: numTitle('净业绩'), render: (v: string) => numCell(formatMoney(toTwoDecimals(v), 'CNY')) },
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
                  title: '建单张数', dataIndex: 'shipment_count', width: BOARD_GRID[1],
                  align: 'right' as const, render: (v: number) => numCell(String(v)),
                },
                {
                  dataIndex: 'goods_amount', width: BOARD_GRID[2], align: 'right' as const,
                  title: numTitle('净业绩'),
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
              <div>建单日期：{detail.source_created_at ? detail.source_created_at.slice(0, 10) : '—'}</div>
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
              共 {detail.items_count ?? 0} 项 / {detail.qty_total ?? '—'} 件；货值为商品明细合计，净业绩已扣除确认的退货及仅退款。
            </div>
          </div>
        ) : <Button onClick={() => void detailQuery.refetch()}>读取失败，点击重试</Button>}
      </SideSheet>
    </SectionCard>
  )
}
