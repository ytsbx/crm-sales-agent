import { useAgentOlderMessages } from '../../shared/hooks/useAgentOlderMessages'
import { lazy, Suspense, useEffect, useMemo, useRef, useState, type ComponentType } from 'react'
import { useLocation } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Button, Card, Input, Tag, Toast } from '@douyinfe/semi-ui'

import {
  confirmAgentAction,
  createAgentSession,
  getAgentSession,
  rejectAgentAction,
  getAgentTurnStatus,
  streamAgentMessage,
  type AgentActionRow,
  type AgentMessageRow,
} from '../../shared/api/agent'
import { listProductSkus } from '../../shared/api/product'
import { refreshAgentActionQueries } from '../../shared/agent-action-refresh'
import { newRequestKey } from '../../shared/api/requestKey'
import { currentAuthEpoch, useAuthStore } from '../../shared/store/auth'
import { useCopilotStore } from '../../shared/store/copilot'
import type { TagTone } from '../../shared/types'

// 首次实际展示回复时才加载 Markdown。资源更新或网络失败时保留可读原文。
function PlainReply({ content }: { content: string }) {
  return <div style={{ whiteSpace: 'pre-wrap' }}>{content}</div>
}
const MarkdownMessage = lazy<ComponentType<{ content: string }>>(() => import('../../shared/components/MarkdownMessage')
  .catch(() => ({ default: PlainReply })))

/**
 * 全局右侧 Copilot 抽屉（UI 设计稿：详情页右侧常驻 AI 栏 / Sales Copilot）。
 *
 * 与 /agent 页面共用同一套会话接口与风控机制，差别只在：
 * 1. 它从**当前路由**自动推出 context_type / context_id，模型因此知道你在看哪条记录
 *    （`agent_sessions.context_type` 这两列一直存在但没被用过，本轮才接上）；
 * 2. 每个页面给一组贴合场景的快捷提问，点一下就发；
 * 3. 写动作仍然是确认卡片，不会自己执行。
 */

const RISK_TONE: Record<string, TagTone> = { L1: 'green', L2: 'orange', L3: 'red' }

interface PageContext {
  type?: string
  id?: number
  title: string
  questions: string[]
}

/** 从路径推出业务上下文与快捷提问。 */
function resolveContext(pathname: string): PageContext {
  const detail = pathname.match(/^\/(customers|quotes|products)\/(\d+)/)
  if (detail) {
    const id = Number(detail[2])
    const byType: Record<string, PageContext> = {
      customers: {
        type: 'customer',
        id,
        title: '客户',
        questions: ['这个客户的跟进情况怎么样？', '这个客户有哪些报价和订单？', '下一步该做什么？'],
      },
      quotes: {
        type: 'quote',
        id,
        title: '报价单',
        questions: ['这张报价的利润情况怎么样？', '价格有没有低于权限、要不要审批？', '帮我生成一封商务函'],
      },
      products: {
        type: 'product',
        id,
        title: '产品',
        questions: ['这个产品的成本和价格规则是什么？', '最近卖得怎么样？'],
      },
    }
    return byType[detail[1]]
  }

  const byList: Array<[RegExp, PageContext]> = [
    [/^\/workbench/, { title: '工作台', questions: ['今天有哪些待办？', '哪些客户需要跟进？'] }],
    [/^\/customers/, { title: '客户中心', questions: ['我手上有哪些客户很久没跟进了？', '怎么查一个客户的跟进记录和待办？'] }],
    [/^\/leads/, { title: '线索中心', questions: ['哪些新线索尚未分配？'] }],
    [/^\/quotes/, { title: '报价中心', questions: ['有哪些报价还在等审批？'] }],
    [/^\/orders/, { title: '订单中心', questions: ['怎么查看聚水潭订单？'] }],
    [/^\/(?:pricing|prices)(?:\/|$)/, { title: '核价', questions: ['帮我核价，我需要提供哪些信息？'] }],
    [/^\/analytics/, { title: '数据分析', questions: ['本月销售概况怎么样？', '团队里谁业绩最好？'] }],
  ]
  for (const [pattern, ctx] of byList) {
    if (pattern.test(pathname)) return ctx
  }
  return {
    title: '通用问答',
    questions: ['今天有哪些待办？', '哪些客户需要跟进？'],
  }
}

