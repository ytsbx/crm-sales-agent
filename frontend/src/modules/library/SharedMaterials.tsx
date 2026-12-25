import { uploadInBackground } from '../../shared/components/UploadProgress'
import { ProductChoice } from '../../shared/components/ProductChoice'
import PageHeader from '../../shared/components/PageHeader'
import { useEffect, useState, type ReactNode } from 'react'
import { useSearchParams, Link } from 'react-router-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Button, Input, Modal, Popconfirm, Toast } from '@douyinfe/semi-ui'
import { IconDownload, IconFile, IconGridView, IconInfoCircle, IconLink, IconList, IconPlus, IconPriceTag, IconSearch, IconShare, IconUpload, IconVideo } from '@douyinfe/semi-icons'
import { api } from '../../shared/api/client'
import { usePermissions } from '../../shared/hooks/permissions'
import { formatBeijingTime } from '../../shared/beijing-time'
import { Media, bytes, type Edition } from './PublicMaterial'
import './library.css'

type Target = { product: number; sku?: number; skuLabel?: string; styleLabel?: string }
type Binding = Target & { image?: string | null; label: string; code?: string }
type Material = { id: number; title: string; category: number; editions: Edition[]; links: Binding[] }
type Category = { id: number; name: string }
type Catalog = { can_delete: boolean; categories: Category[]; rows: Material[] }
type Share = { id: number; title: string; owner: string; expires?: string; created: string; token?: string; visits: number; downloads: number }
const root = '/library/shared'
const internal = (id: number) => '/library?shared=' + id
const external = (token: string) => location.origin + '/share/material/' + token
const versionUrl = (id: number, v: number) => root + '/' + id + '/versions/' + v
const date = (s: string) => formatBeijingTime(s)
const fail = (e: unknown) => Toast.error(e instanceof Error ? e.message : '操作失败，请重试')
async function copy(value: string) {
  try {
    await navigator.clipboard.writeText(value)
    Toast.success('链接已复制')
  } catch { window.prompt('请复制链接', value) }
}
function useCatalog() {
  return useQuery({ queryKey: ['shared-library'], queryFn: () => api.get<Catalog>(root) })
}
function useAction() {
  const qc = useQueryClient()
  const [busy, set] = useState(false)
  return { busy, run: async (action: () => Promise<unknown>, done?: () => void) => {
    if (busy) return
    set(true)
    try {
      await action()
      void qc.invalidateQueries({ queryKey: ['product-assets'] })
      await qc.invalidateQueries({ queryKey: ['shared-library'] })
      done?.()
    } catch (e) { fail(e) } finally { set(false) }
  } }
}

function ShareButton({ row }: { row: Material }) {
  const [open, set] = useState(false)
  const [days, choose] = useState(0)
  const [url, show] = useState('')
  const { busy, run } = useAction()
  return <>
    <Button theme="borderless" icon={<IconShare />} onClick={() => { show(''); set(true) }}>分享</Button>
    <Modal title="分享给客户" width={460} visible={open} onCancel={() => set(false)}
      okText={url ? '复制链接' : '生成并复制链接'} confirmLoading={busy}
      onOk={() => url ? copy(url) : run(async () => {
        const s = await api.post<{token: string}>(root + '/' + row.id + '/share?days=' + days)
        show(external(s.token))
        await copy(external(s.token))
      })}>
      <div className="lib-form"><strong>{row.title}</strong>
        <p>拿到链接的人都可以免登录查看、下载最新版本。可在分享管理中取消。</p>
        {url ? <Input readOnly value={url} /> : <div className="lib-pills">
          {[0, 7, 30, 90].map(n => <button key={n} aria-pressed={n === days} onClick={() => choose(n)}>{n ? n + ' 天' : '永久有效'}</button>)}
        </div>}
      </div>
    </Modal>
  </>
}

function Download({ row, file = row.editions[0] }: { row: Material; file?: Edition }) {
  return <Button theme="borderless" icon={<IconDownload />} onClick={() => api.download(versionUrl(row.id, file.version) + '?download=true', file.name).catch(fail)}>下载</Button>
}

