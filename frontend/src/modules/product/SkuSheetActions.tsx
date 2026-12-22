import ProductSourceTip from './ProductSourceTip'
import { useRef, useState } from 'react'
import { Button, Modal, Toast } from '@douyinfe/semi-ui'
import { useQueryClient } from '@tanstack/react-query'
import { api } from '../../shared/api/client'
import { usePermissions } from '../../shared/hooks/permissions'
import type { SkuOverviewQuery } from '../../shared/api/product'

import { IconFile, IconUpload } from '@douyinfe/semi-icons'
import './sku-sheet.css'

type Preview = {
  rows: number; changed: number; filled: number; overwritten: number
  details: [string, string, number | null, number][]
}

export default function SkuSheetActions({ filters }: { filters: SkuOverviewQuery }) {
  const { can } = usePermissions()
  const cache = useQueryClient()
  const [open, setOpen] = useState(false)
  const [busy, setBusy] = useState(false)
  const [file, setFile] = useState<File>()
  const [preview, setPreview] = useState<Preview>()
  const [error, setError] = useState('')
  const picker = useRef<HTMLInputElement>(null)
  const [page, setPage] = useState(0)
  const reset = () => { setPage(0); setPreview(undefined); setError('') }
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
      const result = await api.upload<Preview>(`/skus/packaging/import?apply=${!!preview}`, form)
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
    {can('product:view') && <Button disabled={busy} onClick={() => {
      reset(); setFile(undefined); setOpen(true)
    }}>导入包装资料</Button>}
    {open && <Modal visible title="导入包装资料" width="min(560px, 94vw)"
      onCancel={() => { if (!busy) setOpen(false) }}
      okText={preview ? preview.changed ? `确认更新 ${preview.changed} 个 SKU` : '无需更新' : '预览变更'}
      onOk={upload} confirmLoading={busy}
      okButtonProps={{ disabled: !file || preview?.changed === 0, type: 'primary' }}>
      <div className="sku-sheet">
        <p>请用「导出筛选结果」的 Excel，只填写内箱和外箱的长、宽、高（厘米）及装箱数。请保留商品编码和包装版本。<br />聚水潭维护的字段只读 <ProductSourceTip /></p>
        <input ref={picker} hidden type="file" accept=".xlsx" disabled={busy} onChange={e => {
          const next = e.target.files?.[0]
          if (!next) return
          reset()
          setFile(undefined)
          e.target.value = ''
          if (!/\.xlsx$/i.test(next.name) || next.size > 8000000) {
            setError('请选择不超过 8 MB 的 .xlsx 文件')
            return
          }
          setFile(next)
        }} />
        <button type="button" disabled={busy} className="sku-sheet-file" onClick={() => picker.current?.click()}>
          {file ? <IconFile size="large" /> : <IconUpload size="large" />}
          <span><strong>{file?.name ?? '选择 Excel 文件'}</strong>
            <small>{file ? '点击更换文件' : '.xlsx · 最大 8 MB · 最多 10,000 行'}</small>
          </span>
        </button>
        <p><strong>有值更新，空白保留。</strong>如需清空，请在产品中心逐项修改。</p>
        {preview && <section aria-live="polite">
          <strong>{preview.rows} 行中有 {preview.changed} 个 SKU 变更</strong>
          {preview.changed > 0 && <>
            <p>补填 {preview.filled} 项　修改 {preview.overwritten} 项</p>
            <table>
              <thead><tr><th>商品编码</th><th>字段</th><th>原值</th><th>更新后</th></tr></thead>
              <tbody>{preview.details.slice(page*5, page*5+5).map(([code,label,old,next]) =>
                <tr key={code+label}><td>{code}</td><td>{label}</td><td>{old ?? '—'}</td><td>{next}</td></tr>
              )}</tbody>
            </table>
            {preview.details.length > 5 && <nav>
              <Button size="small" disabled={!page} onClick={() => setPage(page-1)}>上一页</Button>
              {page+1} / {Math.ceil(preview.details.length/5)}
              <Button size="small" disabled={(page+1)*5 >= preview.details.length} onClick={() => setPage(page+1)}>下一页</Button>
            </nav>}
          </>}
        </section>}
        {error && <b role="alert">{error}</b>}
      </div>
    </Modal>}
  </>
}
