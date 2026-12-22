import { UploadProgress, useUploadProgress } from '../../shared/components/UploadProgress'
import { useEffect, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Button, Checkbox, Input, Modal, Pagination, Select, Toast } from '@douyinfe/semi-ui'
import { IconDownload, IconSearch, IconUpload, IconVideo } from '@douyinfe/semi-icons'
import { Link } from 'react-router-dom'
import { api } from '../../shared/api/client'
import { listSkus } from '../../shared/api/product'
import { usePermissions } from '../../shared/hooks/permissions'
import type { Sku } from '../../shared/types'
import './product-assets.css'

const kinds = ['产品展示','安装教程','使用说明','营销素材','其他'].map(value => ({ value, label: value }))
type Asset = {
  id:number; name:string; size:number; kind:string; cover:boolean; created_at:string; uploader:string|null
  skus:{id:number;code:string|null;name:string;product_id:number}[]
}
type Result = {items:Asset[];total:number;limit:number}
const base = '/product-assets'
const mb = (bytes:number) => (bytes/1048576).toFixed(1) + ' MB'
const errorText = (e:unknown) => e instanceof Error ? e.message : '操作失败，请重试'

function useMedia(path:string) {
  const [src,setSrc] = useState('')
  useEffect(() => {
    let active = true
    let url = ''
    setSrc('')
    if (!path) return
    void api.blob(path, 600000).then(({blob}) => {
      if (active) { url = URL.createObjectURL(blob); setSrc(url) }
    }).catch(() => { if (active) setSrc('failed') })
    return () => { active = false; if (url) URL.revokeObjectURL(url) }
  },[path])
  return src
}

function Cover({item}:{item:Asset}) {
  const src = useMedia(item.cover ? base+'/'+item.id+'/cover' : '')
  return <>
    {src && src !== 'failed' ? <img src={src} alt=""/> : <IconVideo size="extra-large"/>}
    <span className="pa-play">▶</span><small>{item.kind}</small>
  </>
}

function Player({item}:{item:Asset}) {
  const src = useMedia('/files/'+item.id+'/preview')
  const [failed,fail] = useState(false)
  if (!src) return <p>正在加载视频（{mb(item.size)}）…</p>
  if (src === 'failed' || failed) return <p>无法在线播放，请下载后查看。</p>
  return <video src={src} autoPlay controls playsInline onError={() => fail(true)} style={{width:'100%',maxHeight:'60vh',background:'#111827'}}/>
}

async function makeCover(file:File) {
  const video = document.createElement('video')
  video.muted = true
  video.playsInline = true
  const url = URL.createObjectURL(file)
  let timer = 0
  try {
    await new Promise<void>((resolve,reject) => {
      timer = window.setTimeout(reject,8000)
      video.onloadeddata = () => resolve()
      video.onerror = reject
      video.src = url
    })
    const canvas = document.createElement('canvas')
    const ratio = Math.min(640/video.videoWidth,400/video.videoHeight,1)
    canvas.width = Math.round(video.videoWidth*ratio)
    canvas.height = Math.round(video.videoHeight*ratio)
    canvas.getContext('2d')?.drawImage(video,0,0,canvas.width,canvas.height)
    return await new Promise<Blob|null>(resolve => canvas.toBlob(resolve,'image/jpeg',0.85))
  } catch { return null }
  finally { clearTimeout(timer); URL.revokeObjectURL(url) }
}