function AddLabel({ data, select }: { data: Catalog; select: (id: number) => void }) {
  const [open, setOpen] = useState(false)
  const [value, setValue] = useState('')
  const { run, busy } = useAction()
  const name = value.trim()
  const duplicate = name === '全部' || data.categories.some(c => c.name === name)
  function save() {
    if (!name || duplicate || busy) return
    void run(async () => {
      const id = await api.post<number>(root + '/categories', { name })
      select(id)
      setOpen(false)
      Toast.success('已添加标签')
    })
  }
  return <>
    <button type="button" className="lib-new-label" onClick={() => { setValue(''); setOpen(true) }}>
      <IconPlus />新增标签
    </button>
    <Modal visible={open} title="新增标签" width={390} okText="添加" confirmLoading={busy}
      onCancel={() => setOpen(false)} onOk={save} okButtonProps={{disabled: !name || duplicate}}>
      <div className="lib-form">
        <Input autoFocus maxLength={40} placeholder="输入标签名称" value={value} onChange={setValue}
          onEnterPress={e => { if (!e.nativeEvent.isComposing) save() }} />
        {duplicate && <small>这个标签已存在，请换一个名称。</small>}
      </div>
    </Modal>
  </>
}

function Upload({ data, row, target, close, initial }: { data: Catalog; initial?: number; row?: Material; target?: Target; close: () => void }) {
  const [files, pick] = useState<{file: File; title: string}[]>([])
  const [category, select] = useState(row?.category ?? (initial || data.categories[0]?.id))
  const ready = files.length > 0 && files.every(item => item.title.trim()) && !!category
  return <Modal title={row ? '上传新版本' : '上传共享资料'} visible width={530} onCancel={close}
    okText="开始上传" okButtonProps={{ disabled: !ready }}
    onOk={() => {
      if (!ready) return
      for (const {file,title} of files) {
        const form = new FormData()
        form.set('file', file)
        form.set('title', title.trim())
        form.set('category', String(category))
        if (row) { form.set('mid', String(row.id)); form.set('base', String(row.editions[0].version)) }
        if (target) { form.set('product', String(target.product)); form.set('sku', String(target.sku ?? 0)) }
        const label = target ? (target.sku ? target.skuLabel : target.styleLabel) : title.trim()
        uploadInBackground(file,root + '/upload',form,['shared-library','product-assets'],label || title.trim())
      }
      close()
    }}>
    <div className="lib-form">
      <label className="lib-drop"><IconUpload size="extra-large" />{row ? '选择新版文件' : '选择资料（可多选）'}
        <input type="file" multiple={!row} onChange={e => {
          const selected = Array.from(e.target.files ?? [])
          e.target.value = ''
          if (!selected.length) return
          const bad = selected.find(f => !f.size || f.size > 200 * 1024**2)
          if (bad) {
            pick([])
            Toast.error(bad.name + ' 为空或超过 200 MB，请重新选择')
            return
          }
          pick(selected.map(file => ({file,title:row?.title ?? file.name.replace(/\.[^.]+$/, '').slice(0,160)})))
        }} /></label>
      <small>视频、图片、PDF、Office 文档或 ZIP · 单个最大 200 MB</small>
      <div style={{maxHeight:220,overflow:'auto'}}>
        {files.map(({file,title},i) => <div key={i}>
          <small style={{overflowWrap:'anywhere'}}>{file.name} · {bytes(file.size)}</small>
          <div style={{display:'flex',marginBlock:6}}>
            <Input prefix="资料名称" value={title} onChange={value=>pick(files.map((item,n)=>i===n?{...item,title:value}:item))} maxLength={160} />
            <Button theme="borderless" onClick={()=>pick(files.filter((_,n)=>i!==n))}>移除</Button>
          </div>
        </div>)}
      </div>
      <small>{files.length>1 && '本批资料共用下方标签和关联范围。'}上传时可切换页面，请勿刷新或关闭浏览器标签页</small>
      <div className="lib-pills">{data.categories.map(c => <button key={c.id} aria-pressed={category === c.id} onClick={() => select(c.id)}>{c.name}</button>)}<AddLabel data={data} select={select} /></div>
      {row && <p>保存后，所有关联产品和已发出的有效链接都会打开新版本。旧版保留在版本记录里。</p>}
    </div>
  </Modal>
}

