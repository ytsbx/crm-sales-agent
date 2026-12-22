/**
 * 图片墙（方案 §7「产品图片接通」的缩略图形态）。
 *
 * **产品与 SKU 两级共用**（2026-10-10 主人拍板 B 口径）：
 *   产品 = 概念/系列（名称、产品线、品牌、描述，没有物理属性）→ 挂**主图/系列图**；
 *   SKU  = 真实可售的货（编码、规格、颜色、材质、长宽高…）→ 挂**各型号实拍图**。
 * 所以组件本身不认识"产品"或"SKU"，只认 `businessType` + `businessId`，
 * 叫 `ImageGallery` 而不是 `ProductImageGallery` —— 后者用在 SKU 上会误导。
 *
 * 为什么单独做一个组件，而不是继续用通用的 `AttachmentPanel`：
 * `AttachmentPanel` 是**通用附件**表——什么文件都收（图片/PDF/Excel…），
 * 以"文件名 + 大小"的**列表**呈现。那适合"资料"（图纸、规格书、回款凭证），
 * 但产品图片要的是**一眼看到图**：以图为主、缩略图排开、点开看大图。
 * 两者的信息重心不同，混在一张表里既看不清图、也容易把图片和资料混为一谈。
 *
 * 数据完全复用既有文件中心（`/business/product/{id}/files` + `/files/{id}/preview`），
 * **没有新增后端接口、没有新增表** —— 图片本来就是附件，只是换个看法。
 *
 * 两个实现要点：
 *  1. **缩略图和预览都要走 blob**：`/files/{id}/preview` 需要 Authorization 头，
 *     不能直接塞进 `<img src>`。所以取回 blob 再 `createObjectURL`。
 *  2. **objectURL 必须 revoke**：否则 blob 一直留在内存里，翻几十张图就很明显。
 *     缩略图在卸载/列表变化时统一释放，预览大图单独释放（同 `AttachmentPanel`）。
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Button, Modal, Popconfirm, Spin, Toast } from '@douyinfe/semi-ui'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  deleteFile,
  fetchFilePreview,
  listBusinessFiles,
  uploadFile,
  type FileRow,
} from '../../shared/api/file'
import { usePermissions } from '../../shared/hooks/permissions'

interface Props {
  /** 业务对象类型，产品固定传 `product` */
  businessType: string
  businessId: number
  category?: string
  /**
   * 上传/删除要**目标模块自己的**写权限码（与后端 `access.py` 的映射一致）。
   * 不传就退回文件中心（`file:manage`），那会与后端口径不一致。
   */
  writePermission?: string
  readOnly?: boolean
  /** 单个文件大小上限（MB），仅用于文案与前置校验；后端还有一道 */
  maxSizeMb?: number
  /**
   * 外部同步图（如聚水潭）：只读展示在图片墙最前面。
   * 不混进 images 列表，避免被当成可删除、可改名的人工附件。
   */
  externalImageUrl?: string
  externalImageLabel?: string
  /**
   * 紧凑模式：不显示顶部说明和上传按钮，改在网格末尾放一块「上传图片」方块。
   * 给「图片已经并进表单」的场景用，避免同一块区域上面压两行说明文字。
   */
  compact?: boolean
}

/** 只把图片挑出来：判据是 mime，不是扩展名（扩展名可以随便改） */
function isImage(row: FileRow): boolean {
  return (row.mime_type ?? '').toLowerCase().startsWith('image/')
}

