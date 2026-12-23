import { ProductChoice } from '../../shared/components/ProductChoice'
import { uploadInBackground } from '../../shared/components/UploadProgress'
import { useEffect, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Button, Checkbox, Input, Modal, Pagination, Select, Toast } from '@douyinfe/semi-ui'
import { IconApps, IconGridSquare, IconList, IconDownload, IconSearch, IconUpload, IconVideo } from '@douyinfe/semi-icons'
import { Link } from 'react-router-dom'
import { api } from '../../shared/api/client'
import { listSkus } from '../../shared/api/product'
import { usePermissions } from '../../shared/hooks/permissions'
import type { Sku } from '../../shared/types'
import './product-assets.css'

const defaults = ['产品展示','安装教程','使用说明','营销素材','其他']
type Asset = {
  material?:number; version?:number; filename?:string
  id:number; name:string; size:number; kind:string; cover:boolean; created_at:string; uploader:string|null
  skus:{id:number;code:string|null;name:string;product_name:string;product_id:number}[]
}
type Result = {items:Asset[];kinds:string[];total:number;limit:number}
const base = '/product-assets'
const mb = (bytes:number) => (bytes/1048576).toFixed(1) + ' MB'
const errorText = (e:unknown) => e instanceof Error ? e.message : '操作失败，请重试'

function videoUrl(item:Asset, download=false) {
  return item.material ? '/library/shared/'+item.material+'/versions/'+item.version+(download?'?download=true':'')
    : '/files/'+item.id+(download?'/download':'/preview')
}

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
  const src = useMedia(videoUrl(item))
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

function UploadVideo({limit,close,done,productId,kinds}:{kinds:{value:string;label:string}[];limit:number;close:()=>void;done:()=>void;productId?:number}) {
  const [keyword,search] = useState('')
  const [term,setTerm] = useState('')
  const [chosen,choose] = useState<Sku[]>([])
  const [kind,setKind] = useState(kinds[0].value)
  const [custom,editCustom] = useState<string>()
  const label = (custom ?? kind).trim()
  const invalid = !label || ['全部','全部视频类型'].includes(label)
  const [files,pick] = useState<File[]>([])
  const [error,setError] = useState('')
  useEffect(() => { const t=setTimeout(()=>setTerm(keyword.trim()),250); return ()=>clearTimeout(t) },[keyword])
  const query = useQuery({queryKey:['asset-skus',term,productId],queryFn:()=>listSkus({keyword:term,product_id:productId,page_size:50})})
  const options = new Map([...chosen,...(query.data?.items ?? [])].filter(s=>s.crm_code && s.sku_code).map(s=>[s.id,s]))
  function save() {
    if (!files.length || !chosen.length || invalid) return
    for (const file of files) {
      const form = new FormData()
      form.append('file',file)
      form.append('kind',label)
      chosen.forEach(s=>form.append('sku_ids',String(s.id)))
      uploadInBackground(file,base,form,['product-assets','business-files','sku-images'],chosen.map(s=>s.crm_code).join('、'),makeCover)
    }
    done()
  }
  return <Modal visible title="上传产品视频" maskClosable={false} onCancel={close}
    okText="上传并关联" onOk={save} okButtonProps={{disabled:!files.length || !chosen.length || invalid}}>
    <div className="pa-form">
      <label className="pa-drop"><IconUpload size="large"/><b>{files.length ? '已选择 '+files.length+' 个视频，点击重新选择' : '选择视频（可多选）'}</b>
        <span>MP4、MOV、WebM · 单个最大 {limit} MB</span>
        <input type="file" multiple accept=".mp4,.webm,.mov" onChange={e=>{
          const selected=Array.from(e.target.files ?? [])
          e.target.value=''
          if (!selected.length) return
          const bad=selected.find(f=>f.size>limit*1048576 || !f.size || !/\.(mp4|webm|mov)$/i.test(f.name))
          pick(bad ? [] : selected)
          setError(bad ? bad.name+' 格式或大小不符合要求，请重新选择' : '')
        }}/>
      </label>
      {!!files.length && <div style={{maxHeight:140,overflow:'auto'}}>
        {files.map((f,i)=><div key={i} style={{display:'flex',alignItems:'center',gap:8}}>
          <span style={{flex:1,overflowWrap:'anywhere'}}>{f.name} · {mb(f.size)}</span>
          <Button theme="borderless" size="small" onClick={()=>pick(files.filter((_,n)=>n!==i))}>移除</Button>
        </div>)}
      </div>}
      {files.length>1 && <small>所有视频共用下方关联商品和视频类型</small>}
      <b>关联商品（可多选）</b>
      <Select multiple filter remote loading={query.isFetching} onSearch={search}
        value={chosen.map(s=>s.id)} placeholder="搜索商品编码或名称" emptyContent={query.isError?'加载失败':'未找到可用商品，请换个关键词'}
        optionList={Array.from(options.values(),s=>({
          value:s.id,
          label:<ProductChoice src={s.source_image_url}>{s.crm_code+' · '+s.name}</ProductChoice>,
        }))}
        onChange={v=>choose((v as number[]).map(i=>options.get(i)!))}/>
      <b>视频类型</b>
      <div className="pa-type">
        {custom===undefined ? <>
          <Select filter value={kind} optionList={kinds} onSelect={v=>{setKind(String(v)); if(v==='其他') editCustom('')}}/>
          <Button theme="borderless" onClick={()=>editCustom('')}>＋ 自定义</Button>
        </> : <>
          <Input autoFocus maxLength={40} placeholder="输入新类型，如开箱演示" value={custom} onChange={editCustom}/>
          <Button theme="borderless" onClick={()=>editCustom(undefined)}>返回选择</Button>
        </>}
      </div>
      {custom!==undefined && <small>{invalid && custom.trim() ? '请换一个类型名称' :
        kinds.some(k=>k.value===label) ? '将使用已有类型' : '上传成功后，大家都可以选择这个类型'}</small>}
      <div className="pa-note">{chosen.length ? '以首选商品 '+chosen[0].crm_code+' 命名，自动附加商品名称、视频类型和唯一编号。':'同一视频可关联多个规格，只保存一份。'}</div>
      <small>上传时可切换页面，请勿刷新或关闭浏览器标签页。</small>
      {error && <div role="alert">{error}</div>}
    </div>
  </Modal>
}

