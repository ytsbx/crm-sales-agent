import { useLayoutEffect, useRef, useState } from 'react'
import { getAgentOlderMessages, type AgentMessageRow } from '../api/agent'
import { currentAuthEpoch } from '../store/auth'

type HistoryPage = {
  scope: string
  messages: AgentMessageRow[]
  hasMore: boolean
  loading: boolean
  error: string | null
}

export function useAgentOlderMessages(
  userId: number | undefined,
  sessionId: number | null,
  firstMessageId: number | undefined,
  hasMore: boolean,
) {
  const scope = `${userId}:${sessionId}`
  const [history, setHistory] = useState<HistoryPage | null>(null)
  const activeRequest = useRef<symbol | null>(null)
  const scrollRef = useRef<HTMLDivElement>(null)
  if (history && history.scope !== scope) setHistory(null)
  const current = history?.scope === scope ? history : null
  const olderMessages = current?.messages ?? []
  const olderHasMore = current?.hasMore ?? hasMore

  useLayoutEffect(() => () => { activeRequest.current = null }, [scope])

  const loadOlderMessages = async () => {
    const beforeId = olderMessages[0]?.id ?? firstMessageId
    if (!sessionId || userId == null || !beforeId || activeRequest.current) return
    const request = Symbol()
    const epoch = currentAuthEpoch()
    const isCurrent = () => activeRequest.current === request && currentAuthEpoch() === epoch
    const scroller = scrollRef.current
    const offset = scroller ? scroller.scrollHeight - scroller.scrollTop : 0
    const pageState = { scope, messages: olderMessages, hasMore: olderHasMore, loading: true, error: null }
    activeRequest.current = request
    setHistory(pageState)
    try {
      const page = await getAgentOlderMessages(sessionId, { before_id: beforeId, limit: 100 })
      if (!isCurrent()) {
        if (activeRequest.current === request) activeRequest.current = null
        return
      }
      const known = new Set(olderMessages.map((message) => message.id))
      setHistory({
        ...pageState,
        messages: [...page.items.filter((message) => !known.has(message.id)), ...olderMessages],
        hasMore: page.has_more,
        loading: false,
      })
      requestAnimationFrame(() => requestAnimationFrame(() => {
        if (scroller && isCurrent()) scroller.scrollTop = scroller.scrollHeight - offset
        if (activeRequest.current === request) activeRequest.current = null
      }))
    } catch (error) {
      if (isCurrent()) {
        setHistory({ ...pageState, loading: false, error: error instanceof Error ? error.message : '加载失败' })
      }
      if (activeRequest.current === request) activeRequest.current = null
    }
  }
  return { scrollRef, olderMessages, olderHasMore, olderLoading: current?.loading ?? false, olderError: current?.error, loadOlderMessages }
}
