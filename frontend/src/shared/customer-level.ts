/** 筛选/规则用 UNRATED；写入客户档案时转换为 null。 */
export const UNRATED = 'UNRATED'
export const UNRATED_OPTION = { value: UNRATED, label: '未分级' }
export const customerLevelValue = (value?: string | null) => value || UNRATED
export const customerLevelPayload = (value: unknown) => value === UNRATED || !value ? null : String(value)
const LEVEL_NAMES: Record<string, string> = { A: '核心', B: '重要', C: '一般', D: '一般' }

export const customerLevelLabel = (value?: string | null) =>
  !value || value === UNRATED ? '未分级' : LEVEL_NAMES[value] ?? value

export const customerRuleLevelLabel = (value: string) =>
  value === 'D' ? '一般（旧规则）' : customerLevelLabel(value)

export function withCurrentCustomerLevel(
  levels: { code: string; label: string }[] | undefined,
  current?: string | null,
) {
  const options = (levels ?? []).map(({ code, label }) => ({ value: code, label }))
  if (current && current !== UNRATED && !options.some((option) => option.value === current)) {
    options.push({ value: current, label: customerRuleLevelLabel(current) })
  }
  return options
}
