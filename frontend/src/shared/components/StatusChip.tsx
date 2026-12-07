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

const CHIP: Record<ChipTone, { bg: string; fg: string; dot: string; bd: string }> = {
  green: { bg: '#e3f7ea', fg: '#0f6b38', dot: '#00b42a', bd: '#b3e3c4' },
  amber: { bg: '#fdf5e6', fg: '#8a5a0b', dot: '#e09616', bd: '#f2ddb8' },
  red: { bg: '#fde8e6', fg: '#9f1a15', dot: '#f5222d', bd: '#f5c1bc' },
  blue: { bg: '#e6efff', fg: '#1747c2', dot: '#2f6df6', bd: '#bed3ff' },
  grey: { bg: '#f0f2f6', fg: '#525a68', dot: '#9aa0ab', bd: '#dde1e8' },
  /* 中性蓝灰留一份备选；待签现在走 amber（主人："别就只会蓝色"）。 */
  slate: { bg: '#e8eef9', fg: '#37476a', dot: '#6b82a8', bd: '#cfdbf0' },
  purple: { bg: '#f0e8fe', fg: '#52209c', dot: '#8b5cf6', bd: '#ddc9fb' },
  teal: { bg: '#ddf4f0', fg: '#0a5a50', dot: '#0d9488', bd: '#b3e3dc' },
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
        /* 不能写 maxWidth:100%：列宽不足时它会把这颗胶囊压得比内容还窄，
           右端圆角被 td 的 overflow 裁掉，看着"框没把字框住"。宽度交给内容自己撑。 */
        flexShrink: 0,
        /* 上下 3px、左右 9px：12px 的字在 22px 高的胶囊里上下各留 3px，
           字不会贴到圆角上（2026-12-07 主人："这个框没有把字框住"）。 */
        padding: '3px 9px 3px 7px',
        borderRadius: 999,
        background: c.bg,
        /* 真实 border 而不是 inset 阴影：inset 在 999 半径的胶囊上，
           上下两段描边会被渲染到元素亚像素边界外，看着像"只有左右有框"。 */
        border: `1px solid ${c.bd}`,
        boxSizing: 'border-box',
        color: c.fg,
        fontSize: 12,
        lineHeight: '16px',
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
