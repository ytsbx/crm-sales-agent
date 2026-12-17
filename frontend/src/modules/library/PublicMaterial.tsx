import { useEffect } from 'react'
import { useQuery } from '@tanstack/react-query'
import { useParams } from 'react-router-dom'
import { IconDownload, IconFile } from '@douyinfe/semi-icons'
import './library.css'

export type Edition = { version: number; name: string; size: number; mime: string | null; created: string }

export function bytes(size: number) {
  return size < 1024 ? size + ' B' : size < 1048576 ? Math.ceil(size / 1024) + ' KB' : (size / 1048576).toFixed(1) + ' MB'
}

export function Media({ file, src }: { file: Edition; src: string }) {
  if (file.mime?.startsWith('video/')) return <video controls playsInline preload="metadata" src={src} />
  if (file.mime?.startsWith('image/')) return <img src={src} alt={file.name} />
  if (file.mime === 'application/pdf') return <iframe title={file.name} src={src} />
  return <div className="lib-empty"><IconFile size="extra-large" />请下载后打开此文件</div>
}

export default function PublicMaterial() {
  const { token } = useParams()
  const url = '/api/v1/library/shared/public/' + encodeURIComponent(token ?? '')
  const { data, isPending, isError } = useQuery({
    queryKey: ['public-material', token], retry: false, refetchOnWindowFocus: false, gcTime: 0,
    queryFn: async (): Promise<Edition & { title: string }> => {
      const r = await fetch(url, { credentials: 'omit', referrerPolicy: 'no-referrer', cache: 'no-store' })
      if (!r.ok) throw new Error()
      return (await r.json()).data
    },
  })
  useEffect(() => { document.title = data?.title ?? '产品资料' }, [data])
  return <main className="lib-public"><article>
    {isPending ? <div className="lib-empty">正在打开资料…</div> : isError || !data
      ? <div className="lib-empty">暂时无法打开，请检查网络或联系分享人获取新链接。</div>
      : <>
        <header><div><h1>{data.title}</h1><small>{data.name} · {bytes(data.size)} · V{data.version}</small></div>
          <a href={url + '?mode=download'} download={data.name}><IconDownload />下载原文件</a>
        </header>
        <Media file={data} src={url + '?mode=preview'} />
      </>}
  </article></main>
}
