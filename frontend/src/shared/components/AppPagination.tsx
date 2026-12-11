import { useCallback, useState } from 'react'
import { Pagination } from '@douyinfe/semi-ui'

export interface AppPaginationProps {
  /** 当前页，从 1 开始 */
  page: number
  /** 每页条数 */
  pageSize: number
  /** 总条数 */
  total: number
  onPageChange: (page: number) => void
  /** 传了才显示「每页条数」选择器 */
  onPageSizeChange?: (pageSize: number) => void
  /** 是否显示总条数文案 */
  showTotal?: boolean
  className?: string
  /** 每页条数候选；默认全站 10/20/50/100。满意度这类有后端上限的页面传更小的集合 */
  pageSizeOptions?: number[]
}

const PAGE_SIZE_OPTIONS = [10, 20, 50, 100]

/** 每页条数偏好存在本地：全站共用一个值，刷新、关浏览器后仍生效 */
const PAGE_SIZE_STORAGE_KEY = 'crm-page-size'

/**
 * 每页条数 + 记住用户的选择（2026-12-11 主人：每页展示多少个由用户选择，记住选择）。
 *
 * 用法：`const [pageSize, setPageSize] = useRememberedPageSize()`，
 * 再把两者原样传给 AppPagination 的 pageSize / onPageSizeChange。
 * 用户在任何一个用了本 hook 的页面改过条数，下次打开直接沿用。
 */
export function useRememberedPageSize(fallback = 20) {
  const [pageSize, setPageSize] = useState(() => {
    try {
      const saved = Number(window.localStorage.getItem(PAGE_SIZE_STORAGE_KEY))
      if (PAGE_SIZE_OPTIONS.includes(saved)) return saved
    } catch {
      // 隐私模式/禁用存储：读不到就用默认值
    }
    return fallback
  })
  const remember = useCallback((size: number) => {
    setPageSize(size)
    try {
      window.localStorage.setItem(PAGE_SIZE_STORAGE_KEY, String(size))
    } catch {
      // 写不进去只影响下次打开，不影响本次
    }
  }, [])
  return [pageSize, remember] as const
}

/**
 * 全站统一分页（2026-12-11 主人口径）。
 *
 * 长什么样：‹ 1 2 [3] 4 … 10 11 › + 「每页条数：20」下拉，默认尺寸。
 * 注意别加 size="small"，small 会退化成「‹ 1/3 ›」，没有页码列表。
 * 翻页只换数据、不整页刷新；换每页条数自动回第一页。
 */
export function AppPagination({
  page, pageSize, total, onPageChange, onPageSizeChange, showTotal, className,
  pageSizeOptions = PAGE_SIZE_OPTIONS,
}: AppPaginationProps) {
  return (
    <Pagination
      className={className}
      currentPage={page}
      pageSize={pageSize}
      total={total}
      showTotal={showTotal}
      showSizeChanger={Boolean(onPageSizeChange)}
      pageSizeOpts={pageSizeOptions}
      onPageChange={onPageChange}
      onPageSizeChange={(size: number) => {
        onPageSizeChange?.(size)
        onPageChange(1)
      }}
    />
  )
}
