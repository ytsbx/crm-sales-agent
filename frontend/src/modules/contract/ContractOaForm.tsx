import { useEffect, useRef, useState, type ReactNode } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Button, Cascader, Input, Select, TextArea, Toast } from '@douyinfe/semi-ui'
import { api } from '../../shared/api/client'
import type { ContractOaDefinition, ContractOaField } from '../../shared/api/contract'
import { uploadFile } from '../../shared/api/file'
import { optionMatcher } from '../../shared/components/optionMatch'

import './contract-approval.css'

export function RequiredMark() {
  return <span className="contract-required" aria-label="必填" role="img">*</span>
}

function categoryTree(options: string[]) {
  const roots: { value: string; label: string; children?: { value: string; label: string }[] }[] = []
  for (const option of options) {
    const [group, name] = option.split(' / ')
    if (!name) {
      roots.push({ value: group, label: group })
      continue
    }
    let parent = roots.find(root => root.value === group)
    if (!parent) {
      parent = { value: group, label: group, children: [] }
      roots.push(parent)
    }
    parent.children?.push({ value: name, label: name })
  }
  return roots
}
export function contractOaVisibility(fields: ContractOaField[], fieldValues: Record<string, unknown>) {
  const definitions = new Map(fields.map(field => [field.id, field]))
  function visible(field: ContractOaField, trail = new Set<string>()): boolean {
    const rule = field.visible_when
    if (!rule) return true
    if (trail.has(field.id)) return false
    const parent = definitions.get(rule.field)
    return Boolean(parent && visible(parent, new Set([...trail, field.id])) &&
      rule.values.includes(String(fieldValues[rule.field] ?? '')))
  }
  return visible
}

export function missingContractOaField(fields: ContractOaField[], values: Record<string, unknown>) {
  const visible = contractOaVisibility(fields, values)
  return fields.find(field => {
    if (!field.required || field.readonly || !visible(field)) return false
    const value = values[field.id]
    if (field.editable_contact && Array.isArray(value) &&
        value.slice(1).some(row => typeof row?.name !== 'string' || !row.name.trim())) return true
    if (field.locked) return false
    if (field.id === 'contract_amount' && (values.amount_type ?? values.contract_amount_type) === '无金额') return false
    return value == null || (typeof value === 'string' && !value.trim()) || (Array.isArray(value) && !value.length)
  })
}

export default function ContractOaForm({ docId, values, onChange, onBusy, onMissing, onTemplateVersion }: { docId: number; values: Record<string, unknown>; onChange: (v: Record<string, unknown>) => void; onBusy: (busy: boolean) => void; onMissing: (label: string) => void; onTemplateVersion: (version: number | undefined) => void }) {
  const query = useQuery({ queryKey: ['contract-oa-form', docId], queryFn: () => api.get<ContractOaDefinition>(`/contract-documents/${docId}/oa-form`) })
  const [uploading, setUploading] = useState(false)
  const initialized = useRef(false)
  useEffect(() => {
    if (!query.data || query.isFetching || initialized.current) return
    initialized.current = true
    onTemplateVersion(query.data.expected_template_version)
    onChange(Object.fromEntries(query.data.fields.filter(field => (!field.locked || field.editable_contact) && query.data.defaults[field.id] !== undefined)
      .map(field => [field.id, query.data.defaults[field.id]])))
  }, [query.data, query.isFetching, onChange, onTemplateVersion])
  useEffect(() => {
    onBusy(query.isPending || query.isError || uploading || !initialized.current)
  }, [query.data, query.isFetching, query.isPending, query.isError, uploading, onBusy])
  const missing = query.data && missingContractOaField(query.data.fields, { ...query.data.defaults, ...values })
  useEffect(() => { onMissing(missing?.label ?? '') }, [missing?.label, onMissing])
  if (query.isPending) return <div>正在读取天初 OA 合同表单…</div>
  if (query.isError) return <div role="alert">{query.error.message}</div>
  return <ContractOaFields data={query.data} docId={docId} values={values} onChange={onChange} onUploadBusy={setUploading}
    templateLayout={query.data.fields.some(field => field.id === 'our_parties')} />
}

