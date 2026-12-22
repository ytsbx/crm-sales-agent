import { useEffect, useRef, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { Button, Toast } from '@douyinfe/semi-ui'
import { IconUpload } from '@douyinfe/semi-icons'
import { api } from '../../shared/api/client'
import { usePermissions } from '../../shared/hooks/permissions'
import type { Sku } from '../../shared/types'
import './product-photo-upload.css'

export function usePhotoAccess() {
  const { can } = usePermissions()
  return can('product:manage') && can('file:manage') && can('file:view') && can('product:view')
}

export function acceptsPhoto(sku: Sku, style?: string | null) {
  return Boolean(sku.jst_id && !sku.jst_bundle_code && style && !sku.source_image_url &&
    sku.sku_code && sku.crm_code !== null)
}

export default function ProductPhotoUpload({ sku, close }: { sku: Sku; close: () => void }) {
  const picker = useRef<HTMLInputElement>(null)
  const cache = useQueryClient()
  const [file, setFile] = useState<File>()
  const [preview, setPreview] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  useEffect(() => {
    if (!file) return
    const url = URL.createObjectURL(file)
    setPreview(url)
    return () => URL.revokeObjectURL(url)
  }, [file])
  function select(next?: File) {
    if (!next || busy) return
    setPreview('')
    setFile(undefined)
    if (!['image/jpeg','image/png','image/webp'].includes(next.type) || next.size > 10*1024*1024) {
      setError('请选择 10 MB 以内的 JPG、PNG 或 WebP 图片')
      return
    }
    setError('')
    setFile(next)
  }
  async function upload() {
    if (!file || busy || !preview) return
    setBusy(true)
    setError('')
    try {
      const form = new FormData()
      form.append('file', file)
      await api.post('/skus/' + sku.id + '/jst-photo', form, { params: { code: sku.sku_code }, timeout: 50000 })
      Toast.success('图片已同步到聚水潭')
      close()
    } catch (e) {
      setError(e instanceof Error ? e.message : '上传结果未确认，请核对聚水潭后再试')
    } finally {
      setBusy(false)
      for (const key of ['sku-overview', 'product-skus', 'product', 'products', 'sku-images']) {
        void cache.invalidateQueries({queryKey: [key]})
      }
    }
  }
  return <div className="product-photo-upload">
    <input ref={picker} type="file" hidden accept="image/jpeg,image/png,image/webp"
      onChange={e => { select(e.target.files?.[0]); e.target.value = '' }} />
    <button className="product-photo-picker" type="button" disabled={busy}
      onClick={() => picker.current?.click()} onDragOver={e => e.preventDefault()}
      onDrop={e => { e.preventDefault(); select(e.dataTransfer.files[0]) }}>
      {preview ? <>
        <img src={preview} alt="待上传商品图" onError={() => {
          setPreview(''); setFile(undefined); setError('图片无法预览，请重新选择')
        }}/>
        <span>重新选择</span>
      </> : <>
        <IconUpload size="extra-large" />
        <strong>点击选择图片，或将图片拖到这里</strong>
        <span>JPG、PNG、WebP · 最大 10 MB</span>
      </>}
    </button>
    {error && <div role="alert">{error}</div>}
    <div className="product-photo-submit">
      <span>图片将公开，仅用于当前规格，不替换款式主图。</span>
      <Button theme="outline" disabled={!preview} loading={busy} onClick={() => void upload()}>上传图片</Button>
    </div>
  </div>
}
