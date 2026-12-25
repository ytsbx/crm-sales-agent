import { useEffect, useMemo, useState } from 'react'
import { Banner, Button, Input, Modal, Popconfirm, TextArea, Toast } from '@douyinfe/semi-ui'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from 'react-router-dom'

import {
  approveMesPlan,
  getMesPlanDetail,
  pushMesOrder,
  rejectMesPlan,
  saveMesPlan,
  submitMesPlan,
  type MesPlanDetail as MesPlanDetailData,
  type MesShareLineInput,
  type MesQueueStatus,
} from '../../shared/api/mes'
import StatusDot from '../../shared/components/StatusDot'
import type { TagTone } from '../../shared/types'

const STATUS_TONE: Record<MesQueueStatus, TagTone> = {
  pending: 'amber',
  submitted: 'blue',
  approved: 'cyan',
  pushed: 'green',
  not_required: 'grey',
}

const JST_STATUS: Record<string, string> = {
  WaitPay: '待付款',
  WaitConfirm: '待确认',
  WaitFConfirm: '待财务确认',
  Confirmed: '已确认',
  WaitSend: '待发货',
  WaitOuterSent: '外仓待发',
  Cancelled: '已取消',
  SentCancelled: '发货后取消',
  Delete: '已作废',
  Split: '已拆单',
  Merged: '已合单',
}

const EVENT_LABEL: Record<string, string> = {
  mes_allocation_saved: '保存份额',
  mes_allocation_submitted: '提交审批',
  mes_allocation_rejected: '退回修改',
  mes_allocation_approved: '审批通过',
  mes_push_order: '推送 MES',
}

interface EditRow {
  quote_item_id: number
  line_no: number
  sku_code: string
  sku_name: string
  unit: string
  effective_qty: string
  quoted_price: string
  remark: string
  external: string
  factory: string
  stock: string
}

const SCALE = 10000

/** 把输入的十进制数量转成 1/10000 的整数，避免 JS 浮点误差。 */
function parseUnits(raw: string): number | null {
  const text = raw.trim()
  if (!text) return 0
  if (!/^\d+(?:\.\d{0,4})?$/.test(text)) return null
  const [whole, frac = ''] = text.split('.')
  const result = Number(whole) * SCALE + Number((frac + '0000').slice(0, 4))
  return Number.isSafeInteger(result) ? result : null
}

function formatUnits(units: number): string {
  const sign = units < 0 ? '-' : ''
  const abs = Math.abs(units)
  return `${sign}${Math.floor(abs / SCALE)}.${String(abs % SCALE).padStart(4, '0')}`
}

function compactQty(value: string): string {
  const units = parseUnits(value)
  if (units == null) return value
  if (units % SCALE === 0) return String(units / SCALE)
  return formatUnits(units).replace(/0+$/, '').replace(/\.$/, '')
}

function rowsFromDetail(detail: MesPlanDetailData): EditRow[] {
  return detail.lines.map((line) => ({
    quote_item_id: line.quote_item_id,
    line_no: line.line_no,
    sku_code: line.sku_code,
    sku_name: line.sku_name,
    unit: line.unit,
    effective_qty: line.effective_qty,
    quoted_price: line.quoted_price,
    remark: line.remark,
    external: compactQty(line.external_qty),
    factory: compactQty(line.factory_qty),
    stock: compactQty(line.factory_stock_qty),
  }))
}

function rowMath(row: EditRow) {
  const effective = parseUnits(row.effective_qty)
  const external = parseUnits(row.external)
  const factory = parseUnits(row.factory)
  const stock = parseUnits(row.stock)
  if (effective == null || external == null || factory == null || stock == null) {
    return { effective, external, factory, stock, unassigned: null, production: null, error: '请输入 0 以上的数字（最多 4 位小数）' }
  }
  const unassigned = effective - external - factory
  const production = factory - stock
  let error = ''
  if (unassigned < 0) error = '外仓 + 工厂不能超过有效应交量'
  else if (production < 0) error = '工厂现货不能超过工厂份额'
  return { effective, external, factory, stock, unassigned, production, error }
}

function errorText(error: unknown): string {
  return error instanceof Error ? error.message : '操作未完成'
}

interface Props {
  jstOrderId: number
}

