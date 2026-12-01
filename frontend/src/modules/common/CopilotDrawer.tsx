import { useEffect, useMemo, useRef, useState } from 'react'
import { useLocation } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Button, Card, Input, Tag, Toast } from '@douyinfe/semi-ui'

import {
  confirmAgentAction,
  createAgentSession,
  getAgentOlderMessages,
  getAgentSession,
  rejectAgentAction,
  sendAgentMessage,
  type AgentActionRow,
  type AgentMessageRow,
} from '../../shared/api/agent'
import { useCopilotStore } from '../../shared/store/copilot'
import type { TagTone } from '../../shared/types'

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
  const detail = pathname.match(/^\/(customers|opportunities|quotes|orders|products)\/(\d+)/)
  if (detail) {
    const id = Number(detail[2])
    const byType: Record<string, PageContext> = {
      customers: {
        type: 'customer',
        id,
        title: '客户',
        questions: ['这个客户的跟进情况怎么样？', '这个客户在跟的商机和报价有哪些？', '下一步该做什么？'],
      },
      opportunities: {
        type: 'opportunity',
        id,
        title: '商机',
        questions: ['这个商机现在卡在哪一步？', '下一步建议动作是什么？', '帮我把下一步动作记下来'],
      },
      quotes: {
        type: 'quote',
        id,
        title: '报价单',
        questions: ['这张报价的利润情况怎么样？', '价格有没有低于权限、要不要审批？', '帮我生成一封商务函'],
      },
      orders: {
        type: 'order',
        id,
        title: '订单',
        questions: ['这个订单的履约进度怎么样？', '回款还有多少没到账？'],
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
    [/^\/workbench/, { title: '工作台', questions: ['我手上最该先跟的商机是哪个？', '这个月还有多少应收没回来？'] }],
    [/^\/customers/, { title: '客户中心', questions: ['我手上有哪些客户很久没跟进了？', '怎么查一个客户的跟进记录和待办？'] }],
    [/^\/leads/, { title: '线索中心', questions: ['有哪些新线索还没分配？'] }],
    [/^\/opportunities/, { title: '商机中心', questions: ['我手上最该先跟的商机是哪个？', '这个月能成几单？'] }],
    [/^\/quotes/, { title: '报价中心', questions: ['有哪些报价还在等审批？'] }],
    [/^\/orders/, { title: '订单中心', questions: ['这个月还有多少货要发？'] }],
    [/^\/(?:pricing|prices)(?:\/|$)/, { title: '核价', questions: ['帮我核价，我需要提供哪些信息？'] }],
    [/^\/analytics/, { title: '数据分析', questions: ['本月销售概况怎么样？', '团队里谁业绩最好？'] }],
  ]
  for (const [pattern, ctx] of byList) {
    if (pattern.test(pathname)) return ctx
  }
  return {
    title: '通用问答',
    questions: ['我手上最该先跟的商机是哪个？', '这个月还有多少应收没回来？'],
  }
}

export default function CopilotDrawer() {
  const location = useLocation()
  const queryClient = useQueryClient()
  const open = useCopilotStore((state) => state.open)
  const seed = useCopilotStore((state) => state.seed)
  const close = useCopilotStore((state) => state.close)
  const clearSeed = useCopilotStore((state) => state.clearSeed)

  const [sessionId, setSessionId] = useState<number | null>(null)
  const [input, setInput] = useState('')
  const [sending, setSending] = useState(false)
  const [pendingContent, setPendingContent] = useState('')
  const busyRef = useRef(false)
  const bottomRef = useRef<HTMLDivElement>(null)

  const context = useMemo(() => resolveContext(location.pathname), [location.pathname])
  const contextKey = `${context.type ?? ''}:${context.id ?? ''}`

  // 换了业务对象就换一个会话：否则模型会带着上一条报价的上下文回答这一条。
  useEffect(() => {
    setSessionId(null)
  }, [contextKey])

  const detailQuery = useQuery({
    queryKey: ['agent-session', sessionId],
    queryFn: () => getAgentSession(sessionId!),
    enabled: Boolean(sessionId) && open,
  })

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: 'smooth' })
  }, [detailQuery.data?.messages.length])

  // 与 /agent 页同一口径：详情只给最新 200 条，更早的按消息 id 往上游标加载。
  const [olderMessages, setOlderMessages] = useState<AgentMessageRow[]>([])
  const [olderHasMore, setOlderHasMore] = useState(false)
  const [olderLoading, setOlderLoading] = useState(false)
  const [olderError, setOlderError] = useState<string | null>(null)
  const copilotScrollRef = useRef<HTMLDivElement>(null)
  useEffect(() => {
    setOlderMessages([])
    setOlderHasMore(false)
    setOlderError(null)
  }, [sessionId, contextKey])
  useEffect(() => {
    if (olderMessages.length === 0 && detailQuery.data?.session.id === sessionId) {
      setOlderHasMore(Boolean(detailQuery.data.messages_has_more))
    }
  }, [detailQuery.data, olderMessages.length, sessionId])
  const loadOlderMessages = async () => {
    if (!sessionId || olderLoading) return
    const oldest = olderMessages[0] ?? detailQuery.data?.messages?.[0]
    if (!oldest) return
    const scroller = copilotScrollRef.current
    const distanceFromBottom = scroller ? scroller.scrollHeight - scroller.scrollTop : 0
    setOlderLoading(true)
    setOlderError(null)
    try {
      const page = await getAgentOlderMessages(sessionId, { before_id: oldest.id, limit: 100 })
      setOlderMessages((current) => {
        const known = new Set(current.map((message) => message.id))
        return [...page.items.filter((message) => !known.has(message.id)), ...current]
      })
      setOlderHasMore(page.has_more)
      requestAnimationFrame(() => requestAnimationFrame(() => {
        if (scroller) scroller.scrollTop = scroller.scrollHeight - distanceFromBottom
      }))
    } catch (error) {
      setOlderError(error instanceof Error ? error.message : '加载失败')
    } finally {
      setOlderLoading(false)
    }
  }

  const sendMutation = useMutation({
    mutationFn: ({ id, content }: { id: number; content: string }) => sendAgentMessage(id, content),
    onSuccess: async () => {
      // 为什么先 cancel 再 invalidate（2026-10-07，UI 冒烟时红时绿的根因）：
      //
      // 新会话的第一条消息有两条请求几乎同时发出 —— 「建会话后首次拉详情」
      // （`sessionId` 一变就触发）和本条的「发送」。「首次拉详情」很可能读到
      // **回复还没落库**的那一刻，于是结果里一条消息都没有。
      //
      // 原来只调 invalidateQueries：它遇到"同一 query 已经有请求在途"时会合并，
      // 这次重取就被吃掉，界面停在上面那份空结果上 —— 抽屉里只剩快捷提问，
      // 用户明明等到「发送」结束却看不到回复（后端其实 18ms 内就写好了）。
      // 实测约 1/6~1/3 概率，`42-workbench-copilot-analysis` 那条断言因此时红时绿。
      //
      // 先取消在途请求，再 invalidate，重取才一定真的发出去；顺带把 `sending`
      // 多留一会儿，避免中间态闪一下空会话。
      await queryClient.cancelQueries({ queryKey: ['agent-session'] })
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ['agent-session'] }),
        queryClient.invalidateQueries({ queryKey: ['agent-sessions'] }),
      ])
    },
  })

  const confirmMutation = useMutation({
    mutationFn: (id: number) => confirmAgentAction(id),
    onSuccess: () => {
      Toast.success('动作已执行')
      void queryClient.invalidateQueries({ queryKey: ['agent-session'] })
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

  const send = async (text: string) => {
    const content = text.trim()
    if (!content || busyRef.current) return
    busyRef.current = true
    setSending(true)
    setPendingContent(content)
    setInput('')
    try {
      let id = sessionId
      if (!id) {
        const created = await createAgentSession({
          title: content.slice(0, 20),
          context_type: context.type,
          context_id: context.id,
        })
        id = created.id
        setSessionId(created.id)
      }
      await sendMutation.mutateAsync({ id, content })
    } catch (error) {
      Toast.error((error as Error).message)
      setInput(content)
    } finally {
      busyRef.current = false
      setSending(false)
      setPendingContent('')
    }
  }

  // 快捷按钮带来的问题：抽屉一打开就自动发出去
  useEffect(() => {
    if (!open || !seed || busyRef.current) return
    clearSeed()
    send(seed)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, seed, sending])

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
        <Button size="small" onClick={() => rejectMutation.mutate(action.id)}>
          取消
        </Button>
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
              当前上下文：{context.title}
              {/* 这个编号是给用户确认「AI 现在看的是哪一条」用的，所以带上是什么的编号 */}
              {context.id ? ` ${context.title}编号 ${context.id}` : ''}
            </div>
          </div>
          <div style={{ flex: 1 }} />
          <Button size="small" theme="borderless" disabled={sending} onClick={() => setSessionId(null)}>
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
              会话加载失败，重试后可查看消息和待确认操作。
              <Button size="small" theme="borderless" loading={detailQuery.isFetching} onClick={() => void detailQuery.refetch()}>
                重试
              </Button>
            </div>
          )}
          {sessionId && detailQuery.isLoading && <div role="status">正在加载会话…</div>}
          {messages.length === 0 && !sending && (!sessionId || detailQuery.isSuccess) && (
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
            <div
              key={message.id}
              style={{
                marginBottom: 12,
                display: 'flex',
                justifyContent: message.role === 'user' ? 'flex-end' : 'flex-start',
              }}
            >
              <div
                style={{
                  maxWidth: '86%',
                  padding: '8px 12px',
                  borderRadius: 'var(--crm-radius)',
                  fontSize: 13,
                  lineHeight: 1.55,
                  whiteSpace: 'pre-wrap',
                  background:
                    message.role === 'user' ? 'var(--crm-primary)' : 'var(--crm-surface-low)',
                  color: message.role === 'user' ? '#fff' : 'var(--crm-text)',
                }}
              >
                {message.content}
              </div>
            </div>
          ))}

          {sending && pendingContent && !messages.some((message) => message.role === 'user' && message.content === pendingContent) && (
            <div style={{ marginBottom: 12, display: 'flex', justifyContent: 'flex-end' }}>
              <div style={{ maxWidth: '86%', padding: '8px 12px', borderRadius: 'var(--crm-radius)',
                fontSize: 13, lineHeight: 1.55, whiteSpace: 'pre-wrap', background: 'var(--crm-primary)', color: '#fff' }}>
                {pendingContent}
              </div>
            </div>
          )}
          {sending && (
            <div style={{ color: 'var(--crm-text-3)', fontSize: 12.5, marginBottom: 12 }}>
              Copilot 正在查数据…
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
            disabled={sending}
          />
          <Button type="primary" theme="outline" loading={sending} onClick={() => send(input)}>
            发送
          </Button>
        </div>
      </aside>
    </>
  )
}