type RecoveryAttempt = { key: string; content: string }
type StoredCopilotTurn = { sessionId: number; attempt: RecoveryAttempt }

function readCopilotTurn(contextKey: string): StoredCopilotTurn | null {
  try {
    const value = JSON.parse(sessionStorage.getItem(`crm-copilot-turn:${contextKey}`) ?? 'null')
    return Number.isSafeInteger(value?.sessionId) && value.sessionId > 0
      && typeof value.attempt?.key === 'string' && typeof value.attempt?.content === 'string'
      ? value : null
  } catch {
    return null
  }
}

export default function CopilotDrawer() {
  const location = useLocation()
  const queryClient = useQueryClient()
  const open = useCopilotStore((state) => state.open)
  const seed = useCopilotStore((state) => state.seed)
  const close = useCopilotStore((state) => state.close)
  const clearSeed = useCopilotStore((state) => state.clearSeed)

  const discardedSessions = useCopilotStore((state) => state.discardedSessions)
  const userId = useAuthStore((state) => state.user?.id)
  const [sessions, setSessions] = useState<Record<string, number | null>>({})
  const [turns, setTurns] = useState<Record<string, StoredCopilotTurn | null>>({})
  const [input, setInput] = useState('')
  const [sending, setSending] = useState(false)
  const [pendingTurn, setPendingTurn] = useState<{ contextKey: string; content: string } | null>(null)
  const busyRef = useRef(false)
  const bottomRef = useRef<HTMLDivElement>(null)

  const pageContext = useMemo(() => resolveContext(location.pathname), [location.pathname])
  const params = new URLSearchParams(location.search)
  const skuCode = params.get('sku')?.trim()
  const productId = pageContext.type === 'product' && !params.has('bundle') && params.get('tab') !== 'bundles'
    ? pageContext.id : undefined
  const skuQuery = useQuery({
    queryKey: ['product-skus', productId],
    queryFn: () => listProductSkus(productId!),
    enabled: open && productId != null,
  })
  const regularSkus = productId == null ? [] : skuQuery.data?.filter(sku => !sku.jst_bundle_code) ?? []
  const selectedSku = skuCode ? regularSkus.find(sku => sku.sku_code === skuCode) : regularSkus[0]
  const context = selectedSku ? {
    type: 'sku', id: selectedSku.id, title: `商品 ${selectedSku.sku_code}`,
    questions: ['这个商品的成本和价格规则是什么？', '这个商品的规格和装箱数是什么？'],
  } : pageContext
  const resolvingSku = open && productId != null && skuQuery.isLoading
  const contextKey = `${userId}:${context.type ? `${context.type}:${context.id}` : location.pathname}`
  const pendingContent = pendingTurn?.contextKey === contextKey ? pendingTurn.content : ''
  const turn = userId == null ? null : contextKey in turns ? turns[contextKey] : readCopilotTurn(contextKey)
  const candidateSessionId = userId == null ? null : turn?.sessionId ?? sessions[contextKey] ?? null
  const sessionId = candidateSessionId && !discardedSessions.has(candidateSessionId) ? candidateSessionId : null
  const setSessionId = (id: number | null) => setSessions((current) => ({ ...current, [contextKey]: id }))
  const saveTurn = (value: StoredCopilotTurn | null) => {
    try {
      const key = `crm-copilot-turn:${contextKey}`
      if (value) sessionStorage.setItem(key, JSON.stringify(value))
      else sessionStorage.removeItem(key)
    } catch {
      // 当前页面仍可用内存中的原请求恢复。
    }
    setTurns((current) => ({ ...current, [contextKey]: value }))
  }
  const attempt = sessionId ? turn?.attempt : undefined
  const recovery = useQuery({
    queryKey: ['agent-turn', sessionId, attempt?.key],
    queryFn: () => getAgentTurnStatus(sessionId!, attempt!.key),
    enabled: Boolean(open && sessionId && attempt && !sending),
    refetchInterval: (query) => query.state.data?.status === 'running' ? 3000 : false,
  })
  const recoveryStatus = recovery.data?.status

  const detailQuery = useQuery({
    queryKey: ['agent-session', sessionId],
    queryFn: () => getAgentSession(sessionId!),
    enabled: Boolean(sessionId) && open,
  })

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: 'smooth' })
  }, [detailQuery.data?.messages.length])

  const { scrollRef: copilotScrollRef, olderMessages, olderHasMore, olderLoading, olderError, loadOlderMessages } =
    useAgentOlderMessages(userId, sessionId, detailQuery.data?.messages[0]?.id, Boolean(detailQuery.data?.messages_has_more))
  useEffect(() => {
    if (open && !sending && sessionId && (recoveryStatus === 'done' || recoveryStatus === 'interrupted')) {
      void queryClient.invalidateQueries({ queryKey: ['agent-session', sessionId] })
    }
  }, [open, sending, sessionId, recoveryStatus, queryClient])

  const confirmMutation = useMutation({
    mutationFn: (id: number) => confirmAgentAction(id),
    onSuccess: ({ action }) => {
      Toast.success('动作已执行')
      void queryClient.invalidateQueries({ queryKey: ['agent-session'] })
      refreshAgentActionQueries(queryClient, action?.tool_name)
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const rejectMutation = useMutation({
    mutationFn: (id: number) => rejectAgentAction(id),
    onSuccess: () => {
      Toast.success('已取消该动作')
      void queryClient.invalidateQueries({ queryKey: ['agent-session'] })
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const send = async (text: string, retryKey?: string) => {
    const content = text.trim()
    if (!content || userId == null || resolvingSku || busyRef.current || (attempt && !retryKey)) return
    const epoch = currentAuthEpoch()
    busyRef.current = true
    setSending(true)
    setPendingTurn({ contextKey, content })
    setInput('')
    let id = sessionId
    let key: string | undefined
    try {
      if (!id) {
        const created = await createAgentSession({
          title: content.slice(0, 20),
          context_type: context.type,
          context_id: context.id,
        })
        if (currentAuthEpoch() !== epoch) return
        id = created.id
      }
      const targetId = id
      setSessionId(targetId)
      key = retryKey ?? newRequestKey()
      const turnKey = key
      saveTurn({ sessionId: targetId, attempt: { key: turnKey, content } })
      // 服务端负责结束这一轮。网络挂起时先恢复查询原请求状态。
      const controller = new AbortController()
      const timeout = window.setTimeout(() => controller.abort(), 120_000)
      try {
        const result = await streamAgentMessage(targetId, content, () => {}, controller.signal, turnKey)
        if (result) saveTurn(null)
      } finally {
        window.clearTimeout(timeout)
      }
    } catch (error) {
      if (!key) {
        Toast.error((error as Error).message)
        setInput(content)
      }
    } finally {
      busyRef.current = false
      setSending(false)
      setPendingTurn(null)
      if (id && key) {
        const historyKey = ['agent-session', id]
        void queryClient.cancelQueries({ queryKey: historyKey }).then(() =>
          queryClient.invalidateQueries({ queryKey: historyKey }),
        )
        void queryClient.invalidateQueries({ queryKey: ['agent-sessions'] })
        void queryClient.invalidateQueries({ queryKey: ['agent-turn', id, key] })
      }
    }
  }

  // 快捷按钮带来的问题：抽屉一打开就自动发出去
  useEffect(() => {
    if (!open || !seed || resolvingSku || busyRef.current || attempt) return
    clearSeed()
    send(seed)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, seed, sending, attempt, resolvingSku])

  // 进出场：关闭后先播 240ms 滑出、再卸载 —— 保住原来「关掉即重置」的语义，
  // 又不至于「说没就没」。这两个 state 与 effect 必须放在下面提前 return 之前。
  const [mounted, setMounted] = useState(open)
  const [entered, setEntered] = useState(false)
  useEffect(() => {
    if (open) {
      setMounted(true)
      // 先按「屏外」渲染一帧、再切到「就位」，transition 才会真的跑起来
      const raf = requestAnimationFrame(() => setEntered(true))
      return () => cancelAnimationFrame(raf)
    }
    setEntered(false)
    const timer = window.setTimeout(() => setMounted(false), 240)
    return () => window.clearTimeout(timer)
  }, [open])

  if (!mounted) return null

  const messages = (() => {
    const detailMessages = detailQuery.data?.messages ?? []
    const byId = new Map<number, AgentMessageRow>()
    for (const message of [...olderMessages, ...detailMessages]) byId.set(message.id, message)
    return [...byId.values()].sort((a, b) => a.id - b.id)
  })()
  // L2 待确认 + L3 需审批都要出确认按钮——只认 awaiting_confirmation 的话，
  // 挂在全局抽屉里的 L3 动作永远确认不了（Agent 页才有完整状态列表）
  const pending = (detailQuery.data?.actions ?? []).filter(
    (action) => action.status === 'awaiting_confirmation' || action.status === 'approval_required',
  )

  const renderAction = (action: AgentActionRow) => (
    <Card
      key={action.id}
      style={{
        marginBottom: 8,
        borderLeft: `3px solid ${action.risk_level === 'L3' ? 'var(--crm-error)' : 'var(--crm-caution)'}`,
      }}
      bodyStyle={{ padding: 10 }}
    >
      <div style={{ display: 'flex', alignItems: 'center', gap: 6, marginBottom: 6 }}>
        <Tag color={RISK_TONE[action.risk_level] ?? 'grey'} size="small">
          {action.risk_level} · {action.risk_label}
        </Tag>
        <span style={{ fontWeight: 600, fontSize: 12.5 }}>{action.title}</span>
      </div>
      {(action.display?.fields ?? []).map((field) => (
        <div key={field.label} style={{ display: 'flex', fontSize: 12, gap: 6, marginBottom: 2 }}>
          <span style={{ color: 'var(--crm-text-3)', minWidth: 64, flexShrink: 0 }}>{field.label}</span>
          <span style={{ whiteSpace: 'pre-wrap' }}>{field.value}</span>
        </div>
      ))}
      <div style={{ display: 'flex', gap: 8, marginTop: 8 }}>
        <Button type="primary"
          theme="outline"
          size="small"
          loading={confirmMutation.isPending}
          onClick={() => confirmMutation.mutate(action.id)}
        >
          {action.risk_level === 'L3' ? '确认并转审批' : '确认执行'}
        </Button>
        <Button type="tertiary" size="small" onClick={() => rejectMutation.mutate(action.id)}>取消</Button>
      </div>
    </Card>
  )

  return (
    <>
      <div
        onClick={close}
        style={{
          position: 'fixed',
          inset: 0,
          background: 'rgba(24, 28, 35, 0.28)',
          zIndex: 900,
          opacity: entered ? 1 : 0,
          pointerEvents: entered ? 'auto' : 'none',
          transition: 'opacity var(--crm-dur-panel) var(--crm-ease)',
        }}
      />
      <aside
        style={{
          position: 'fixed',
          top: 0,
          right: 0,
          bottom: 0,
          width: 400,
          maxWidth: '92vw',
          background: 'var(--crm-surface)',
          borderLeft: '1px solid var(--crm-outline)',
          zIndex: 901,
          display: 'flex',
          flexDirection: 'column',
          transform: entered ? 'translateX(0)' : 'translateX(100%)',
          transition: 'transform var(--crm-dur-panel) var(--crm-ease)',
          willChange: 'transform',
        }}
      >
        <div
          style={{
            padding: '12px 16px',
            borderBottom: '1px solid var(--crm-surface-high)',
            display: 'flex',
            alignItems: 'center',
            gap: 8,
          }}
        >
          <span className="chip chip-ai">AI</span>
          <div style={{ minWidth: 0 }}>
            <div style={{ fontWeight: 600, fontSize: 14 }}>Sales Copilot</div>
            <div style={{ fontSize: 11, color: 'var(--crm-text-3)' }}>
              当前上下文：{resolvingSku ? '读取商品中…' : context.title}
              {!resolvingSku && context.id && context.type !== 'sku' ? ` ${context.title}编号 ${context.id}` : ''}
            </div>
          </div>
          <div style={{ flex: 1 }} />
          <Button size="small" theme="borderless" disabled={sending || Boolean(attempt)} onClick={() => setSessionId(null)}>
            新会话
          </Button>
          <Button size="small" theme="borderless" onClick={close}>
            收起
          </Button>
        </div>

        <div ref={copilotScrollRef} style={{ flex: 1, overflowY: 'auto', padding: 16 }}>
          {(olderHasMore || olderError) && (
            <div style={{ textAlign: 'center', marginBottom: 12 }}>
              <Button
                size="small"
                theme="borderless"
                loading={olderLoading}
                onClick={() => void loadOlderMessages()}
              >
                {olderError ? '加载失败，点击重试' : '加载更早的消息'}
              </Button>
            </div>
          )}
          {detailQuery.isError && (
            <div role="alert" style={{ marginBottom: 12 }}>
              会话加载失败，重试后可查看消息和待确认操作
              <Button size="small" theme="borderless" loading={detailQuery.isFetching} onClick={() => void detailQuery.refetch()}>
                重试
              </Button>
            </div>
          )}
          {sessionId && detailQuery.isLoading && <div role="status">正在加载会话…</div>}
          {messages.length === 0 && !sending && !attempt && (!sessionId || detailQuery.isSuccess) && (
            <div style={{ display: 'grid', gap: 8 }}>
              <div style={{ color: 'var(--crm-text-3)', fontSize: 13 }}>
                问点什么，或者直接点下面的常用问题：
              </div>
              {context.questions.map((question) => (
                <Button
                  key={question}
                  theme="light"
                  style={{ justifyContent: 'flex-start', textAlign: 'left', height: 'auto', padding: '8px 12px' }}
                  onClick={() => send(question)}
                >
                  {question}
                </Button>
              ))}
            </div>
          )}

          {messages.map((message) => (
            message.role === 'user' ? (
              <div key={message.id} className="agent-message-row is-user">
                <div className="agent-message-user">{message.content}</div>
              </div>
            ) : (
              <div key={message.id} className="agent-message-row">
                <div className="agent-message-avatar" aria-hidden>AI</div>
                <div className="agent-message-main">
                  <div className="agent-message-card">
                    <div className="agent-message-label">Copilot</div>
                    <Suspense fallback={<PlainReply content={message.content ?? ''} />}>
                      <MarkdownMessage content={message.content ?? ''} />
                    </Suspense>
                  </div>
                </div>
              </div>
            )
          ))}

          {sending && pendingContent && !messages.some((message) => message.role === 'user' && message.content === pendingContent) && (
            <div className="agent-message-row is-user">
              <div className="agent-message-user">{pendingContent}</div>
            </div>
          )}
          {sending && (
            <div className="agent-message-row">
              <div className="agent-message-avatar" aria-hidden>AI</div>
              <div className="agent-message-main">
                <div className="agent-message-card">
                  <div className="agent-message-label">Copilot · 正在查数据</div>
                  <div className="agent-message-thinking">稍等，我先把相关数据查出来…</div>
                </div>
              </div>
            </div>
          )}

          {pending.length > 0 && (
            <div style={{ marginTop: 8 }}>
              <div style={{ color: 'var(--crm-text-3)', fontSize: 12, marginBottom: 6 }}>
                待你确认的动作
              </div>
              {pending.map(renderAction)}
            </div>
          )}

          {attempt && !sending && (
            <div role="status" style={{ marginBottom: 12 }}>
              {recovery.isError ? '暂时查不到这次提问的状态'
                : recoveryStatus === 'done' ? '已找回这次回复，可继续提问'
                  : recoveryStatus === 'interrupted' ? '这次提问已中断，已保存的内容可在上方查看'
                    : recoveryStatus === 'not_received' ? '暂未查到这次提问，可用原编号重试'
                      : '正在核对这次提问的状态…'}
              {recovery.isError && <Button size="small" onClick={() => void recovery.refetch()}>重新查询</Button>}
              {!recovery.isError && recoveryStatus === 'not_received' && (
                <Button size="small" onClick={() => void send(attempt.content, attempt.key)}>重试</Button>
              )}
              {!recovery.isError && sessionId && (recoveryStatus === 'done' || recoveryStatus === 'interrupted') && (
                <Button size="small" onClick={() => {
                  if (recoveryStatus === 'interrupted') setInput(attempt.content)
                  setSessionId(sessionId)
                  saveTurn(null)
                }}>{recoveryStatus === 'done' ? '继续提问' : '重新提问'}</Button>
              )}
            </div>
          )}
          <div ref={bottomRef} />
        </div>

        <div
          style={{
            padding: 12,
            borderTop: '1px solid var(--crm-surface-high)',
            display: 'flex',
            gap: 8,
          }}
        >
          <Input
            value={input}
            onChange={setInput}
            placeholder="问 Copilot，例如：这张报价的利润怎么样"
            onEnterPress={() => send(input)}
            disabled={resolvingSku || sending || Boolean(attempt)}
          />
          <Button type="primary" theme="outline" loading={sending} disabled={resolvingSku || Boolean(attempt)} onClick={() => send(input)}>
            发送
          </Button>
        </div>
      </aside>
    </>
  )
}
