/**
 * 「柔色底 + 深色字」的状态胶囊。
 *
 * 台账原来用 `StatusDot`（6px 圆点 + 黑字）：一屏十三行，"待签草稿"全是灰点，
 * 扫过去分不出状态（2026-12-07 主人说"颜色能不能丰富一点，只有蓝黑灰吗"）。
 * 但也不能回到整块 Semi Tag 的彩色底 —— 那会变成色块墙，眼睛先被颜色吃掉。
 *
 * 折中：**浅底 + 深字**。底色的彩度压到 6% 左右，白底上仍看得出颜色，
 * 但不会比正文更抢眼；文字用同色系深色，保证对比度够读。
 */
export type ChipTone = 'green' | 'amber' | 'red' | 'blue' | 'grey' | 'slate' | 'purple' | 'teal'

const CHIP: Record<ChipTone, { bg: string; fg: string; dot: string }> = {
  green: { bg: '#e9f7ee', fg: '#146c40', dot: '#00b42a' },
  amber: { bg: '#fdf4e2', fg: '#8a5506', dot: '#e09616' },
  red: { bg: '#fdeceb', fg: '#a5211b', dot: '#f5222d' },
  blue: { bg: '#eaf1fe', fg: '#1f4fa8', dot: '#2f6df6' },
  grey: { bg: '#f1f3f6', fg: '#59606e', dot: '#9aa0ab' },
  /* 常态（待签、待处理）用中性蓝灰，不用琥珀：
     琥珀底在白色台账上偏"土"，而"待签草稿"本来就是大多数行，不该抢眼。
     需要跳出来的只有"已签署/作废"这类少数态。 */
  slate: { bg: '#eef2f8', fg: '#41506a', dot: '#7b8ca6' },
  purple: { bg: '#f2e9fe', fg: '#5b21b6', dot: '#8b5cf6' },
  teal: { bg: '#e2f5f2', fg: '#0b6157', dot: '#0d9488' },
}

export default function StatusChip({
  label,
  tone = 'grey',
}: {
  label: string
  tone?: ChipTone
}) {
  const c = CHIP[tone] ?? CHIP.grey
  return (
    <span
      style={{
        display: 'inline-flex',
        alignItems: 'center',
        gap: 5,
        maxWidth: '100%',
        padding: '1px 8px 1px 6px',
        borderRadius: 999,
        background: c.bg,
        color: c.fg,
        fontSize: 12,
        lineHeight: '18px',
        fontWeight: 500,
        whiteSpace: 'nowrap',
      }}
    >
      <span
        style={{
          width: 5,
          height: 5,
          borderRadius: '50%',
          flexShrink: 0,
          background: c.dot,
        }}
      />
      {label}
    </span>
  )
}