function UploadVideo({limit,close,done,productId}:{limit:number;close:()=>void;done:()=>void;productId?:number}) {
  const [keyword,search] = useState('')
  const [term,setTerm] = useState('')
  const [chosen,choose] = useState<Sku[]>([])
  const [kind,setKind] = useState(kinds[0].value)
  const progress = useUploadProgress()
  const [file,pick] = useState<File>()
  const [busy,setBusy] = useState(false)
  const [error,setError] = useState('')
  useEffect(() => { const t=setTimeout(()=>setTerm(keyword.trim()),250); return ()=>clearTimeout(t) },[keyword])
  const query = useQuery({queryKey:['asset-skus',term,productId],queryFn:()=>listSkus({keyword:term,product_id:productId,page_size:50})})
  const options = new Map([...chosen,...(query.data?.items ?? [])].filter(s=>s.crm_code && s.sku_code).map(s=>[s.id,s]))
  async function save() {
    if (!file || busy || !chosen.length) return
    if (file.size>limit*1048576) { setError('视频超过 '+limit+' MB');return }
    progress.prepare('正在生成视频封面')
    setBusy(true);setError('')
    try {
      const form = new FormData()
      form.append('file',file)
      form.append('kind',kind)
      chosen.forEach(s=>form.append('sku_ids',String(s.id)))
      const cover = await makeCover(file)
      if (cover) form.append('cover',cover,'cover.jpg')
      progress.prepare('正在连接服务器')
      await api.post(base,form,progress.config)
      Toast.success('视频已上传并关联 '+chosen.length+' 个规格')
      done()
    } catch(e) { setError(errorText(e)); setBusy(false) }
  }
  return <Modal visible title="上传产品视频" maskClosable={false} onCancel={()=>{if(!busy) close()}}
    okText="上传并关联" onOk={()=>void save()} confirmLoading={busy} okButtonProps={{disabled:!file || !chosen.length}}>
    <div className="pa-form">
      <label className="pa-drop"><IconUpload size="large"/><b>{file?.name || '选择视频文件'}</b>
        <span>{file ? mb(file.size) : 'MP4、MOV、WebM · 最大 '+limit+' MB'}</span>
        <input type="file" disabled={busy} accept=".mp4,.webm,.mov" onChange={e=>{const f=e.target.files?.[0]; const large=!!f && f.size>limit*1048576; pick(large?undefined:f); setError(large?'视频超过 '+limit+' MB':''); e.target.value=''}}/>
      </label>
      <b>关联商品（可多选）</b>
      <Select multiple filter remote disabled={busy} loading={query.isFetching} onSearch={search}
        value={chosen.map(s=>s.id)} placeholder="搜索商品编码或名称" emptyContent={query.isError?'加载失败':'未找到可用商品，请换个关键词'}
        optionList={Array.from(options.values(),s=>({value:s.id,label:s.crm_code+' · '+s.name}))}
        onChange={v=>choose((v as number[]).map(i=>options.get(i)!))}/>
      <b>视频类型</b>
      <Select disabled={busy} value={kind} optionList={kinds} onChange={v=>setKind(String(v))}/>
      <div className="pa-note">{chosen.length ? '以首选商品 '+chosen[0].crm_code+' 命名，自动附加商品名称、视频类型和唯一编号。':'同一视频可关联多个规格，只保存一份。'}</div>
      {busy && file && <UploadProgress stage={progress.stage} size={file.size}/>}
      {error && <div role="alert">{error}</div>}
    </div>
  </Modal>
}