export function ContractOaFields({ data, docId, values, onChange, onUploadBusy, omitted = [], contactsOnly = false, templateLayout = false, controls, partyNames }: {
  data: ContractOaDefinition
  docId?: number
  values: Record<string, unknown>
  onChange: (values: Record<string, unknown>) => void
  onUploadBusy: (busy: boolean) => void
  omitted?: string[]
  contactsOnly?: boolean
  templateLayout?: boolean
  controls?: Record<string, ReactNode>
  partyNames?: Record<string, { value: string; onChange: (name: string) => void; disabled: boolean }>
}) {
  const [uploading, setUploading] = useState(false)
  const set = (id: string, value: unknown) => onChange({ ...values, [id]: value })
  const display = (v: unknown) => Array.isArray(v) ? v.map(row => typeof row === 'object' && row ? Object.values(row).join(' · ') : String(row)).join('；') : String(v ?? '')
  const visible = contractOaVisibility(data.fields, { ...data.defaults, ...values })
  const definitions = new Map(data.fields.map((field) => [field.id, field]))
  return <div style={{ display: 'grid', gridTemplateColumns: templateLayout ? 'minmax(0, 1fr)' : 'repeat(auto-fit, minmax(min(100%, 260px), 1fr))', gap: 16 }}>
    {data.fields.filter(field => ![...omitted, 'contract_biz_id', 'external_ref', 'request_id', 'trace_id'].includes(field.id)).map(field => {
      const applies = visible(field)
      if (templateLayout && !applies) return null
      const value = values[field.id] ?? data.defaults[field.id] ?? ''
      const wide = ['attachment', 'table'].includes(field.type) || field.multiline
      const condition = field.visible_when
      const conditionLabel = condition && definitions.get(condition.field)?.label
      const partyName = partyNames?.[field.id]
      return <div key={field.id} style={wide ? { gridColumn: '1 / -1' } : undefined}>
        <div style={{ fontWeight: 500, marginBottom: 7 }}>{field.label}{applies && field.required && <RequiredMark />}</div>
        {!applies ? <div style={{ color: 'var(--crm-text-3)', fontSize: 12, lineHeight: 1.6 }}>
          {condition && conditionLabel ? `「${conditionLabel}」为${condition.values.map(option => `「${option}」`).join('或')}时适用` : '当前不适用'}
        </div>
          : controls?.[field.id] ?? (field.type === 'table' && field.columns && Array.isArray(value) ? <div style={{ display: 'grid', gap: 12 }}>
          {value.map((row, index) => {
            const primary = index === 0 ? partyName : undefined
            const remove = () => {
              const rows = value.filter((_, rowIndex) => rowIndex !== index)
              if (primary) primary.onChange(String(rows[0]?.name ?? ''))
              set(field.id, rows)
            }
            return <div key={index} style={{ display: 'grid', gridTemplateColumns: templateLayout ? 'minmax(0, 1fr)' : 'repeat(auto-fit, minmax(140px, 1fr))', gap: 12 }}>
              {field.editable_contact && !contactsOnly && <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                <span>{field.label} {index + 1}</span>
                {value.length > 1 && (index > 0 || primary) && <Button theme="borderless" type="danger"
                  disabled={partyName?.disabled} aria-label={`删除${field.label} ${index + 1}`} onClick={remove}>删除</Button>}
              </div>}
              {field.columns!.filter(column => !contactsOnly || column.id === 'contact').map(column => {
                const editable = field.editable_contact && (column.id === 'contact' || (column.id === 'name' && index > 0))
                return <label key={column.id} style={{ display: 'grid', gap: 5 }}>
                  <span>{column.label}{column.required && <RequiredMark />}</span>
                  {primary && column.id === 'name' ? <Input value={primary.value}
                    disabled={primary.disabled} onChange={primary.onChange} />
                    : <Input readOnly={!editable} value={String(row[column.id] ?? '')}
                      onChange={next => set(field.id, value.map((party, rowIndex) =>
                        rowIndex === index ? { ...party, [column.id]: next } : party))} />}
                </label>
              })}
            </div>
          })}
          {field.editable_contact && !contactsOnly && <div>
            <Button theme="outline" disabled={value.length >= 100 || partyName?.disabled}
              onClick={() => set(field.id, [...value, { name: '', contact: '' }])}>＋ 添加{field.label}</Button>
          </div>}
        </div>
          : field.locked || field.readonly ? <Input readOnly value={display(value)} placeholder={field.type === 'serial' ? '提交后由天初 OA 自动生成' : '系统自动带入'} />
          : field.type === 'attachment' ? <div>
              <input type="file" multiple disabled={uploading} onChange={async event => {
                const files = Array.from(event.target.files ?? [])
                const ids: number[] = Array.isArray(value) ? value as number[] : []
                setUploading(true)
                onUploadBusy(true)
                try {
                  const results = await Promise.allSettled(files.map(file => uploadFile(file, docId ? { businessType: 'contract', businessId: docId, category: field.id } : undefined)))
                  const added = results.flatMap(item => item.status === 'fulfilled' ? [item.value.id] : [])
                  if (added.length) set(field.id, [...ids,...added])
                  const failed = files.filter((_,i)=>results[i].status==='rejected')
                  if (failed.length) Toast.error('已保留成功附件，请重新选择失败文件　'+failed.map(file=>file.name).join('、'))
                } catch (error) { Toast.error(error instanceof Error ? error.message : '上传失败') }
                finally { setUploading(false); onUploadBusy(false); event.target.value = '' }
              }} />
              <div style={{ fontSize: 12, color: 'var(--crm-text-3)', marginTop: 6 }}>已选 {Array.isArray(value) ? value.length : 0} 个附件</div>
            </div>
          : field.presentation === 'cascade' ? <Cascader aria-label={field.label} style={{ width: '100%' }} placeholder="请选择" showClear
              treeData={categoryTree(field.options ?? [])} value={typeof value === 'string' && value ? value.split(' / ') : []}
              onChange={selected => set(field.id, Array.isArray(selected) ? selected.join(' / ') : selected ?? '')} />
          : ['choice', 'multi_choice', 'user'].includes(field.type) ? <Select style={{ width: '100%' }} multiple={field.type === 'multi_choice'} showClear
              aria-label={field.label}
              filter={field.type === 'user' ? optionMatcher : undefined}
              placeholder={field.type === 'user' ? '输入姓名搜索' : '请选择'}
              value={value || undefined} onChange={v => set(field.id, v ?? '')}
              optionList={field.type === 'user' ? data.people.map(p => ({ value: p.id, label: p.name })) : (field.options ?? []).map(v => ({ value: v, label: v }))} />
          : field.type === 'date' ? <input type="date" style={{ width: '100%', padding: 8, border: '1px solid var(--crm-border)', borderRadius: 6 }} value={String(value)} onChange={e => set(field.id, e.target.value)}
              /* 2026-12-08 主人：点输入框任意位置就要弹日期面板。
                 原生 date input 只有点右侧小日历才弹，点文字区域仅聚焦。 */
              onClick={e => {
                const el = e.currentTarget as HTMLInputElement & { showPicker?: () => void }
                try { el.showPicker?.() } catch { /* 面板已打开或不支持 showPicker 时忽略 */ }
              }} />
          : field.multiline || field.id === 'contract_description' ? <TextArea value={String(value)} onChange={v => set(field.id, v)} />
          : <Input value={String(value)} onChange={v => set(field.id, v)} />)}
        {field.help_text && <small style={{ color: 'var(--crm-text-3)', whiteSpace: 'pre-line' }}>{field.help_text}</small>}
      </div>
    })}
  </div>
}
