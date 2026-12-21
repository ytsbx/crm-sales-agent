import { useState } from 'react'
import { Button, Modal, Select, Toast } from '@douyinfe/semi-ui'
import { useQueryClient } from '@tanstack/react-query'
import { api } from '../../shared/api/client'
import { usePermissions } from '../../shared/hooks/permissions'
import type { SkuOverviewQuery } from '../../shared/api/product'

type Preview = { rows: number; changed: number; cleared: number }

export default function SkuSheetActions({ filters }: { filters: SkuOverviewQuery }) {
  const { can } = usePermissions()
  const cache = useQueryClient()
  const [open, setOpen] = useState(false)
  const [busy, setBusy] = useState(false)
  const [file, setFile] = useState<File>()
  const [replace, setReplace] = useState(false)
  const [preview, setPreview] = useState<Preview>()
  const [error, setError] = useState('')
  const reset = () => { setPreview(undefined); setError('') }
  const download = async () => {
    const params = new URLSearchParams({ export_xlsx: 'true' })
    Object.entries(filters).forEach(([key, value]) => {
      if (value) params.set(key, String(value))
    })
    setBusy(true)
    try {
      await api.download('/skus/overview?' + params, 'SKU包装维护.xlsx')
    } catch { Toast.error('导出失败，请稍后重试') }
    finally { setBusy(false) }
  }
  const upload = async () => {
    if (!file || busy) return
    const form = new FormData()
    form.append('file', file)
    setBusy(true)
    setError('')
    try {
      const result = await api.upload<Preview>(`/skus/packaging/import?replace=${replace}&apply=${!!preview}`, form)
      if (!preview) setPreview(result)
      else {
        Toast.success(`已更新 ${result.changed} 个 SKU`)
        setOpen(false)
        void cache.invalidateQueries()
      }
    } catch (err) {
      setPreview(undefined)
      setError(err instanceof Error ? err.message : '导入失败，请检查文件')
    } finally { setBusy(false) }
  }
  return <>
    <Button disabled={busy} onClick={download}>导出筛选结果</Button>
    {can('product:manage') && <Button disabled={busy} onClick={() => {
      reset(); setFile(undefined); setReplace(false); setOpen(true)
    }}>导入包装资料</Button>}
    {open && <Modal visible title="导入包装资料" onCancel={() => { if (!busy) setOpen(false) }}
      okText={preview ? '确认更新' : '检查文件'} onOk={upload} confirmLoading={busy}
      okButtonProps={{ disabled: !file || preview?.changed === 0 }}>
      <div style={{display:'grid', gap:16}}>
        <span>只更新表内商品的内外箱长宽高（cm）和装箱数。其余列仅供核对。</span>
        <input type="file" accept=".xlsx" disabled={busy} onChange={e => { reset(); setFile(e.target.files?.[0]) }} />
        <Select disabled={busy} value={replace ? 'replace' : 'partial'} onChange={v => { reset(); setReplace(v === 'replace') }}
          optionList={[{value:'partial', label:'部分更新 · 空白保留原值'}, {value:'replace', label:'全量替换 · 清空表内留白的包装字段'}]} />
        {preview && <strong>共 {preview.rows} 行，更新 {preview.changed} 个 SKU，清空 {preview.cleared} 个字段</strong>}
        {error && <span role="alert" style={{color:'var(--semi-color-danger)'}}>{error}</span>}
      </div>
    </Modal>}
  </>
}
