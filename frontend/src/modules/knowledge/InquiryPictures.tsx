import { fetchFilePreview, type FileRow } from "../../shared/api/file"
import { useEffect, useRef, useState } from 'react'
import { Modal, Toast } from '@douyinfe/semi-ui'
import { IconClose } from '@douyinfe/semi-icons'

export function Picture({ file, remove, disabled }: { file: File | FileRow; remove?: () => void; disabled?: boolean }) {
  const [preview, setPreview] = useState(false)
  const name = file instanceof File ? file.name : file.file_name
  const [image, setImage] = useState<{ file: File | FileRow; src: string }>()
  const src = image?.file === file ? image.src : undefined
  useEffect(() => {
    let active = true
    let url: string | undefined
    const load = async () => {
      const blob = file instanceof File ? file : (await fetchFilePreview(file.id)).blob
      if (active) {
        url = URL.createObjectURL(blob)
        setImage({file, src: url})
      }
    }
    void load().catch(() => { if (active) setImage({file, src: ''}) })
    return () => {
      active = false
      if (url) URL.revokeObjectURL(url)
    }
  }, [file])
  return <div className="inq-thumb">
    <button type="button" disabled={!src} onClick={() => setPreview(true)} aria-label={'预览' + name}>
      {src ? <img src={src} alt={name} /> : <small>{src === '' ? '预览失败 · ' + name : '加载中…'}</small>}
    </button>
    {remove && <button type="button" className="inq-remove" disabled={disabled} onClick={remove} aria-label={'移除' + name}><IconClose /></button>}
    <Modal title="产品图案" visible={preview} onCancel={() => setPreview(false)} footer={null} width={720}>
      {preview && src && <img src={src} style={{width:'100%', maxHeight:'70vh', objectFit:'contain'}} alt={name} />}
    </Modal>
  </div>
}

export default function InquiryPictures({files, change, total, limit, busy, allowed, retained = [], onExclude}: {
  retained?: FileRow[]; onExclude?: (id: number) => void
  files: File[]; change: (files: File[]) => void; total: number; limit: number; busy: boolean; allowed: boolean
}) {
  const picker = useRef<HTMLInputElement>(null)
  const [drag, setDrag] = useState(false)
  const disabled = busy || !allowed
  function add(list: FileList) {
    const incoming = Array.from(list)
    if (disabled || !incoming.length) return
    if (total + incoming.length > limit) return Toast.warning('产品图案最多上传 ' + limit + ' 张')
    if (incoming.some(f => !['image/png', 'image/jpeg'].includes(f.type))) return Toast.warning('请选择 JPG 或 PNG 图片')
    if (incoming.some(f => !f.size || f.size > 20 * 1024 * 1024)) return Toast.warning('请选择非空图片，单张不超过 20 MB')
    change([...files, ...incoming])
  }
  useEffect(() => {
    function paste(event: ClipboardEvent) {
      const list = event.clipboardData?.files
      if (!list?.length || disabled || event.defaultPrevented) return
      event.preventDefault()
      add(list)
    }
    document.addEventListener('paste', paste)
    return () => document.removeEventListener('paste', paste)
  })
  const full = total >= limit
  return <div className={'inq-pictures' + (drag ? ' is-over' : '')}
    onDragOver={e => { e.preventDefault(); setDrag(!disabled && !full) }}
    onDragLeave={e => { if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setDrag(false) }}
    onDrop={e => { e.preventDefault(); setDrag(false); add(e.dataTransfer.files) }}>
    <input ref={picker} type="file" hidden accept="image/jpeg,image/png" multiple disabled={disabled}
      onChange={e => { if (e.target.files) add(e.target.files); e.target.value = '' }} />
    {files.length + retained.length > 0 && <div className="inq-thumbs" data-count={files.length + retained.length}>
      {retained.map(file => <Picture key={'saved-' + file.id} file={file} disabled={disabled}
        remove={() => onExclude?.(file.id)} />)}
      {files.map((file, index) => <Picture key={index} file={file} disabled={busy}
        remove={() => change(files.filter((_, i) => i !== index))} />)}
    </div>}
    {!full && <button type="button" className={total ? 'inq-add' : 'inq-drop'} disabled={disabled}
      onClick={() => picker.current?.click()}>
      {total ? (allowed ? '＋ 继续添加图片' : '没有上传图片的权限') : <>
        <svg aria-hidden="true" width="74" height="62" viewBox="0 0 74 62" fill="none">
          <rect x="7" y="13" width="48" height="39" rx="7" transform="rotate(-12 7 13)" fill="#cadaff" />
          <rect x="15" y="12" width="48" height="39" rx="7" fill="white" stroke="#83a7fc" strokeWidth="2" />
          <circle cx="29" cy="24" r="4" fill="#ffbd62"/>
          <path d="M20 42l9-10 6 5 11-13 12 15v7H20Z" fill="#85aaff"/>
          <circle cx="58" cy="46" r="12" fill="#306bff" stroke="#f6f9ff" strokeWidth="3"/>
          <path d="M58 41v10m-5-5h10" stroke="white" strokeWidth="2" strokeLinecap="round"/>
        </svg>
        <strong>{allowed ? '上传产品图案' : '没有上传图片的权限'}</strong>
        <span>点击选择、拖放或粘贴图片</span>
        <small>JPG、PNG · 单张不超过 20 MB</small>
      </>}
    </button>}
  </div>
}
