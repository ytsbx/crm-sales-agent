/**
 * 新品洞察的「参考图」：从"贴链接"改成"直接放图片"（2026-12-03 主人要求）。
 *
 * 为什么不用 `<img src="/api/v1/files/1/preview">`：
 * 附件预览接口要 `Authorization` 头，而 `<img>` 带不了请求头。所以和
 * `ImageGallery`/`AttachmentPanel` 一样，先用 `fetchFilePreview` 取 blob，
 * 再 `URL.createObjectURL` 给 `<img>` 用；卸载时 revoke，避免翻几十张图后内存不释放。
 *
 * 图片存在哪：`product_insights.images` 这一列本来就是 `list[str]`，
 * 以前存的是外部 http 链接（一行一个）。现在多一种条目：`file:<文件id>`，
 * 指向上传中心的文件记录。两种混存，历史数据不用迁移：
 *  - `file:12`  → 上传中心的第 12 个文件（本系统自己的图，走后端鉴权）
 *  - `https://…` → 老数据/外部引用，浏览器直连
 *
 * 为什么不把图片挂成"业务的附件"（business_files）：
 * 洞察是"新建时还没有 id"的表单，要先建单才能拿到业务 id 再上传，
 * 中间任何一步失败都会留下半条记录；而且 insights 没有登记进
 * `BUSINESS_PERMISSIONS`，那样改要动权限口径。存 `file:<id>` 不动权限、
 * 不动建单时序，表单里选完图就能立刻看到缩略图。
 */
import { useEffect, useRef, useState } from 'react'
import { Modal, Spin, Toast } from '@douyinfe/semi-ui'
import { fetchFilePreview, uploadFile } from '../../shared/api/file'
import { isSafeExternalUrl } from '../../shared/safe-url'
import { usePermissions } from '../../shared/hooks/permissions'

/** 单张图片上限（与后端上传口径一致，前端先拦一次给可读提示） */
const MAX_MB = 10
/** 一条洞察最多几张：够说明方向即可，多了表格里放不下、评审时也看不过来 */
const MAX_COUNT = 6

const FILE_TOKEN = /^file:(\d{1,19})$/

export function fileToken(fileId: number): string {
  return `file:${fileId}`
}

export function tokenFileId(src: string): number | null {
  const matched = FILE_TOKEN.exec((src ?? '').trim())
  return matched ? Number(matched[1]) : null
}

/**
 * 把一个条目变成能塞进 `<img src>` 的地址。
 * `file:` 走鉴权接口取 blob；http/https 直接用；其它（历史脏数据）返回 null 不渲染。
 */
export function useImageUrl(src: string): { url: string | null; failed: boolean } {
  const [result, setResult] = useState<{src: string; url: string | null} | null>(null)
  const id = tokenFileId(src)
  useEffect(() => {
    if (id === null) return
    let cancelled = false
    let created: string | null = null
    void fetchFilePreview(id)
      .then(({ blob }) => {
        if (cancelled) return
        created = URL.createObjectURL(blob)
        setResult({src, url: created})
      })
      .catch(() => {
        if (!cancelled) setResult({src, url: null})
      })
    return () => {
      cancelled = true
      if (created) URL.revokeObjectURL(created)
    }
  }, [id, src])

  if (id === null) return {url: isSafeExternalUrl(src) ? src : null, failed: !!src && !isSafeExternalUrl(src)}
  if (result?.src !== src) return {url: null, failed: false}
  return {url: result.url, failed: result.url === null}
}

function Thumb({ src, size, onClick }: { src: string; size: number; onClick?: () => void }) {
  const { url, failed } = useImageUrl(src)
  return (
    <div
      onClick={onClick}
      style={{
        width: size,
        height: size,
        borderRadius: 8,
        overflow: 'hidden',
        background: 'var(--crm-surface-low)',
        border: '1px solid rgba(15, 23, 42, .08)',
        display: 'grid',
        placeItems: 'center',
        cursor: onClick ? 'zoom-in' : 'default',
        flex: 'none',
      }}
    >
      {url ? (
        <img src={url} alt="参考图" style={{ width: '100%', height: '100%', objectFit: 'cover' }} />
      ) : (
        <span style={{ fontSize: 11, color: 'var(--crm-text-3)' }}>{failed ? '无法加载' : '加载中'}</span>
      )}
    </div>
  )
}

/** 列表里的一排小缩略图：最多 max 张，多的折成「+N」 */
export function InsightImageThumbs({
  images,
  max = 3,
  size = 34,
}: {
  images?: string[] | null
  max?: number
  size?: number
}) {
  const [preview, setPreview] = useState<string | null>(null)
  const list = (images ?? []).filter(Boolean)
  if (list.length === 0) return null
  const shown = list.slice(0, max)
  const rest = list.length - shown.length
  return (
    <div style={{ display: 'inline-flex', gap: 6, alignItems: 'center' }}>
      {shown.map((src) => (
        <Thumb key={src} src={src} size={size} onClick={() => setPreview(src)} />
      ))}
      {rest > 0 && <span style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>+{rest}</span>}
      <ImagePreview src={preview} onClose={() => setPreview(null)} />
    </div>
  )
}

