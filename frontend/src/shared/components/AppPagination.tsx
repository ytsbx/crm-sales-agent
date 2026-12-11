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
}

const PAGE_SIZE_OPTIONS = [10, 20, 50, 100]

/**
 * 全站统一分页（2026-12-11 主人口径）。
 *
 * 长什么样：‹ 1 2 [3] 4 … 10 11 › + 「每页条数：20」下拉，默认尺寸。
 * 注意别加 size="small"，small 会退化成「‹ 1/3 ›」，没有页码列表。
 * 翻页只换数据、不整页刷新；换每页条数自动回第一页。
 */
export function AppPagination({
  page, pageSize, total, onPageChange, onPageSizeChange, showTotal, className,
}: AppPaginationProps) {
  return (
    <Pagination
      className={className}
      currentPage={page}
      pageSize={pageSize}
      total={total}
      showTotal={showTotal}
      showSizeChanger={Boolean(onPageSizeChange)}
      pageSizeOpts={PAGE_SIZE_OPTIONS}
      onPageChange={onPageChange}
      onPageSizeChange={(size: number) => {
        onPageSizeChange?.(size)
        onPageChange(1)
      }}
    />
  )
}