function Preview({ row, close }: { row: Material; close: () => void }) {
  const [version, select] = useState<number>()
  const file = row.editions.find(f => f.version === version) ?? row.editions[0]
  const [src, show] = useState('')
  const [failed, setFailed] = useState(false)
  useEffect(() => {
    let active = true
    let url = ''
    show('')
    setFailed(false)
    if (file.mime) void api.blob(versionUrl(row.id, file.version)).then(({ blob }) => {
      if (active) { url = URL.createObjectURL(blob); show(url) }
    }).catch(() => { if (active) setFailed(true) })
    return () => { active = false; if (url) URL.revokeObjectURL(url) }
  }, [file.version, file.mime, row.id])
  return <Modal visible title={row.title} onCancel={close} width={800} footer={null}>
    <div className="lib-form">
      <div className="lib-line"><small>{file.name} · {bytes(file.size)}</small><Download row={row} file={file} />
        {file === row.editions[0] && <ShareButton row={row} />}</div>
      <div className="lib-preview">{src || !file.mime ? <Media file={file} src={src} /> : failed ? '预览失败，请尝试下载' : '正在加载…'}</div>
      <div className="lib-pills">{row.editions.map((e, i) => <button key={e.version} aria-pressed={file === e} onClick={() => select(e.version)}>V{e.version} · {date(e.created)}{i ? '' : ' 最新'}</button>)}</div>
      {row.links.length > 0 && <div className="lib-line">关联产品{row.links.map(l => <Link key={l.product + '-' + l.sku} to={'/products/' + l.product + (l.code ? '?sku=' + encodeURIComponent(l.code) : '')}><ProductChoice src={l.image}>{l.label} {l.code}</ProductChoice></Link>)}</div>}
    </div>
  </Modal>
}

function matchingProducts(row: Material, query: string) {
  const term = query.trim().toLowerCase()
  return term ? row.links.filter(link =>
    [link.label, link.code].some(value => value?.toLowerCase().includes(term))) : []
}

function match(row: Material, query: string) {
  return matchingProducts(row, query).length > 0 || [row.title, row.editions[0]?.name]
    .some(v => v?.toLowerCase().includes(query.trim().toLowerCase()))
}

function group(data: Catalog, row: Material) {
  return data.categories.find(c => c.id === row.category)?.name ?? '其他'
}

function isBound(row: Material, product: number, scope: number) {
  return row.links.some(link => link.product === product && link.sku === scope)
}

function confirmUnlink(row: Material, scope: number, remove: () => Promise<void>) {
  Modal.confirm({
    title: '移除「' + row.title + '」的关联？',
    content: (scope ? '仅移除当前 SKU 的关联。' : '该款式下所有 SKU 都会失去这条共用关联。') + '资料库原文件保留。',
    okText: '确认移除', cancelText: '取消', onOk: remove,
  })
}

export function ProductMaterials({ product, sku, skuLabel, styleLabel }: Target) {
  const { data, isError } = useCatalog()
  const [previewId, preview] = useState<number>()
  const { can } = usePermissions()
  const { run, busy } = useAction()
  const [editing, edit] = useState<{row: Material; scope: number}>()
  const linked = (data?.rows ?? []).filter(r => isBound(r, product, 0) || (sku && isBound(r, product, sku)))
  const current = linked.find(r => r.id === previewId)
  const groups = new Map<number, Material[]>()
  for (const r of linked) {
    if (!groups.has(r.category)) groups.set(r.category, [])
    groups.get(r.category)!.push(r)
  }
  return <section className="lib-product" aria-label="相关资料">
    <div className="lib-line"><strong>相关资料</strong>{linked.length > 0 && <small>{linked.length} 份</small>}</div>
    {isError ? <small>相关资料暂时无法读取</small> : !linked.length && <small>{data ? '暂无关联资料' : '正在读取…'}</small>}
    {data && linked.length > 0 && <div className="lib-docs">
      <div className="lib-docs-head"><span>资料类型</span><span>文件名称</span><span>操作</span></div>
      {Array.from(groups, ([category, rows]) => <div key={category} className="lib-doc-group">
        <strong>{group(data, rows[0])}</strong>
        <div>{rows.map(r => {
          const file = r.editions[0]
          const scopes = (sku ? [sku, 0] : [0]).filter(id => isBound(r, product, id))
          const sameTitle = file.name === r.title || file.name.replace(/\.[^.]+$/, '') === r.title
          return <div key={r.id} className="lib-ref">
            <div className="lib-doc-title">
              {file.mime?.startsWith('video/') ? <IconVideo /> : <IconFile />}
              <div><button type="button" className="lib-doc-name" onClick={() => preview(r.id)}>{sameTitle ? file.name : r.title}</button>
                {!sameTitle && <small>{file.name}</small>}
              </div>
            </div>
            <div className="lib-doc-actions">
              <Button theme="borderless" icon={<IconLink />} onClick={() => copy(location.origin + internal(r.id))}>内部链接</Button>
              <ShareButton row={r} />
              <Download row={r} />
              {can('product:view') && <Button theme="borderless" onClick={() => edit({row: r, scope: scopes[0]})}>编辑关联</Button>}
              {can('product:view') && scopes.map(id => <Button key={id} theme="borderless" type="danger" disabled={busy}
                onClick={() => confirmUnlink(r, id, () => run(
                  () => api.post(root + '/' + r.id + '/bind?product=' + product + '&sku=' + id + '&enabled=false'),
                  () => Toast.success('已移除关联')
                ))}>{scopes.length === 1 ? '移除关联' : id ? '移除当前 SKU 关联' : '移除款式共用关联'}</Button>)}
            </div>
          </div>
        })}</div>
      </div>)}
    </div>}
    {editing && <Modal visible title={'编辑关联 · ' + editing.row.title} width={580} footer={null} onCancel={() => edit(undefined)}>
      <ProductMaterialEditor product={product} sku={sku} skuLabel={skuLabel} styleLabel={styleLabel} initialScope={editing.scope} focusId={editing.row.id} />
    </Modal>}
    {current && <Preview key={current.id} row={current} close={() => preview(undefined)} />}
  </section>
}

