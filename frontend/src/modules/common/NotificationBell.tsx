import { formatBeijingDate, formatBeijingTime, formatBeijingClock } from '../../shared/beijing-time'
import { displayName } from '../../shared/display-name'
import { humanizeBackendText } from '../../shared/humanize-text'
import { useEffect, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Button, DatePicker, Popconfirm, Popover, Tag, Toast } from '@douyinfe/semi-ui'
import { IconCalendar } from '@douyinfe/semi-icons'
import { usePermissions } from '../../shared/hooks/permissions'

import {
  dismissNotification,
  dismissReadNotifications,
  getUnreadCount,
  listNotifications,
  markAllNotificationsRead,
  markNotificationRead,
  redispatchNotification,
  type NotificationRow,
} from '../../shared/api/analytics'

/* 2026-12-08 主人：「通知做好一点，不要那一堆网址，让人抓不住重点」。
   落库的 content 有两种噪音：① 事件管道塞进来的整包 JSON（lead.assigned 那类，
   带 schema_version / occurred_at / 长链接）；② 正文里嵌原始 URL（聚水潭图片
   旧→新两个长链接）。这里只在展示层收口：JSON 翻成一句人话，URL 一律不显示，
   正文在第一个链接处截断保留重点；原始 content 仍留在库里备查，点动作按钮
   跳业务页看全量。 */
