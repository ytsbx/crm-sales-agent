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
  amber: { bg: '#fdf0d9', fg: '#7d4a05', dot: '#e09616', bd: '#f0d19a' },
  red: { bg: '#fde8e6', fg: '#9f1a15', dot: '#f5222d', bd: '#f5c1bc' },
  blue: { bg: '#e6efff', fg: '#1747c2', dot: '#2f6df6', bd: '#bed3ff' },
  grey: { bg: '#f0f2f6', fg: '#525a68', dot: '#9aa0ab', bd: '#dde1e8' },
  /* 常态（待签、待处理）用中性蓝灰：琥珀底偏"土"（2026-12-07 主人否掉），
     但纯灰又和正文拉不开（主人说"没有区分度"）——所以留蓝的倾向、加深一档。 */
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
        maxWidth: '100%',
        padding: '1px 8px 1px 6px',
        borderRadius: 999,
        background: c.bg,
        /* 一圈极细的同色描边：只靠浅底，在白色行上会糊成"淡灰块"；
           用 inset 阴影而不是 border，行高一点都不会变。 */
        boxShadow: `inset 0 0 0 1px ${c.bd}`,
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