const layouts = [
  {key:'cards', label:'卡片', Icon:IconGridSquare},
  {key:'list', label:'列表', Icon:IconList},
  {key:'compact', label:'紧凑', Icon:IconApps},
]
const layoutKey = 'crm.productAssets.layout'
function videoTitle(item:Asset) {
  const names = [...new Set(item.skus.map(s=>s.product_name || s.name).filter(Boolean))]
  return [...names, item.name].join(' · ')
}

export default function ProductAssets({productId,categories}:{productId?:number;categories?:{value:string;label:string}[]}) {
  const {can,isAdmin} = usePermissions()
  const cache = useQueryClient()
  const [removing,setRemoving] = useState<Asset[]>()
  const [keyword,search] = useState('')
  const [term,setTerm] = useState('')
  const [category,filter] = useState('')
  const [kind,setKind] = useState('')
  const [layout,setLayout] = useState(() => {
    const saved = localStorage.getItem(layoutKey)
    return layouts.find(l=>l.key===saved)?.key ?? 'list'
  })
  const [page,go] = useState(1)
  const [selected,select] = useState<Asset[]>([])
  const [upload,show] = useState(false)
  const [playing,play] = useState<Asset>()
  const [busy,wait] = useState(false)
  const reset = () => {go(1);select([])}
  useEffect(()=>{
    if (keyword.trim() === term) return
    const timer = setTimeout(()=>{setTerm(keyword.trim());go(1);select([])},300)
    return ()=>clearTimeout(timer)
  },[keyword,term])
  const params = {keyword:term,kind,category,page,product_id:productId}
  const q = useQuery({queryKey:['product-assets',params],queryFn:()=>api.get<Result>(base,params)})
  const kinds = [...new Set([...defaults,...(q.data?.kinds ?? []),...(kind?[kind]:[])])].map(value=>({value,label:value}))
  const rows = q.data?.items ?? []
  const has = (item:Asset) => selected.some(s=>s.id===item.id)
  async function removeVideo() {
    if (!removing || busy) return
    wait(true)
    try {
      await api.post(base+'/remove',{
        confirm:true,items:removing.map(item=>({id:item.id,targets:item.skus.map(s=>[s.product_id,Math.max(0,s.id)])}))
      })
      const removed = new Set(removing.map(item=>item.id))
      select(previous=>previous.filter(s=>!removed.has(s.id)))
      if (rows.every(item=>removed.has(item.id))) go(1)
      setRemoving(undefined)
      Toast.success('已删除 '+removed.size+' 条视频')
      for (const key of ['product-assets','shared-library','recycle','business-files','sku-images'])
        void cache.invalidateQueries({queryKey:[key]})
    } catch(e) { Toast.error(errorText(e)) } finally { wait(false) }
  }
  async function download(item?:Asset) {
    wait(true)
    try {
      if (item) await api.download(videoUrl(item,true),item.filename||item.name,600000)
      else if (selected.length>50 || selected.reduce((n,s)=>n+s.size,0)>500*1048576) Toast.warning('请分批下载，每次最多 50 个视频、合计 500 MB')
      else await api.downloadPost(base+'/download',selected.map(s=>s.id),'产品视频.zip',600000)
    } catch(e) { Toast.error(errorText(e)) } finally { wait(false) }
  }
  return <section className="pa-panel">
    <div className="pa-bar">
      <Input prefix={<IconSearch/>} placeholder="搜索商品编码、名称或视频" showClear value={keyword} onChange={search} style={{width:270}}/>
      {categories && <Select placeholder="全部产品分类" showClear optionList={categories} value={category||undefined} onChange={v=>{filter(String(v||''));reset()}}/>}
      <Select filter placeholder="全部视频类型" showClear optionList={kinds} value={kind||undefined} onChange={v=>{setKind(String(v||''));reset()}}/>
      <span style={{flex:1}}/>
      {isAdmin && <Button type="danger" theme="outline" disabled={!selected.length||busy}
        onClick={()=>setRemoving(selected)}>批量删除{selected.length?'（'+selected.length+'）':''}</Button>}
      <Button theme="outline" icon={<IconDownload/>} disabled={!selected.length||busy} onClick={()=>void download()}>批量下载{selected.length?'（'+selected.length+'）':''}</Button>
      {can('product:manage') && can('file:manage') && <Button theme="outline" icon={<IconUpload/>} onClick={()=>show(true)}>上传视频</Button>}
    </div>
    {q.isError ? <Button onClick={()=>void q.refetch()}>加载失败，点击重试</Button> : q.isLoading ? <p>正在加载视频…</p> : !rows.length ?
      <div className="pa-empty"><IconVideo size="extra-large"/><strong>{term||category||kind?'没有匹配的视频':'暂无产品视频'}</strong></div> :
      <>
        <div className="pa-summary"><Checkbox checked={rows.every(has)} indeterminate={rows.some(has)&&!rows.every(has)}
          onChange={e=>select(e.target.checked?[...selected,...rows.filter(r=>!has(r))]:selected.filter(s=>!rows.some(r=>r.id===s.id)))}>全选本页</Checkbox>
          共 {q.data?.total} 个视频 {selected.length>0 && <Button theme="borderless" onClick={()=>select([])}>取消选择</Button>}
          <div className="pa-layout" role="group" aria-label="视频展示方式">
            {layouts.map(({key,label,Icon})=><button key={key} type="button" aria-pressed={layout===key}
              onClick={()=>{setLayout(key);localStorage.setItem(layoutKey,key)}}><Icon/>{label}</button>)}
          </div>
        </div>
        <div className="pa-grid" data-layout={layout}>{rows.map(item=><article key={item.id} data-selected={has(item)}>
          <div className="pa-check"><Checkbox aria-label={'选择'+videoTitle(item)} checked={has(item)} onChange={e=>select(e.target.checked?[...selected,item]:selected.filter(s=>s.id!==item.id))}/></div>
          <button className="pa-cover" aria-label={'播放'+videoTitle(item)} onClick={()=>play(item)}><Cover item={item}/></button>
          <div className="pa-copy">
            <div className="pa-title">
              <button title={videoTitle(item)} onClick={()=>play(item)}>{videoTitle(item)}</button></div>
            <div className="pa-tags">{item.skus.map(s=><Link key={s.id} title={s.name} to={'/products/'+s.product_id+'?tab=assets'}><b>{s.id<0?'整个款式':s.code||'未维护'}</b>
              {s.id>0 && s.name && s.name!==s.product_name && <span>{s.name}</span>}</Link>)}</div>
            <div className="pa-info"><span>{item.uploader||'未记录'} · {new Date(item.created_at).toLocaleString('zh-CN',{hour12:false})} · {mb(item.size)}</span>
              <Button theme="borderless" aria-label="下载视频" icon={<IconDownload/>} disabled={busy} onClick={()=>void download(item)}/>
              {isAdmin && <Button type="danger" theme="borderless" disabled={busy} onClick={()=>setRemoving([item])}>删除</Button>}
            </div>
          </div>
        </article>)}</div>
        <Pagination currentPage={page} pageSize={12} total={q.data?.total??0} onPageChange={go}/>
      </>}
    {removing && <Modal visible title={'确认删除 '+removing.length+' 条视频？'} width="min(460px,92vw)"
      okText="确认删除" cancelText="取消" okButtonProps={{type:'danger', loading:busy}}
      maskClosable={false} onCancel={()=>{if (!busy) setRemoving(undefined)}} onOk={removeVideo}>
      <div className="pa-remove">
        <div className="pa-remove-items">{removing.map(item=><div key={item.id}>
          <strong>{videoTitle(item)} · {item.material?'移入回收站':'永久删除'}</strong>
          <div>{item.kind} · {item.uploader || '未记录'} · {new Date(item.created_at).toLocaleString('zh-CN',{hour12:false})}</div>
          <ul>{item.skus.map(s=><li key={s.id}>{s.code || '未维护'} {s.id>0 && s.name}</li>)}</ul>
        </div>)}</div>
        <p>将解除以上视频的全部商品关联。</p>
        {removing.some(i=>i.material) && <p>资料库视频及历史版本移入回收站，已发出的分享链接永久失效。</p>}
        {removing.some(i=>!i.material) && <p>直接上传的视频原件将永久删除，无法撤销。</p>}
      </div>
    </Modal>}
    {playing && <Modal visible width="min(860px,92vw)" title={videoTitle(playing)} onCancel={()=>play(undefined)}
      footer={<Button loading={busy} onClick={()=>void download(playing)}>下载视频</Button>}><Player key={playing.id} item={playing}/></Modal>}
    {upload && <UploadVideo kinds={kinds} limit={q.data?.limit??200} productId={productId} close={()=>show(false)} done={()=>{
      show(false);reset();search('');filter('');setKind('')
    }}/>}
  </section>
}