function noticeSummary(raw: string | null | undefined): string {
  if (!raw) return ''
  const text = raw.trim()
  if (text.startsWith('{')) {
    try {
      const p = JSON.parse(text) as Record<string, unknown>
      const name = String(p.lead_name || p.customer_name || p.name || p.title || '')
      const bits: string[] = []
      if (p.lead_id || p.event_type === 'lead.assigned') bits.push(name ? `线索「${name}」` : '新线索')
      else if (name) bits.push(name)
      const src = typeof p.source_detail === 'string' ? p.source_detail : ''
      if (src && !/^https?:\/\//i.test(src)) bits.push(`来源：${src}`)
      else if (src) {
        try { bits.push(`来源：${new URL(src).hostname.replace(/^www\./, '')}`) } catch { /* 链接坏了就不提来源 */ }
      } else if (typeof p.source === 'string' && p.source !== 'local') bits.push(`来源：${p.source}`)
      if (bits.length) return bits.join(' · ')
    } catch { /* 不是合法 JSON 就按普通正文处理 */ }
  }
  // 普通正文：第一个 URL 之前就是重点，后面整段丢掉；清掉截断处悬空的标点/括号
  const head = text.split(/https?:\/\//i)[0]
    .replace(/[「（(:：→\-–\s]+$/, '')
    .replace(/\s+/g, ' ')
    .trim()
  // 截断处若停在「：产品 产品图片」这类「大类 字段」上，补成一句完整话
  let cleaned = head
  if (/https?:\/\//i.test(text)) cleaned = cleaned.replace(/：产品\s+(产品\S*)$/, '：$1已更新')
  const summary = cleaned || '详情含链接，点下方动作查看'
  return summary.length > 120 ? `${summary.slice(0, 120)}…` : summary
}

/* 2026-12-10 主人：「这个通知做的不好看呀」——原先把 5 条改动拍成一段长句，
   旧值新值各自是一长串带【】的商品名，行行都是「」和 →，在 388px 宽的面板里
   糊成一团。这里把正文拆回结构：一条改动一块，字段名在上、新值居中、旧值置灰。
   解析失败（格式变了、或后端换了文案）就整体退回原来的纯文本，宁可平淡不可残缺。 */
type AutoUpdateChange = { code: string; field: string; oldValue: string; newValue: string }
type AutoUpdateView = { productName: string; changes: AutoUpdateChange[]; total: number }

function parseAutoUpdate(raw: string | null | undefined): AutoUpdateView | null {
  if (!raw) return null
  // 后面那句「如不希望被覆盖，请在产品中心手工修改…」是操作指引，面板里只留一句
  // 「查看产品」，所以在这里截掉，不参与排版（内容仍完整留在库里）
  const body = raw.split(/如不希望被覆盖/)[0]
  const matched = body.match(/^「(.+?)」聚水潭资料已自动更新[：:]([\s\S]*)$/)
  if (!matched) return null
  let rest = matched[2].trim()
  const moreHit = rest.match(/等\s*(\d+)\s*项/)
  const total = moreHit ? Number(moreHit[1]) : 0
  rest = rest.replace(/等\s*\d+\s*项/, '')
  const changes: AutoUpdateChange[] = []
  for (const piece of rest.split('；')) {
    // 「等 N 项」被摘掉后会留下空格+句号，逐条清理首尾空白与标点再匹配
    const text = piece.replace(/^[\s；;]+|[\s。.；;]+$/g, '')
    if (!text) continue
    // 后端拼的是「SKU 99KDF-1001 SKU 名称「旧」→「新」」或「产品 名称「旧」→「新」」
    const hit = text.match(/^(产品|SKU)\s*([^\s「]*)\s*(.+?)「([\s\S]*?)」\s*→\s*「([\s\S]*?)」$/)
    if (!hit) return null
    changes.push({ code: hit[2] || '', field: hit[3].trim(), oldValue: hit[4], newValue: hit[5] })
  }
  if (!changes.length) return null
  return { productName: matched[1], changes, total: Math.max(total, changes.length) }
}

const LINK_BY_TYPE: Partial<Record<string, (id: number) => string>> = {
  customer: (id) => `/customers/${id}?tab=logs`,
  lead: (id) => `/leads?lead=${id}`,
  opportunity: (id) => `/opportunities/${id}`,
  quote: (id) => `/quotes/${id}`,
  order: (id) => `/orders/${id}`,
  sample: (id) => `/samples/${id}`,
  approval: (id) => `/quotes/${id}`,
  payment: (id) => `/orders/${id}`,
  task: () => '/tasks',
  contract: (id) => `/documents?contract=${id}`,
  product: (id) => `/products/${id}`,
  product_name_change: () => '/products?tab=name-changes',
  product_field_change: () => '/products?tab=name-changes',
  product_jst_auto_update: (id) => `/products/${id}`,
}

export default function NotificationBell() {
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const { can } = usePermissions()
  const [open, setOpen] = useState(false)
  const [unreadOnly, setUnreadOnly] = useState(false)
  const [dateRange, setDateRange] = useState<[Date, Date] | null>(null)
  // 日历面板是否展开：用来给字段描主色边（Semi 不会给触发器加开态类名）
  const [rangeOpen, setRangeOpen] = useState(false)
  const [page, setPage] = useState(1)
  const listRef = useRef<HTMLDivElement>(null)
  const fmtDay = (d: Date) => {
    const y = d.getFullYear()
    const m = String(d.getMonth() + 1).padStart(2, '0')
    const day = String(d.getDate()).padStart(2, '0')
    return `${y}-${m}-${day}`
  }
  const dateFrom = dateRange ? fmtDay(dateRange[0]) : undefined
  const dateTo = dateRange ? fmtDay(dateRange[1]) : undefined

  const countQuery = useQuery({
    queryKey: ['notifications-unread'],
    queryFn: getUnreadCount,
    refetchInterval: 60_000,
  })
  const listQuery = useQuery({
    queryKey: ['notifications', unreadOnly, dateFrom, dateTo, page],
    queryFn: () => listNotifications(unreadOnly, dateFrom, dateTo, page),
    enabled: open,
  })

  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ['notifications-unread'] })
    void queryClient.invalidateQueries({ queryKey: ['notifications'] })
  }

  const readMutation = useMutation({
    mutationFn: (id: number) => markNotificationRead(id),
    onError: (error: Error) => Toast.error(error.message),
    onSuccess: refresh,
  })
  const readAllMutation = useMutation({
    mutationFn: markAllNotificationsRead,
    onError: (error: Error) => Toast.error(error.message),
    onSuccess: refresh,
  })
  const dismissMutation = useMutation({
    mutationFn: (id: number | null) => id === null ? dismissReadNotifications() : dismissNotification(id),
    onSuccess: (_, id) => {
      refresh()
      Toast.success(id === null ? '已读通知已清除' : '通知已移除')
    },
    onError: (error: Error) => Toast.error(error.message),
  })
  // 补投（文档 §六）：失败的通知能人工重发，不必去重跑业务动作——
  // 重跑业务动作会被业务事件去重挡住，这条通知就永远发不出去了
  const redispatchMutation = useMutation({
    mutationFn: (id: number) => redispatchNotification(id),
    onSuccess: (data) => {
      // ⚠️ **别把后端的原因丢掉**（2026-10-13 修）。后端返回的是
      // `仍未能投出：推送已临时关闭（WECOM_PUSH_OFF）` —— 一句话就说清了
      // "为什么还是没出去"；而这里原来只用了 `data.sent`，弹一句
      // 「仍未投出，请看失败原因」，等于让用户自己去翻（主人今天的困惑就是这么来的）。
      // 现在直接把原因显示出来，用户不用再找。
      if (data.sent) {
        Toast.success('已补投')
      } else {
        // 后端原因里可能带内部开关名（如「推送已临时关闭（WECOM_PUSH_OFF）」），
        // 展示前把括号里的英文环境变量抹掉，只留人话（2026-11-17 视觉审视 5.3）
        Toast.warning(`仍未投出：${humanizeBackendText(data.wecom_error) || '原因未记录'}`)
      }
      refresh()
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const items = listQuery.data?.items ?? []
  const count = countQuery.isError ? undefined : countQuery.data?.count
  const total = listQuery.data?.total ?? 0
  const lastPage = Math.max(1, Math.ceil(total / (listQuery.data?.page_size ?? 10)))
  if (listQuery.data && !listQuery.isFetching && page > lastPage) setPage(lastPage)
  useEffect(() => {
    listRef.current?.scrollTo({ top: 0 })
  }, [page, unreadOnly, dateFrom, dateTo])

  const content = (
    <div className="notice-panel">
      <div className="notice-panel-head">
        <strong>通知</strong>
        <div className="notice-actions">
          <Button size="small" theme="borderless" disabled={!count || dismissMutation.isPending} loading={readAllMutation.isPending} onClick={() => readAllMutation.mutate()}>
            全部已读
          </Button>
          <Popconfirm title="清除所有已读通知？" content="会从你的通知列表移除所有已读通知，包括当前筛选之外的通知。" onConfirm={() => dismissMutation.mutate(null)}>
            <Button size="small" theme="borderless" disabled={dismissMutation.isPending || readAllMutation.isPending}>清除已读</Button>
          </Popconfirm>
        </div>
      </div>
      {countQuery.isError && (
        <div className="notice-empty" role="status">
          未读数暂不可用
          <Button size="small" theme="borderless" loading={countQuery.isFetching} onClick={() => void countQuery.refetch()}>重试</Button>
        </div>
      )}
      <div className="notice-filters">
        <div className="notice-views" role="group" aria-label="查看通知">
          {([false, true] as const).map(onlyUnread => (
            <button key={String(onlyUnread)} type="button" aria-pressed={unreadOnly === onlyUnread} onClick={() => {
              setUnreadOnly(onlyUnread)
              setPage(1)
            }}>
              {onlyUnread ? '未读' : '全部'}
            </button>
          ))}
        </div>
        <DatePicker
          type="dateRange"
          size="small"
          value={dateRange ?? undefined}
          onChange={(value) => {
            setDateRange(Array.isArray(value) && value.length === 2 ? value as [Date, Date] : null)
            setPage(1)
          }}
          className="notice-range"
          // 面板只保留一个月（双月份面板的右半边由 index.css 隐藏），
          // 宽度收到 ~300px，贴字段左缘展开也不会顶出 1440 视口。
          dropdownClassName="notice-range-panel"
          position="bottomLeft"
          onOpenChange={setRangeOpen}
          // 一个框选区间：点整块开日历，选完显示「起 ~ 止」。
          // 不用默认的双输入框——那会摊成「开始」「结束」两个窄条，
          // 在小弹层里像两个不相干的筛选项（2026-12-04 主人）。
          triggerRender={({ value }) => {
            const picked = Array.isArray(value) && value.length === 2
            return (
              <div className={`notice-range-field${picked ? '' : ' is-empty'}${rangeOpen ? ' is-open' : ''}`}>
                <IconCalendar size="small" />
                <span className="notice-range-text">
                  {picked
                    ? `${formatBeijingDate(value[0] as Date)} ~ ${formatBeijingDate(value[1] as Date)}`
                    : '时间范围'}
                </span>
                {picked && (
                  <button
                    type="button"
                    className="notice-range-clear"
                    aria-label="清除时间范围"
                    onClick={(event) => {
                      event.stopPropagation()
                      setDateRange(null)
                      setPage(1)
                    }}
                  >
                    ×
                  </button>
                )}
              </div>
            )
          }}
        />
      </div>
      <div className="notice-list" ref={listRef} aria-busy={listQuery.isFetching}>
        {listQuery.isPending ? <div className="notice-empty">正在读取通知…</div> :
          listQuery.isError ? <div className="notice-empty"><Button size="small" onClick={() => void listQuery.refetch()}>读取失败，重试</Button></div> :
            !items.length && <div className="notice-empty">{unreadOnly ? '暂无未读通知' : '暂无通知'}</div>}
        {items.map((item: NotificationRow) => {
          const type = item.business_type ?? ''
          const isRecycle = type === 'pool_recycle'
          const build = LINK_BY_TYPE[type]
          const destination = isRecycle
            ? (can('customer:view') ? '/customers?tab=review' : '/pool-recycle')
            : (build && item.business_id ? build(item.business_id) : undefined)
          const actionLabel = !destination ? '标为已读'
            : isRecycle ? '去回收复核'
            : type === 'lead' ? '查看线索'
            : type === 'contract' ? '查看合同'
            : type === 'task' ? '打开销售任务'
            : type === 'product_name_change' || type === 'product_field_change' ? '去处理资料待确认'
            : type === 'product_jst_auto_update' || type === 'product' ? '查看产品'
            : '查看相关记录'
          let message = noticeSummary(isRecycle
            ? item.content?.replace('系统设置 → 业务规则 → 回收待复核', '客户中心 → 回收复核')
            : item.content)
          // 聚水潭自动覆盖：正文能拆成「一条改动一块」就按块渲染，拆不动退回纯文本
          const autoUpdate = type === 'product_jst_auto_update' ? parseAutoUpdate(item.content) : null
          // 标题已经写在第一行，正文里再重复一遍就是废话（2026-12-08 主人「还是不够好看」）
          if (item.title && message.includes(item.title)) {
            message = message
              .replace(item.title, '')
              .replace(/」\s*[:：]\s*/g, '」 ')
              .replace(/^[\s:：,，·\-–]+/, '')
              .trim()
          }
          const activate = () => {
            if (!item.read) readMutation.mutate(item.id)
            if (destination) {
              setOpen(false)
              navigate(destination)
            }
          }
          const Body = destination || !item.read ? 'button' : 'div'
          return (
            <article key={item.id} className="notice-item">
              <div className="notice-item-head">
                <Body type={Body === 'button' ? 'button' : undefined} className="notice-item-main" onClick={Body === 'button' ? () => {
                  if (!item.read) readMutation.mutate(item.id)
                  if (destination) {
                    setOpen(false)
                    navigate(destination)
                  }
                } : undefined}>
                  <span className="notice-item-title">
                    {!item.read && <span className="notice-unread-dot" role="img" aria-label="未读" />}
                    <span style={{ fontWeight: item.read ? 500 : 650 }}>{item.title}</span>
                  </span>
                  {autoUpdate ? (
                    <span className="notice-diff">
                      <span className="notice-diff-product">{autoUpdate.productName}</span>
                      {autoUpdate.changes.slice(0, 2).map((change, index) => (
                        <span className="notice-diff-row" key={`${change.code}-${change.field}-${index}`}>
                          <span className="notice-diff-meta">
                            {change.code && <span className="notice-diff-code">{change.code}</span>}
                            <span>{change.field}</span>
                          </span>
                          <span className="notice-diff-new" title={change.newValue}>{change.newValue}</span>
                          {change.oldValue && (
                            <span className="notice-diff-old">
                              <span className="notice-diff-old-tag">旧</span>
                              <span className="notice-diff-old-text" title={`原值：${change.oldValue}`}>{change.oldValue}</span>
                            </span>
                          )}
                        </span>
                      ))}
                      {autoUpdate.total > 2 && (
                        <span className="notice-diff-more">同批还有 {autoUpdate.total - 2} 项改动</span>
                      )}
                    </span>
                  ) : message && <span className="notice-item-content">{displayName(message)}</span>}
                </Body>
                <span className="notice-item-time">{formatBeijingTime(item.created_at)}</span>
                <Button
                  size="small"
                  theme="borderless"
                  type="tertiary"
                  aria-label={`移除通知：${item.title}`}
                  disabled={dismissMutation.isPending}
                  onClick={() => dismissMutation.mutate(item.id)}
                >移除</Button>
              </div>
              {(Body === 'button' || item.wecom_status === 'failed' || item.wecom_status === 'skipped' || item.can_redispatch) && (
              <div className="notice-item-foot">
                {Body === 'button' && (
                  <button type="button" className="notice-item-action" onClick={activate}>{actionLabel}</button>
                )}
                {item.wecom_status === 'failed' && (
                  <Tag color="red" type="light" size="small">
                    企微投递失败
                  </Tag>
                )}
                {item.wecom_status === 'skipped' && (
                  <Tag color="grey" type="light" size="small">
                    未投递
                  </Tag>
                )}
                {item.can_redispatch && (
                  <>
                    <span onClick={(event) => event.stopPropagation()}>
                      <Popconfirm title="确认补投这条通知？" content="将尝试重新向接收人发送通知。" onConfirm={() => redispatchMutation.mutate(item.id)} disabled={redispatchMutation.isPending}>
                        <button type="button" className="crm-text-action" style={{ color: 'var(--crm-primary)' }}>{redispatchMutation.isPending ? '补投中…' : '补投'}</button>
                      </Popconfirm>
                    </span>
                    {/* 入口**留着**（主人定的口径：不许"点了没反应也不说为什么"），
                        但把"这次点了会不会有用"讲在明处：
                        卡在配置上的（推送开着没、绑没绑企微）点了也是同一结果。 */}
                    {item.redispatch_hint && (
                      <span style={{ color: 'var(--crm-text-3)', fontSize: 11 }}>
                        （{humanizeBackendText(item.redispatch_hint)}）
                      </span>
                    )}
                  </>
                )}
              </div>
              )}
              {/*
                ⚠️ 原因**两种状态都要显示**（2026-10-13 修）：原来只在 failed 时渲染，
                于是「未投递」那一行看不出任何原因 —— 而"未投递"恰恰是最需要解释的
                （用户会以为"没投递"就是还没发，其实很多时候是**永远不会发**）。
                颜色区分：失败是红（真出错了），未投递是灰（环境/配置所致，不是错误）。
              */}
              {(item.wecom_status === 'failed' || item.wecom_status === 'skipped') && (
                <div
                  style={{
                    color: item.wecom_status === 'failed' ? 'var(--crm-error, #ba1a1a)' : 'var(--crm-text-3)',
                    fontSize: 11,
                    marginTop: 2,
                  }}
                >
                  {/* 后端原文可能带内部开关名（WECOM_PUSH_OFF / WECOM_AGENT_ID），
                      列表里一律换成业务说法；找不到对应说法时兜底抹掉括号代号（R-01） */}
                  {humanizeBackendText(item.wecom_error) ||
                    (item.wecom_status === 'failed' ? '投递失败' : '未投递')}
                  {item.wecom_status === 'failed' &&
                    (item.wecom_next_retry_at
                      ? `（${formatBeijingClock(item.wecom_next_retry_at)} 自动重试，已试 ${item.wecom_attempts ?? 0} 次）`
                      : `（已试 ${item.wecom_attempts ?? 0} 次，不再自动重试）`)}
                </div>
              )}
            </article>
          )
        })}
      </div>
      {(page > 1 || lastPage > 1) && (
        <div className="notice-pagination">
          <Button size="small" theme="borderless" disabled={page === 1 || listQuery.isFetching} onClick={() => setPage(page - 1)}>上一页</Button>
          <span>{page} / {lastPage}</span>
          <Button size="small" theme="borderless" disabled={page >= lastPage || listQuery.isFetching} onClick={() => setPage(page + 1)}>下一页</Button>
        </div>
      )}
    </div>
  )

  return (
    <Popover
      content={content}
      trigger="click"
      visible={open}
      onVisibleChange={setOpen}
      position="bottomRight"
    >
      <button
        className="notice-trigger"
        type="button"
        aria-label={countQuery.isError ? '通知，未读数暂不可用' : count ? `通知，${count} 条未读` : '通知'}
      >
        <span>通知</span>
        {/* 未读数走行内小圆点：跟着文字排队，不会像绝对定位的角标那样压住「通知」。
            为 0 时整个不渲染，没消息就别摆个 0 在那儿占地方。 */}
        {countQuery.isError && <span aria-hidden>—</span>}
        {count != null && count > 0 && <span className="notice-count">{count > 99 ? '99+' : count}</span>}
      </button>
    </Popover>
  )
}