export default function MesPlanDetail({ jstOrderId }: Props) {
  const queryClient = useQueryClient()
  const detail = useQuery({
    queryKey: ['mes-plan', jstOrderId],
    queryFn: () => getMesPlanDetail(jstOrderId),
    retry: false,
    refetchOnWindowFocus: false,
  })
  const [rows, setRows] = useState<EditRow[]>([])
  const [promisedDate, setPromisedDate] = useState('')
  const [busy, setBusy] = useState<string | null>(null)
  const [rejectVisible, setRejectVisible] = useState(false)
  const [rejectRemark, setRejectRemark] = useState('')

  useEffect(() => {
    if (!detail.data) return
    setRows(rowsFromDetail(detail.data))
    setPromisedDate(detail.data.plan?.promised_date ?? '')
  }, [detail.data])

  const mathRows = useMemo(() => rows.map((row) => ({ row, ...rowMath(row) })), [rows])
  const totals = useMemo(() => {
    const sum = (pick: (item: ReturnType<typeof rowMath>) => number | null) =>
      mathRows.every((item) => pick(item) != null)
        ? mathRows.reduce((acc, item) => acc + (pick(item) ?? 0), 0)
        : null
    return {
      effective: sum((item) => item.effective),
      external: sum((item) => item.external),
      factory: sum((item) => item.factory),
      unassigned: sum((item) => item.unassigned),
      stock: sum((item) => item.stock),
      production: sum((item) => item.production),
    }
  }, [mathRows])
  const formErrors = mathRows.map((item) => item.error).filter(Boolean)
  const hasUnassigned = totals.unassigned != null && totals.unassigned > 0

  async function refresh() {
    await queryClient.invalidateQueries({ queryKey: ['mes-plan', jstOrderId] })
    await queryClient.invalidateQueries({ queryKey: ['mes-queue'] })
  }

  function buildPayloadLines(): MesShareLineInput[] | null {
    const result: MesShareLineInput[] = []
    for (const item of mathRows) {
      if (item.error || item.effective == null || item.external == null || item.factory == null
        || item.stock == null || item.unassigned == null || item.production == null) {
        Toast.warning(item.error || `第 ${item.row.line_no} 行份额格式不正确`)
        return null
      }
      result.push({
        quote_item_id: item.row.quote_item_id,
        external_qty: formatUnits(item.external),
        factory_qty: formatUnits(item.factory),
        unassigned_qty: formatUnits(item.unassigned),
        factory_stock_qty: formatUnits(item.stock),
        factory_production_qty: formatUnits(item.production),
      })
    }
    return result
  }

  async function run(key: string, action: () => Promise<void>) {
    setBusy(key)
    try {
      await action()
    } catch (error) {
      Toast.error({ content: errorText(error), duration: 5 })
    } finally {
      setBusy(null)
    }
  }

  async function saveDraft(showToast = true): Promise<boolean> {
    const lines = buildPayloadLines()
    if (!lines) return false
    await saveMesPlan(jstOrderId, { promised_date: promisedDate || null, lines })
    await refresh()
    if (showToast) Toast.success('份额草稿已保存')
    return true
  }

  function handleSave() {
    void run('save', async () => { await saveDraft() })
  }

  function handleSubmit() {
    if (!promisedDate) {
      Toast.warning('请先填写整单交期')
      return
    }
    if (formErrors.length > 0) {
      Toast.warning(formErrors[0])
      return
    }
    if (hasUnassigned) {
      Toast.warning('还有待分配量，需全部分配为外仓或工厂后才能提交审批')
      return
    }
    void run('submit', async () => {
      const saved = await saveDraft(false)
      if (!saved) return
      await submitMesPlan(jstOrderId)
      await refresh()
      Toast.success('份额已提交主管审批')
    })
  }

  function handleApprove() {
    void run('approve', async () => {
      const result = await approveMesPlan(jstOrderId)
      await refresh()
      if (result.push_error) {
        Toast.warning({ content: `审批已通过，但推送未完成：${result.push_error}`, duration: 6 })
      } else if (result.detail.plan?.status === 'not_required') {
        Toast.success('审批通过：全部为外仓，无工厂份额，不推送 MES')
      } else if (result.push?.pushed) {
        Toast.success(`审批通过并已推送 MES${result.push.mes_order_id ? `（${result.push.mes_order_id}）` : ''}`)
      } else {
        Toast.success('审批通过')
      }
    })
  }

  function handleReject() {
    const remark = rejectRemark.trim()
    if (!remark) {
      Toast.warning('请填写退回原因')
      return
    }
    void run('reject', async () => {
      await rejectMesPlan(jstOrderId, remark)
      setRejectVisible(false)
      setRejectRemark('')
      await refresh()
      Toast.success('已退回，业务员可重新修改份额')
    })
  }

  function handlePush() {
    void run('push', async () => {
      const result = await pushMesOrder(jstOrderId)
      await refresh()
      Toast.success(result.message || '已推送 MES')
    })
  }

  function updateRow(index: number, field: 'external' | 'factory' | 'stock', value: string) {
    setRows((current) => current.map((row, i) => i === index ? { ...row, [field]: value } : row))
  }

  function fillAll(mode: 'factory' | 'external' | 'unassigned') {
    setRows((current) => current.map((row) => {
      const effective = parseUnits(row.effective_qty) ?? 0
      if (mode === 'factory') {
        return { ...row, external: '0', factory: compactQty(formatUnits(effective)), stock: '0' }
      }
      if (mode === 'external') {
        return { ...row, external: compactQty(formatUnits(effective)), factory: '0', stock: '0' }
      }
      return { ...row, external: '0', factory: '0', stock: '0' }
    }))
  }

  if (detail.isLoading) {
    return <p className="mes-muted" role="status">正在加载待确认份额…</p>
  }
  if (detail.isError || !detail.data) {
    return <Banner type="danger" description={detail.error instanceof Error ? detail.error.message : '加载失败'} />
  }
  const data = detail.data
  const order = data.order
  const plan = data.plan
  const permissions = data.permissions
  const editable = permissions.can_edit
  const status: MesQueueStatus = plan?.status ?? 'pending'
  const canSubmitNow = editable && !formErrors.length && !hasUnassigned && Boolean(promisedDate)
  const showStatusHint = plan?.decision_remark && status === 'pending'
  const lastPush = plan?.last_push

  return (
    <div className="mes-detail">
      {!data.eligible && (
        <Banner
          type="warning"
          fullMode={false}
          closeIcon={null}
          description={data.blocked_reason || '当前订单状态不允许推送 MES，以下内容仅供核对'}
        />
      )}
      {showStatusHint && (
        <Banner type="warning" fullMode={false} closeIcon={null}
          description={`上次退回原因：${plan.decision_remark}`} />
      )}

      <div className="mes-detail-head">
        <div className="mes-detail-customer">
          <strong>{order.customer_name || '未命名客户'}</strong>
          <span>{order.order_no}{order.quote_no ? ` · 报价 ${order.quote_no}` : ''}{order.version_no ? ` 第 ${order.version_no} 版` : ''}</span>
        </div>
        <div className="mes-detail-status">
          <StatusDot label={plan?.status_label ?? '待确认'} tone={STATUS_TONE[status]} bold />
          {order.jst_status && <StatusDot label={JST_STATUS[order.jst_status] ?? order.jst_status} tone="grey" />}
        </div>
      </div>

      <div className="mes-meta-grid">
        <div><span>接收厂</span><strong>{data.receiving_factory}</strong></div>
        <div><span>聚水潭下单时间</span><strong>{order.ordered_at ? order.ordered_at.slice(0, 16).replace('T', ' ') : '—'}</strong></div>
        <div className="mes-meta-date">
          <span>整单交期</span>
          {editable ? (
            <Input
              type="date"
              aria-label="整单交期"
              value={promisedDate}
              onChange={(value) => setPromisedDate(value)}
              style={{ width: 170 }}
            />
          ) : <strong>{promisedDate || '未填写'}</strong>}
          {order.delivery_terms && <small className="mes-muted">报价条款：{order.delivery_terms}</small>}
        </div>
        <div><span>报价入口</span>{order.quote_id ? (
          <Link to={`/quotes/${order.quote_id}`} className="mes-quote-link">查看原报价</Link>
        ) : <strong>—</strong>}</div>
        {plan?.submitted_at && (
          <div><span>提交审批</span><strong>{plan.submitted_by_name || `用户 ${plan.submitted_by ?? ''}`} · {plan.submitted_at.slice(0, 16).replace('T', ' ')}</strong></div>
        )}
        {plan?.approved_at && (
          <div><span>审批通过</span><strong>{plan.approved_by_name || `用户 ${plan.approved_by ?? ''}`} · {plan.approved_at.slice(0, 16).replace('T', ' ')}</strong></div>
        )}
        {plan?.pushed_at && (
          <div>
            <span>推送 MES</span>
            <strong>
              {plan.pushed_at.slice(0, 16).replace('T', ' ')}
              {lastPush?.state ? ` · ${lastPush.state}` : ''}
              {lastPush?.mes_order_id ? ` · MES 单号 ${lastPush.mes_order_id}` : ''}
              {lastPush?.document_no ? ` · 单号 ${lastPush.document_no}` : ''}
            </strong>
          </div>
        )}
      </div>

      {status === 'approved' && lastPush && (lastPush.status === 'unknown' || lastPush.status === 'failed' || lastPush.status === 'skipped') && (
        <Banner
          type="warning"
          fullMode={false}
          closeIcon={null}
          description={(
            <span>
              审批已通过，但上次推送未完成{lastPush.message ? `：${lastPush.message}` : ''}。可点击下方「重新推送 MES」按原审批报文重试
            </span>
          )}
        />
      )}
      {status === 'not_required' && (
        <Banner type="info" fullMode={false} closeIcon={null}
          description="审批通过：全部为外仓或无需生产，没有工厂份额，不会推送 MES" />
      )}

      <div className="mes-summary-grid">
        <div><span>有效应交</span><strong>{totals.effective == null ? '—' : formatUnits(totals.effective)}</strong></div>
        <div><span>外仓</span><strong>{totals.external == null ? '—' : formatUnits(totals.external)}</strong></div>
        <div><span>工厂份额</span><strong>{totals.factory == null ? '—' : formatUnits(totals.factory)}</strong></div>
        <div className={hasUnassigned ? 'mes-summary-alert' : undefined}>
          <span>待分配</span>
          <strong>{totals.unassigned == null ? '—' : formatUnits(totals.unassigned)}</strong>
        </div>
        <div><span>工厂现货</span><strong>{totals.stock == null ? '—' : formatUnits(totals.stock)}</strong></div>
        <div><span>需生产</span><strong>{totals.production == null ? '—' : formatUnits(totals.production)}</strong></div>
      </div>

      {editable && (
        <div className="mes-quick-actions">
          <span>快捷填充：</span>
          <Button size="small" theme="borderless" onClick={() => fillAll('factory')}>整单归工厂</Button>
          <Button size="small" theme="borderless" onClick={() => fillAll('external')}>整单归外仓</Button>
          <Button size="small" theme="borderless" onClick={() => fillAll('unassigned')}>全部退回待分配</Button>
        </div>
      )}

      <div className="mes-lines-scroll">
        <table className="mes-lines-table">
          <thead>
            <tr>
              <th>原行 / 产品</th>
              <th>有效应交</th>
              <th>外仓</th>
              <th>工厂份额</th>
              <th>待分配</th>
              <th>工厂现货</th>
              <th>需生产</th>
              <th>含税单价</th>
            </tr>
          </thead>
          <tbody>
            {mathRows.map((item, index) => {
              const { row } = item
              return (
                <tr key={row.quote_item_id}>
                  <td className="mes-line-product">
                    <strong>{row.sku_name || row.sku_code || `第 ${row.line_no} 行`}</strong>
                    <span>{row.sku_code || '缺编码'}{row.unit ? ` · ${row.unit}` : ' · 缺单位'}{row.remark ? ` · ${row.remark}` : ''}</span>
                  </td>
                  <td className="mes-num">{row.effective_qty}</td>
                  <td>
                    <Input
                      aria-label={`第 ${row.line_no} 行外仓数量`}
                      value={row.external}
                      disabled={!editable}
                      onChange={(value) => updateRow(index, 'external', value)}
                      style={{ width: 86 }}
                    />
                  </td>
                  <td>
                    <Input
                      aria-label={`第 ${row.line_no} 行工厂份额`}
                      value={row.factory}
                      disabled={!editable}
                      onChange={(value) => updateRow(index, 'factory', value)}
                      style={{ width: 86 }}
                    />
                  </td>
                  <td className={item.unassigned != null && item.unassigned > 0 ? 'mes-num mes-text-warn' : 'mes-num'}>
                    {item.unassigned == null ? '—' : formatUnits(item.unassigned)}
                  </td>
                  <td>
                    <Input
                      aria-label={`第 ${row.line_no} 行工厂现货`}
                      value={row.stock}
                      disabled={!editable}
                      onChange={(value) => updateRow(index, 'stock', value)}
                      style={{ width: 86 }}
                    />
                  </td>
                  <td className={item.production != null && item.production < 0 ? 'mes-num mes-text-danger' : 'mes-num'}>
                    {item.production == null ? '—' : formatUnits(item.production)}
                  </td>
                  <td className="mes-num">{row.quoted_price}</td>
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>
      {formErrors.length > 0 && (
        <p className="mes-form-error" role="alert">{formErrors[0]}</p>
      )}
      {!formErrors.length && hasUnassigned && (
        <p className="mes-form-hint">待分配量不投产；提交审批前需全部分配为外仓或工厂份额</p>
      )}

      {plan?.status === 'submitted' && !permissions.can_approve && permissions.approver_denied_reason && (
        <p className="mes-form-hint">{permissions.approver_denied_reason}</p>
      )}

      <div className="mes-detail-actions">
        {editable && (
          <Button loading={busy === 'save'} disabled={Boolean(busy)} onClick={handleSave}>保存草稿</Button>
        )}
        {editable && (
          <Popconfirm
            title="提交后份额与交期将锁定，等待销售主管审批，确认提交？"
            onConfirm={handleSubmit}
            disabled={!canSubmitNow || Boolean(busy)}
          >
            <Button
              theme="solid"
              type="primary"
              loading={busy === 'submit'}
              disabled={!canSubmitNow || Boolean(busy)}
            >保存并提交审批</Button>
          </Popconfirm>
        )}
        {permissions.can_approve && (
          <Popconfirm
            title={data.summary.factory_qty === '0.0000'
              ? '审批通过后将标记为无需生产，不会推送 MES，确认？'
              : '审批通过后将按当前工厂份额自动推送 MES，且份额不能再修改，确认？'}
            onConfirm={handleApprove}
            disabled={Boolean(busy)}
          >
            <Button theme="solid" type="primary" loading={busy === 'approve'} disabled={Boolean(busy)}>
              审批通过并推送
            </Button>
          </Popconfirm>
        )}
        {permissions.can_reject && (
          <Button type="danger" theme="borderless" disabled={Boolean(busy)} onClick={() => setRejectVisible(true)}>
            退回修改
          </Button>
        )}
        {permissions.can_push && (
          <Popconfirm title="按审批通过的冻结报文重新推送 MES？结果未知时会先按原订单号回查" onConfirm={handlePush} disabled={Boolean(busy)}>
            <Button theme="solid" type="primary" loading={busy === 'push'} disabled={Boolean(busy)}>
              重新推送 MES
            </Button>
          </Popconfirm>
        )}
        {!editable && !permissions.can_approve && !permissions.can_reject && !permissions.can_push && (
          <span className="mes-muted">当前状态只读</span>
        )}
      </div>

      {data.events.length > 0 && (
        <section className="mes-events">
          <h4>处理记录</h4>
          <ul>
            {data.events.map((event) => (
              <li key={event.id}>
                <strong>{EVENT_LABEL[event.action] ?? event.action}</strong>
                <span>{event.operator_name || '系统'}{event.created_at ? ` · ${event.created_at.slice(0, 16).replace('T', ' ')}` : ''}</span>
                {event.status_label && <span>状态：{event.status_label}</span>}
                {event.decision_remark && <span>说明：{event.decision_remark}</span>}
              </li>
            ))}
          </ul>
        </section>
      )}

      <Modal
        title="退回修改份额"
        visible={rejectVisible}
        okText="确认退回"
        cancelText="取消"
        confirmLoading={busy === 'reject'}
        onOk={handleReject}
        onCancel={() => { setRejectVisible(false); setRejectRemark('') }}
      >
        <p className="mes-muted">退回后业务员可以修改原行份额和交期；请填写退回原因</p>
        <TextArea
          value={rejectRemark}
          onChange={setRejectRemark}
          maxCount={500}
          rows={3}
          placeholder="例如：第 2 行工厂份额偏高，请核对供货能力"
        />
      </Modal>
    </div>
  )
}