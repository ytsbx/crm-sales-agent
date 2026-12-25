import { Tag } from '@douyinfe/semi-ui'

/**
 * 状态胶囊：基于 Semi Tag 的「浅底 + 深字」配色。
 *
 * 统一走 Semi 的 Tag 组件（DOM、尺寸、对齐都由组件库负责），
 * 只在 style 里覆盖这一档浅底深字的色值，保持台账里状态可分辨、又不抢正文。
 */
export type ChipTone = 'green' | 'amber' | 'red' | 'blue' | 'grey' | 'slate' | 'purple' | 'teal'

const CHIP: Record<ChipTone, { bg: string; fg: string; bd: string }> = {
  green: { bg: '#e8f7ee', fg: '#128c4a', bd: '#b4e4c6' },
  amber: { bg: '#fff4e5', fg: '#b25e09', bd: '#f4d4ac' },
  red: { bg: '#fdeceb', fg: '#c92a1f', bd: '#f5c2be' },
  blue: { bg: '#e8f0ff', fg: '#1f57c3', bd: '#c8dafb' },
  grey: { bg: '#f2f4f7', fg: '#5a6474', bd: '#e1e5ec' },
  slate: { bg: '#eef2f8', fg: '#3e5270', bd: '#d5dfee' },
  purple: { bg: '#f1edfe', fg: '#5b3fb5', bd: '#dacffa' },
  teal: { bg: '#e4f6f3', fg: '#0b7268', bd: '#b9e4dd' },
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
    <Tag
      size="small"
      className="crm-status-tag"
      style={{ backgroundColor: c.bg, color: c.fg, borderColor: c.bd }}
    >
      {label}
    </Tag>
  )
}