export default function ProductAssets({productId,categories}:{productId?:number;categories?:{value:string;label:string}[]}) {
  const {can} = usePermissions()
  const cache = useQueryClient()
  const [keyword,search] = useState('')
  const [term,setTerm] = useState('')
  const [category,filter] = useState('')
  const [kind,setKind] = useState('')
  const [page,go] = useState(1)
  const [selected,select] = useState<Asset[]>([])
  const [upload,show] = useState(false)
  const [playing,play] = useState<Asset>()
  const [busy,wait] = useState(false)
  const reset = () => {go(1);select([])}
  useEffect(()=>{const t=setTimeout(()=>{setTerm(keyword.trim());go(1);select([])},300);return ()=>clearTimeout(t)},[keyword])
  const params = {keyword:term,kind,category,page,product_id:productId}
  const q = useQuery({queryKey:['product-assets',params],queryFn:()=>api.get<Result>(base,params)})
  const rows = q.data?.items ?? []
  const has = (item:Asset) => selected.some(s=>s.id===item.id)
  async function download(item?:Asset) {
    wait(true)
    try {
      if (item) await api.download('/files/'+item.id+'/download',item.name,600000)
      else if (selected.length>50 || selected.reduce((n,s)=>n+s.size,0)>500*1048576) Toast.warning('请分批下载，每次最多 50 个视频、合计 500 MB')
      else await api.downloadPost(base+'/download',selected.map(s=>s.id),'产品视频.zip',600000)
    } catch(e) { Toast.error(errorText(e)) } finally { wait(false) }
  }
  return <section className="pa-panel">
    <div className="pa-bar">
      <Input prefix={<IconSearch/>} placeholder="搜索商品编码、名称或视频" showClear value={keyword} onChange={search} style={{width:270}}/>
      {categories && <Select placeholder="全部产品分类" showClear optionList={categories} value={category||undefined} onChange={v=>{filter(String(v||''));reset()}}/>}
      <Select placeholder="全部视频类型" showClear optionList={kinds} value={kind||undefined} onChange={v=>{setKind(String(v||''));reset()}}/>
      <span style={{flex:1}}/>
      <Button theme="outline" icon={<IconDownload/>} disabled={!selected.length||busy} onClick={()=>void download()}>批量下载{selected.length?'（'+selected.length+'）':''}</Button>
      {can('product:manage') && can('file:manage') && <Button theme="outline" icon={<IconUpload/>} onClick={()=>show(true)}>上传视频</Button>}
    </div>
    {q.isError ? <Button onClick={()=>void q.refetch()}>加载失败，点击重试</Button> : q.isLoading ? <p>正在加载视频…</p> : !rows.length ?
      <div className="pa-empty"><IconVideo size="extra-large"/><strong>{term||category||kind?'没有匹配的视频':'暂无产品视频'}</strong></div> :
      <>
        <div className="pa-summary"><Checkbox checked={rows.every(has)} indeterminate={rows.some(has)&&!rows.every(has)}
          onChange={e=>select(e.target.checked?[...selected,...rows.filter(r=>!has(r))]:selected.filter(s=>!rows.some(r=>r.id===s.id)))}>全选本页</Checkbox>
          共 {q.data?.total} 个视频 {selected.length>0 && <Button theme="borderless" onClick={()=>select([])}>取消选择</Button>}</div>
        <div className="pa-grid">{rows.map(item=><article key={item.id}>
          <button className="pa-cover" aria-label={'播放'+item.name} onClick={()=>play(item)}><Cover item={item}/></button>
          <div className="pa-copy">
            <div className="pa-title"><Checkbox checked={has(item)} onChange={e=>select(e.target.checked?[...selected,item]:selected.filter(s=>s.id!==item.id))}/>
              <button title={item.name} onClick={()=>play(item)}>{item.name}</button></div>
            <div className="pa-tags">{item.skus.map(s=><Link key={s.id} title={s.name} to={'/products/'+s.product_id+'?tab=assets'}>{s.code||'未维护'}</Link>)}</div>
            <div className="pa-info"><span>{item.uploader||'未记录'} · {new Date(item.created_at).toLocaleString('zh-CN',{hour12:false})} · {mb(item.size)}</span>
              <Button theme="borderless" aria-label="下载视频" icon={<IconDownload/>} disabled={busy} onClick={()=>void download(item)}/></div>
          </div>
        </article>)}</div>
        <Pagination currentPage={page} pageSize={12} total={q.data?.total??0} onPageChange={go}/>
      </>}
    {playing && <Modal visible width="min(860px,92vw)" title={playing.name} onCancel={()=>play(undefined)}
      footer={<Button loading={busy} onClick={()=>void download(playing)}>下载视频</Button>}><Player key={playing.id} item={playing}/></Modal>}
    {upload && <UploadVideo limit={q.data?.limit??200} productId={productId} close={()=>show(false)} done={()=>{
      show(false);reset();search('');filter('');setKind('')
      for(const key of ['product-assets','business-files','sku-images']) void cache.invalidateQueries({queryKey:[key]})
    }}/>}
  </section>
}