export function ProductMaterialEditor({ product, sku, skuLabel, styleLabel, initialScope, focusId }: Target & { initialScope?: number; focusId?: number }) {
  const { data, isError } = useCatalog()
  const [upload, add] = useState(false)
  const [scope, choose] = useState(initialScope ?? sku ?? 0)
  const [category, selectCategory] = useState(0)
  const [limit, setLimit] = useState(10)
  const [query, search] = useState('')
  const { busy, run } = useAction()
  const pasted = query.trim().startsWith(location.origin + '/share/material/') ? query.trim().slice(external('').length).split(/[?#]/)[0] : ''
  const resolve = useQuery({
    queryKey: ['resolve-material', pasted], enabled: /^[A-Za-z0-9_-]{43}$/.test(pasted),
    queryFn: () => api.post<number>(root + '/resolve', {token: pasted}), retry: false, gcTime: 0,
  })
  if (!data) return isError ? <small>产品资料暂时无法读取</small> : null
  const bound = (r: Material, id: number) => isBound(r, product, id)
  const rows = data.rows

  const toggle = (r: Material) => {
    const apply = () => run(() => api.post(root + '/' + r.id + '/bind?product=' + product + '&sku=' + scope + '&enabled=' + !bound(r, scope)), () => Toast.success(bound(r, scope) ? '已解除关联' : '已关联资料'))
    if (bound(r, scope)) confirmUnlink(r, scope, apply)
    else void apply()
  }
  let linkedId = resolve.data ?? 0
  try {
    const url = new URL(query)
    if (url.origin === location.origin && url.pathname === '/library') linkedId = Number(url.searchParams.get('shared'))
  } catch { /* 名称搜索 */ }
  const isLink = /^https?:\/\//i.test(query.trim())
  const terms = query.normalize('NFKC').trim().toLowerCase().split(/\s+/).filter(Boolean)
  const linkedOnly = !category && !terms.length
  const linkedCount = rows.filter(r => bound(r, scope)).length
  const results = rows.filter(r => {
    if (isLink) return r.id === linkedId
    if (linkedOnly) return focusId ? r.id === focusId : bound(r, scope)
    if (category && r.category !== category) return false
    const text = [r.title, r.editions[0]?.name, group(data, r), ...r.links.flatMap(l => [l.label, l.code])]
      .join(' ').normalize('NFKC').toLowerCase()
    return terms.every(term => text.includes(term))
  }).sort((a,b) => Number(bound(b, scope)) - Number(bound(a, scope))
    || a.category - b.category)
  const changeSearch = (value: string) => {
    search(value)
    setLimit(10)
    if (/^https?:\/\//i.test(value.trim())) selectCategory(0)
  }
  return <section className="lib-product">
      <div className="lib-form">
        <small>关联和解除关联后自动保存，原文件保留在资料库。</small>
        <div className="lib-line"><div className="lib-pills">
          <button aria-pressed={!scope} onClick={() => choose(0)}>整个款式</button>
          {sku && <button aria-pressed={scope === sku} onClick={() => choose(sku)}>仅当前 SKU</button>}
        </div><Button icon={<IconUpload />} onClick={() => add(true)}>直接上传</Button></div>
        <Input prefix={<IconSearch />} showClear value={query} onChange={changeSearch}
          placeholder="搜资料名、文件名、商品编码，或粘贴链接" />
        <div className="lib-pills lib-picker-tabs" role="group" aria-label="资料分类">
          <button type="button" aria-pressed={linkedOnly} onClick={() => { selectCategory(0); changeSearch('') }}>{focusId ? '当前资料' : '已关联 ' + linkedCount}</button>
          {data.categories.map(c => <button key={c.id} type="button" aria-pressed={category === c.id}
            onClick={() => { selectCategory(category === c.id ? 0 : c.id); setLimit(10); if (isLink) search('') }}>
            {c.name}
          </button>)}
        </div>
        <div className="lib-scroll lib-picker" key={JSON.stringify([scope, category, query])}>
          {results.slice(0, limit).map((r, index) => <div key={r.id}>
            {(!index || results[index - 1].category !== r.category) && <strong className="lib-picker-heading">{group(data, r)}</strong>}
            <div className="lib-line">
              <div className="lib-picker-file"><b>{r.title}</b>
                {r.editions[0]?.name !== r.title && <small>{r.editions[0]?.name}</small>}
              </div>
              <Button disabled={busy} theme={bound(r, scope) ? 'borderless' : 'light'} onClick={() => toggle(r)}>{bound(r, scope) ? '解除关联' : '关联'}</Button>
            </div>
          </div>)}
          {results.length > limit && <Button theme="borderless" onClick={() => setLimit(limit + 10)}>查看更多（剩余 {results.length - limit} 份）</Button>}
          {!results.length && <div className="lib-empty" role="status">{linkedOnly ? '暂无关联资料，选择分类或搜索添加' :
            isLink ? (resolve.isFetching ? '正在查找资料…' : '未找到资料，请检查链接是否有效') :
            category && terms.length ? <>当前分类没有匹配资料<Button theme="borderless" onClick={() => selectCategory(0)}>搜索所有分类</Button></> :
            terms.length ? '未找到匹配资料，试试其他关键词' : '该分类暂无资料'}</div>}
        </div>
      </div>
    {upload && <Upload data={data} target={{product, sku: scope, skuLabel, styleLabel}} close={() => add(false)} />}
  </section>
}

function Shares() {
  const { data, isError } = useQuery({queryKey: ['shared-library','shares'], queryFn: () => api.get<Share[]>(root + '/shares')})
  const { run } = useAction()
  if (!data?.length) return <div className="lib-empty">{isError ? '读取失败，请刷新重试' : data ? '还没有分享记录' : '正在读取…'}</div>
  return <div className="lib-shares">{data.map(s => {
    const expired = !!s.expires && Date.parse(s.expires) <= Date.now()
    return <div className="lib-line" key={s.id}>
      <div><b>{s.title}</b><small>{s.owner} · {date(s.created)}</small></div>
      <span>{s.visits} 次访问 · {s.downloads} 次下载</span>
      <span>{!s.token ? '已取消' : expired ? '已过期' : s.expires ? date(s.expires) + ' 到期' : '永久有效'}</span>
      <div>{s.token && !expired && <>
        <Button theme="borderless" onClick={() => copy(external(s.token!))}>复制链接</Button>
        <Popconfirm title="取消后，客户将无法再通过此链接打开资料" onConfirm={() => run(() => api.post(root + '/shares/' + s.id + '/revoke'))}>
          <Button type="danger" theme="borderless">取消分享</Button>
        </Popconfirm></>}</div>
    </div>
  })}</div>
}

function LabelManager({ data, close, choose }: { data: Catalog; close: () => void; choose: (id: number) => void }) {
  const [current, set] = useState<Category>()
  const [value, change] = useState('')
  const { busy, run } = useAction()
  const name = value.trim()
  const count = data.rows.filter(r => r.category === current?.id).length
  const duplicate = name === '全部' || data.categories.some(c => c.id !== current?.id && c.name === name)
  return <Modal visible title="管理标签" onCancel={close} footer={null} width={500} className="lib-label-modal">
    <div className="lib-form lib-label-manager">
      <div className="lib-label-panel">
        <div className="ds-head">
          <span className="ds-icon is-sm tone-blue"><IconPriceTag size="small" /></span>
          <span className="ds-head-title">选择要管理的标签</span>
        </div>
        <div className="lib-pills">{data.categories.map(c =>
          <button key={c.id} aria-pressed={current?.id === c.id} onClick={() => {set(c); change(c.name)}}>{c.name}</button>)}
        </div>
      </div>
      {current ? <div className="lib-label-editor">
        <Input value={value} maxLength={40} placeholder="修改标签名称" onChange={change} />
        <small>{duplicate ? '这个标签已存在，请换一个名称。' : count ? count + ' 份资料正在使用，全部更换标签后才能删除。' : '改名后所有同事都会看到新名称。'}</small>
        <div className="lib-line">
          <Popconfirm title={'删除标签「' + current.name + '」？'} onConfirm={() => run(
            () => api.delete(root + '/categories/' + current.id),
            () => { choose(0); close(); Toast.success('标签已删除') })}>
            <Button type="danger" theme="borderless" disabled={busy || count > 0}>删除标签</Button>
          </Popconfirm>
          <Button theme="solid" disabled={busy || !name || duplicate || name === current.name} onClick={() => run(
            () => api.post(root + '/categories', {id:current.id, name}),
            () => { close(); Toast.success('标签已修改') })}>保存</Button>
        </div>
      </div> : <div className="lib-label-empty">
        <IconInfoCircle size="small" />
        <span>请选择要修改或删除的标签</span>
      </div>}
    </div>
  </Modal>
}

function Cover({ row }: { row: Material }) {
  const f = row.editions[0]
  const [url, show] = useState('')
  useEffect(() => {
    if (!f.mime?.startsWith('image/') || f.size > 3000000) return
    let active = true
    let src = ''
    void api.blob(versionUrl(row.id, f.version)).then(({blob}) => {
      if (active) { src = URL.createObjectURL(blob); show(src) }
    }).catch(() => {})
    return () => { active = false; if (src) URL.revokeObjectURL(src) }
  }, [row.id, f])
  const video = f.mime?.startsWith('video/')
  return <div className={'lib-cover ' + (video ? 'movie' : f.mime === 'application/pdf' ? 'pdf' : '')}>
    {url ? <img alt="" src={url} /> : <>{video ? <IconVideo size="extra-large" /> : <IconFile size="extra-large" />}<b>{f.name.split('.').pop()?.toUpperCase()}</b></>}
  </div>
}

export function LibraryHome({ internal: old }: { internal: ReactNode }) {
  const cache = useQueryClient()
  const [params, navigate] = useSearchParams()
  const { can } = usePermissions()
  const tab = params.has('material') || params.get('tab') === 'internal' ? 'internal' : params.get('tab') === 'shares' ? 'shares' : 'shared'
  const { data, isError, refetch } = useCatalog()
  const [category, choose] = useState(0)
  const [list, switchView] = useState(false)
  const [query, search] = useState('')
  const [upload, add] = useState<Material | 'new'>()
  const [relabel, move] = useState<Material>()
  const [labels, editLabels] = useState(false)
  const { run } = useAction()
  const current = data?.rows.find(r => r.id === Number(params.get('shared')))
  const rows = data?.rows.filter(r => (!category || category === r.category) && match(r, query)) ?? []
  const tabs = [['shared','共享资料'], ...(can('order:view') ? [['internal','内部资料']] : []), ['shares','分享管理']]
  return <div className="page-container">
    <PageHeader
      title="资料库"
      subtitle="共享资料、内部资料与分享管理"
      extra={data && tab === 'shared' ? <Button theme="solid" icon={<IconPlus />} onClick={() => add('new')}>上传资料</Button> : undefined}
    />
    <section className="lib-home">
    <nav>{tabs.map(([k,label]) => <button key={k} aria-pressed={tab === k} onClick={() => {choose(0); search(''); navigate({tab:k})}}>{label}</button>)}</nav>
    {tab === 'internal' ? can('order:view') ? old : '无内部资料权限' : tab === 'shares' ? <Shares /> :
      !data ? <div className="lib-empty">{isError ? <Button onClick={() => refetch()}>资料加载失败，重试</Button> : '正在加载…'}</div> : <>
        <div className="lib-line lib-tools">
          <Input prefix={<IconSearch />} value={query} onChange={search} showClear placeholder="搜索资料名称、产品或商品编码" />
          <small>{rows.length} 份资料</small>
          <div className="lib-pills"><button aria-label="卡片视图" aria-pressed={!list} onClick={() => switchView(false)}><IconGridView /></button>
            <button aria-label="列表视图" aria-pressed={list} onClick={() => switchView(true)}><IconList /></button></div>
        </div>
        <div className="lib-pills">{[{id:0,name:'全部'}, ...data.categories].map(c => <button key={c.id} aria-pressed={category === c.id} onClick={() => choose(c.id)}>{c.name}</button>)}<AddLabel data={data} select={choose} />
          <button type="button" onClick={() => editLabels(true)}>管理标签</button>
        </div>
        {labels && <LabelManager data={data} close={() => editLabels(false)} choose={choose} />}
        {!rows.length && <div className="lib-empty"><IconFile size="extra-large" />{query || category ? '未找到匹配的资料' : '暂无共享资料'}</div>}
        <div className={'lib-grid' + (list ? ' as-list' : '')}>{rows.map(r => <article key={r.id}>
            <button className="lib-open" onClick={() => navigate({shared:String(r.id)})}>
              <Cover key={r.editions[0].version} row={r} />
              <div><small>{group(data,r)} · V{r.editions[0].version}</small><strong>{r.title}</strong>
                <small>{bytes(r.editions[0].size)} · {date(r.editions[0].created)}{r.links.length ? ' · 关联 ' + r.links.length + ' 处' : ''}</small></div>
            </button>
            {matchingProducts(r, query).map(link => (
              <Link key={link.product + '-' + link.sku} to={'/products/' + link.product + (link.code ? '?sku=' + encodeURIComponent(link.code) : '')}>
                <ProductChoice src={link.image}>{link.label} {link.code}</ProductChoice>
              </Link>
            ))}
            <div className="lib-actions">
              <Button theme="borderless" icon={<IconLink />} onClick={() => copy(location.origin + internal(r.id))}>内部链接</Button>
              <ShareButton row={r} /><Download row={r} />
            </div>
            <div className="lib-actions lib-maintain">
              <Button theme="borderless" size="small" onClick={() => add(r)}>更新版本</Button>
              <Button theme="borderless" size="small" onClick={() => move(r)}>更换标签</Button>
              {data.can_delete && <Popconfirm title={`将「${r.title}」移入回收站？`} content="所有客户分享链接将立即失效，恢复资料后也不会重新生效。" okText="确认移入" onConfirm={() => run(() => api.post(root + '/' + r.id + '/trash?restore=false&confirm=true'), () => {
                void cache.invalidateQueries({queryKey: ['recycle', 'templates']})
                Toast.success('已移至回收站的「资料文件」')
              })}>
                <Button theme="borderless" type="danger" size="small" disabled={!!r.links.length} title={r.links.length ? "请先在产品档案解除关联" : undefined}>移入回收站</Button>
              </Popconfirm>}
            </div>
        </article>)}</div>
        {params.has('shared') && (current ? <Preview key={current.id} row={current} close={() => navigate({}, {replace:true})} /> :
          <Modal visible title="资料不可用" footer={null} onCancel={() => navigate({}, {replace:true})}>资料已移除或链接无效</Modal>)}
      </>}
    {upload && data && <Upload data={data} initial={category} row={upload === 'new' ? undefined : upload} close={() => add(undefined)} />}
    {relabel && data && <Modal visible title="更换标签" onCancel={() => move(undefined)} footer={null} width={480}>
      <div className="lib-form"><strong>{relabel.title}</strong>
        <div className="lib-pills">{data.categories.map(c => <button key={c.id} disabled={c.id === relabel.category}
          aria-pressed={c.id === relabel.category} onClick={() => run(
            () => api.post(root + '/' + relabel.id + '/category/' + c.id),
            () => { move(undefined); Toast.success('已更换为「' + c.name + '」') })}>{c.name}</button>)}</div>
      </div>
    </Modal>}
  </section></div>
}
