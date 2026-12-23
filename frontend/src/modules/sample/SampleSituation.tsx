import { Input, Select } from '@douyinfe/semi-ui'

const options = ['首次设计新品', '设计更改', '客户首次要求', '客户更改', '其他'].map(value => ({ value, label: value }))

export function SampleSituation({value = '', onChange, disabled}: {
  value?: string; onChange: (value: string) => void; disabled?: boolean
}) {
  const other = value === '其他' || value.startsWith('其他：')
  return <div style={{display: 'grid', gap: 8, minWidth: 170}}>
    <Select style={{width: '100%'}} placeholder="样品情况" disabled={disabled}
      optionList={options} value={other ? '其他' : value || undefined}
      onSelect={v => onChange(v === '其他' && other ? value : String(v ?? ''))} />
    {other && <Input aria-label="具体样品情况" disabled={disabled} maxLength={29}
      placeholder="请填写具体样品情况" value={value.slice(3)}
      onChange={v => onChange(v.trim() ? '其他：' + v.trimStart() : '其他')} />}
  </div>
}
