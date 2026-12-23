const week = 7 * 24 * 60 * 60 * 1000

export const weeklyReviewRefresh = { staleTime: week, refetchInterval: week }

export const reviewRefreshTip = '页面持续打开时，每 7 天自动刷新一次。点击「刷新」可立即查看 CRM 已同步的数据。'