function ImagePreview({ src, onClose }: { src: string | null; onClose: () => void }) {
  // ⚠️ `failed` 必须处理：取不到图（没有 file:view、文件丢了）时不能一直转圈，
  // 那样用户只会以为页面卡死。缩略图那边早就区分了"加载中/无法加载"，大图漏了。
  const { url, failed } = useImageUrl(src ?? '')
  return (
    <Modal
      visible={Boolean(src)}
      onCancel={onClose}
      footer={null}
      width={720}
      title="参考图"
      style={{ maxWidth: 'calc(100vw - 48px)' }}
    >
      <div style={{ display: 'grid', placeItems: 'center', minHeight: 200 }}>
        {url ? (
          <img src={url} alt="参考图" style={{ maxWidth: '100%', maxHeight: '72vh', borderRadius: 10 }} />
        ) : failed ? (
          <span style={{ color: 'var(--crm-text-3)', fontSize: 13 }}>无法加载这张参考图</span>
        ) : (
          <Spin />
        )}
      </div>
    </Modal>
  )
}

/**
 * 表单里的图片编辑器：一排方格子 + 一个虚线「添加图片」。
 * 选中文件立刻上传（而不是等保存），因为要先拿到文件 id 才能写进 `images`；
 * 上传失败只提示那一张，不影响已经传好的。
 */
export function InsightImageEditor({
  value,
  onChange,
  disabled,
}: {
  value: string[]
  onChange: (next: string[]) => void
  disabled?: boolean
}) {
  const { can } = usePermissions()
  const canUpload = can('file:manage')
  const inputRef = useRef<HTMLInputElement>(null)
  const [busy, setBusy] = useState(false)
  const [preview, setPreview] = useState<string | null>(null)

  const pick = async (files: FileList | null) => {
    if (!files || files.length === 0) return
    const room = MAX_COUNT - value.length
    if (room <= 0) {
      Toast.warning(`最多 ${MAX_COUNT} 张参考图`)
      return
    }
    const list = Array.from(files).slice(0, room)
    if (files.length > room) Toast.warning(`最多 ${MAX_COUNT} 张，本次只收前 ${room} 张`)
    setBusy(true)
    const added: string[] = []
    for (const file of list) {
      if (!file.type.startsWith('image/')) {
        Toast.warning(`${file.name} 不是图片`)
        continue
      }
      if (file.size > MAX_MB * 1024 * 1024) {
        Toast.warning(`${file.name} 超过 ${MAX_MB}MB`)
        continue
      }
      try {
        const row = await uploadFile(file)
        added.push(fileToken(row.id))
      } catch (error) {
        Toast.error(`${file.name} 上传失败：${(error as Error).message}`)
      }
    }
    setBusy(false)
    if (added.length) onChange([...value, ...added])
  }

  return (
    <div>
      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10 }}>
        {value.map((src) => (
          <div key={src} className="insight-thumb">
            <Thumb src={src} size={88} onClick={() => setPreview(src)} />
            {!disabled && (
              <button
                type="button"
                aria-label="移除这张图"
                className="insight-thumb-del"
                onClick={() => onChange(value.filter((item) => item !== src))}
                style={{
                  position: 'absolute',
                  top: 4,
                  right: 4,
                  width: 20,
                  height: 20,
                  borderRadius: 10,
                  border: 'none',
                  background: 'rgba(17, 22, 34, .55)',
                  color: '#fff',
                  fontSize: 12,
                  lineHeight: '20px',
                  cursor: 'pointer',
                  padding: 0,
                }}
              >
                ×
              </button>
            )}
          </div>
        ))}
        {!disabled && value.length < MAX_COUNT && (
          <button
            type="button"
            disabled={busy}
            onClick={() => inputRef.current?.click()}
            style={{
              width: 88,
              height: 88,
              borderRadius: 8,
              border: '1px dashed #ccd2de',
              background: '#fbfcfe',
              color: 'var(--crm-text-3)',
              fontSize: 12,
              cursor: busy ? 'progress' : 'pointer',
              display: 'grid',
              placeItems: 'center',
              gap: 2,
            }}
          >
            {busy ? <Spin size="small" /> : <><span style={{ fontSize: 18, lineHeight: 1 }}>＋</span>添加图片</>}
          </button>
        )}
      </div>
      <div style={{ marginTop: 6, fontSize: 12, color: 'var(--crm-text-3)' }}>
        {canUpload
          ? `支持 jpg/png/webp，单张不超过 ${MAX_MB}MB，最多 ${MAX_COUNT} 张`
          : '当前账号没有上传文件的权限，参考图只能查看不能新增'}
      </div>
      <input
        ref={inputRef}
        type="file"
        accept="image/*"
        multiple
        hidden
        onChange={(event) => {
          void pick(event.target.files)
          // 清空，允许同一个文件再选一次（否则 change 不会再触发）
          event.target.value = ''
        }}
      />
      <ImagePreview src={preview} onClose={() => setPreview(null)} />
    </div>
  )
}
