import type { Query, QueryCache } from '@tanstack/react-query'

// 只在订阅时读取一次已有查询。此后单个请求变更不再逐项检查所有页面的缓存。
export function watchPendingQueries(cache: QueryCache, onChange: (count: number) => void) {
  const pending = new Set<Query>()
  const loading = (query: Query) =>
    query.state.status === 'pending' && query.state.fetchStatus === 'fetching'
  for (const query of cache.getAll()) if (loading(query)) pending.add(query)
  onChange(pending.size)
  return cache.subscribe(({ type, query }) => {
    if (type !== 'added' && type !== 'updated' && type !== 'removed') return
    const before = pending.size
    if (type !== 'removed' && loading(query) && cache.get(query.queryHash) === query) {
      pending.add(query)
    } else {
      pending.delete(query)
    }
    if (before !== pending.size) onChange(pending.size)
  })
}