function humanSize(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined) return '-'
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / 1024 / 1024).toFixed(2)} MB`
}

export default function ImageGallery({
  businessType,
  businessId,
  writePermission = 'product:manage',
  readOnly = false,
  maxSizeMb = 20,
  category,
  externalImageUrl,
  externalImageLabel = '聚水潭同步图',
  compact = false,
}: Props) {
  const { can } = usePermissions()
  const queryClient = useQueryClient()
  const canWrite = !readOnly && can('file:manage') && can(writePermission)
  const inputRef = useRef<HTMLInputElement>(null)

  //: 缩略图的 objectURL 缓存：fileId -> url。整批放/整批收，避免逐张泄漏。
  const [thumbs, setThumbs] = useState<Record<number, string>>({})
  const [thumbFailed, setThumbFailed] = useState<Record<number, boolean>>({})
  const [uploading, setUploading] = useState(false)
  //: 大图查看：{ 列表里的下标 }，null = 关闭。用下标而不是对象，方便左右翻。
  const [viewerIndex, setViewerIndex] = useState<number | null>(null)
  const [viewerResult, setViewerResult] = useState<{ fileId: number; url: string | null } | null>(null)
  const [viewerRetry, setViewerRetry] = useState(0)

  const query = useQuery({
    queryKey: ['business-files', businessType, businessId],
    queryFn: () => listBusinessFiles(businessType, businessId),
    enabled: Number.isFinite(businessId),
  })

  const images = useMemo(() => (query.data ?? []).filter((row) => isImage(row) && (!category || (row.category ?? 'real_photo') === category)), [query.data, category])
  const imagesKey = useMemo(() => images.map((r) => r.id).join(','), [images])
  const viewerTarget = viewerIndex === null ? undefined : images[viewerIndex]
  const viewerFileId = viewerTarget?.id
  const viewerPreview = viewerResult?.fileId === viewerFileId ? viewerResult : null

  const openPreview = (index: number | null) => {
    setViewerResult(null)
    setViewerIndex(index)
  }

  const refresh = useCallback(() => {
    // 图库明细、SKU 列表的批量缩略图使用独立缓存。
    return Promise.all([
      queryClient.invalidateQueries({ queryKey: ['business-files', businessType, businessId] }),
      queryClient.invalidateQueries({ queryKey: ['sku-images'] }),
      ...(category === 'sku_display' ? [queryClient.invalidateQueries({ queryKey: ['sku-overview'] })] : []),
    ])
  }, [queryClient, businessType, businessId, category])

  // 整批取缩略图。用 `cancelled` 挡住"取到一半列表变了"时把旧 url 写回去。
  useEffect(() => {
    let cancelled = false
    const created: string[] = []
    const ids = imagesKey ? imagesKey.split(',').map(Number) : []
    if (ids.length === 0) {
      setThumbs({})
      return
    }
    void (async () => {
      const next: Record<number, string> = {}
      const failed: Record<number, boolean> = {}
      await Promise.all(
        ids.map(async (id) => {
          try {
            const { blob } = await fetchFilePreview(id)
            if (cancelled) return
            const url = window.URL.createObjectURL(blob)
            created.push(url)
            next[id] = url
          } catch {
            failed[id] = true
          }
        }),
      )
      if (cancelled) {
        created.forEach((u) => window.URL.revokeObjectURL(u))
        return
      }
      setThumbs(next)
      setThumbFailed(failed)
    })()
    return () => {
      cancelled = true
      created.forEach((u) => window.URL.revokeObjectURL(u))
    }
  }, [imagesKey])

  // 大图同样走 blob；切换/关闭时释放上一张
  useEffect(() => {
    if (viewerFileId === undefined) return
    let cancelled = false
    let previewUrl: string | undefined
    void (async () => {
      try {
        const { blob } = await fetchFilePreview(viewerFileId)
        if (cancelled) return
        previewUrl = window.URL.createObjectURL(blob)
        setViewerResult({ fileId: viewerFileId, url: previewUrl })
      } catch {
        if (!cancelled) setViewerResult({ fileId: viewerFileId, url: null })
      }
    })()
    return () => {
      cancelled = true
      if (previewUrl) window.URL.revokeObjectURL(previewUrl)
    }
  }, [viewerFileId, viewerRetry])

  const removeMutation = useMutation({
    mutationFn: (fileId: number) => deleteFile(fileId),
    onSuccess: () => {
      Toast.success('图片已删除')
      void refresh()
    },
    onError: (error: unknown) =>
      Toast.error(error instanceof Error ? error.message : '删除失败'),
  })

  const handleFiles = async (files: FileList | null) => {
    if (!files || files.length === 0) return
    const list = Array.from(files)
    const tooBig = list.filter((f) => f.size > maxSizeMb * 1024 * 1024)
    if (tooBig.length > 0) {
      Toast.warning(`单个文件不能超过 ${maxSizeMb} MB：${tooBig.map((f) => f.name).join('、')}`)
      return
    }
    const notImage = list.filter((f) => !f.type.startsWith('image/'))
    if (notImage.length > 0) {
      // 文案说清"这里只收图片"，避免有人把 PDF 传进来以为也能显示
      Toast.warning(`这里只收图片（jpg / png / webp / gif）：${notImage.map((f) => f.name).join('、')}`)
      return
    }
    setUploading(true)
    let uploaded = 0
    try {
      for (const file of list) {
        await uploadFile(file, { businessType, businessId, category })
        uploaded += 1
      }
      Toast.success(`已上传 ${uploaded} 张图片`)
    } catch (error) {
      if (uploaded > 0) {
        Toast.warning(`已上传 ${uploaded} 张，${list.length - uploaded} 张未确认。请核对列表后再补传`)
      } else {
        Toast.error(error instanceof Error ? error.message : '上传失败')
      }
    } finally {
      try {
        await refresh()
      } finally {
        setUploading(false)
      }
    }
  }

  const step = (delta: number) => {
    if (viewerIndex === null || images.length === 0) return
    openPreview((viewerIndex + delta + images.length) % images.length)
  }

  // 紧凑模式把上传入口变成网格里的一块方块：不再在图片上方压一行说明，
  // 用户看到「+ 上传图片」就知道往哪儿传，格式限制放进 title 里。
  const uploadTile = compact && canWrite ? (
    <button
      type="button"
      className="image-gallery-upload-tile"
      onClick={() => inputRef.current?.click()}
      disabled={uploading}
      title={`支持 jpg / png / webp / gif，单张不超过 ${maxSizeMb} MB；上传后立即生效`}
    >
      <span className="image-gallery-upload-plus" aria-hidden>
        {uploading ? <Spin size="small" /> : '+'}
      </span>
      <span className="image-gallery-upload-label">{uploading ? '上传中…' : '上传图片'}</span>
    </button>
  ) : null

  return (
    <div>
      <div
        style={{
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          gap: 12,
          marginBottom: compact ? 0 : 12,
        }}
      >
        {!compact && !readOnly && (
          <div style={{ color: 'var(--crm-text-3)', fontSize: 12 }}>
            这里只收图片（jpg / png / webp / gif），单张不超过 {maxSizeMb} MB；
            规格书、图纸等资料请到产品详情页的「图片资料」上传
          </div>
        )}
        {canWrite && (
          <>
            <input
              ref={inputRef}
              type="file"
              accept="image/*"
              multiple
              style={{ display: 'none' }}
              onChange={(event) => {
                void handleFiles(event.target.files)
                // 清空 value：否则连续选同一个文件不会再触发 onChange
                event.target.value = ''
              }}
            />
            {!compact && (
              <Button
                theme="outline"
                type="primary"
                loading={uploading}
                onClick={() => inputRef.current?.click()}
              >
                上传图片
              </Button>
            )}
          </>
        )}
      </div>

      {query.isError && (
        <div role="alert">
          图片加载失败
          <Button size="small" theme="borderless" loading={query.isFetching}
            onClick={() => void query.refetch()}>重试</Button>
        </div>
      )}
      {query.isError && images.length === 0 && !externalImageUrl ? null : query.isLoading && !externalImageUrl ? (
        <div style={{ padding: 24, textAlign: 'center' }}>
          <Spin />
        </div>
      ) : compact && images.length === 0 && !externalImageUrl ? (
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 12 }}>
          {uploadTile}
        </div>
      ) : images.length === 0 && !externalImageUrl ? (
        <div
          style={{
            padding: '28px 12px',
            textAlign: 'center',
            color: 'var(--crm-text-3)',
            border: '1px dashed var(--crm-outline)',
            borderRadius: 6,
          }}
        >
          暂无产品图片
          {canWrite ? '，请上传图片' : ''}
        </div>
      ) : (
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 12 }}>
          {externalImageUrl && (
            <div
              style={{
                width: 132,
                border: '1px solid var(--crm-outline)',
                borderRadius: 6,
                overflow: 'hidden',
                background: 'var(--crm-surface-2, transparent)',
              }}
            >
              <div style={{ height: 132, position: 'relative', display: 'flex', alignItems: 'center', justifyContent: 'center', background: 'rgba(0,0,0,0.03)' }}>
                <img
                  src={externalImageUrl}
                  alt={externalImageLabel}
                  referrerPolicy="no-referrer"
                  style={{ width: '100%', height: '100%', objectFit: 'contain' }}
                />
                <span style={{
                  position: 'absolute', left: 6, top: 6, padding: '1px 6px',
                  borderRadius: 999, background: 'rgba(0,0,0,0.55)', color: '#fff', fontSize: 10,
                }}>聚水潭</span>
              </div>
              <div style={{ padding: '6px 8px', fontSize: 12 }}>
                <div style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }} title={externalImageLabel}>
                  {externalImageLabel}
                </div>
                <div style={{ color: 'var(--crm-text-3)' }}>只读</div>
              </div>
            </div>
          )}
          {images.map((row, index) => (
            <div
              key={row.id}
              style={{
                width: 132,
                border: '1px solid var(--crm-outline)',
                borderRadius: 6,
                overflow: 'hidden',
                background: 'var(--crm-surface-2, transparent)',
              }}
            >
              <div
                role="button"
                tabIndex={0}
                title={`${row.file_name}（${humanSize(row.size)}）`}
                onClick={() => openPreview(index)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' || e.key === ' ') openPreview(index)
                }}
                style={{
                  height: 132,
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'center',
                  cursor: 'zoom-in',
                  background: 'rgba(0,0,0,0.03)',
                }}
              >
                {thumbs[row.id] ? (
                  <img
                    src={thumbs[row.id]}
                    alt={row.file_name}
                    style={{ width: '100%', height: '100%', objectFit: 'cover' }}
                  />
                ) : thumbFailed[row.id] ? (
                  <span style={{ color: 'var(--crm-error)', fontSize: 12 }}>加载失败</span>
                ) : (
                  <Spin />
                )}
              </div>
              <div style={{ padding: '6px 8px', fontSize: 12 }}>
                <div
                  style={{
                    overflow: 'hidden',
                    textOverflow: 'ellipsis',
                    whiteSpace: 'nowrap',
                  }}
                  title={row.file_name}
                >
                  {row.file_name}
                </div>
                <div
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'space-between',
                    color: 'var(--crm-text-3)',
                  }}
                >
                  <span>{humanSize(row.size)}</span>
                  {canWrite && (
                    <Popconfirm
                      title="删除这张图片？"
                      content="删除后不可恢复"
                      onConfirm={() => removeMutation.mutate(row.id)}
                    >
                      <span
                        style={{ color: 'var(--crm-error)', cursor: 'pointer' }}
                        role="button"
                        tabIndex={0}
                        onKeyDown={(e) => {
                          if (e.key === 'Enter') removeMutation.mutate(row.id)
                        }}
                      >
                        删除
                      </span>
                    </Popconfirm>
                  )}
                </div>
              </div>
            </div>
          ))}
          {uploadTile}
        </div>
      )}

      <Modal
        title={
          viewerTarget && viewerIndex !== null
            ? `${viewerTarget.file_name}（${viewerIndex + 1}/${images.length}）`
            : '产品图片'
        }
        visible={Boolean(viewerTarget)}
        onCancel={() => openPreview(null)}
        footer={
          images.length > 1 ? (
            <div style={{ display: 'flex', justifyContent: 'center', gap: 8 }}>
              <Button onClick={() => step(-1)}>上一张</Button>
              <Button onClick={() => step(1)}>下一张</Button>
            </div>
          ) : null
        }
        width={900}
        bodyStyle={{ padding: 12 }}
      >
        <div style={{ minHeight: 200, textAlign: 'center' }}>
          {viewerTarget && (viewerPreview === null ? <Spin /> : viewerPreview.url ? (
            <img
              src={viewerPreview.url}
              alt={viewerTarget.file_name}
              style={{ maxWidth: '100%', maxHeight: '68vh', borderRadius: 4 }}
            />
          ) : (
            <div role="alert">
              图片加载失败
              <Button size="small" theme="borderless" onClick={() => {
                setViewerResult(null)
                setViewerRetry((retry) => retry + 1)
              }}>重试</Button>
            </div>
          ))}
        </div>
      </Modal>
    </div>
  )
}
