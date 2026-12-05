import { useState } from 'react'
import { Link } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { Button, Input, Select, Table, SideSheet } from '@douyinfe/semi-ui'
import { api } from '../../shared/api/client'
import type { PageResult, Sku } from '../../shared/types'
import { formatBeijingTime } from '../../shared/beijing-time'
import PageHeader from '../../shared/components/PageHeader'
import SectionCard from '../../shared/components/SectionCard'
import './ProductInventoryPage.css'

type Stock = {name:string;qty:string|null;order_lock:string|null;pick_lock:string|null;source_modified_at:string|null;synced_at:string|null;sync_status:string}
interface Row extends Sku { warehouses: Record<string,Stock> }
const qty=(value:string|null)=>value==null?'无记录':value.replace(/(\.\d*?)0+$/, '$1').replace(/\.$/,'')
export default function ProductInventoryPage(){
 const [input,setInput]=useState(''),[keyword,setKeyword]=useState(''),[page,setPage]=useState(1),[size,setSize]=useState(10)
 const [state,setState]=useState<string|undefined>(),[detail,setDetail]=useState<Row|null>(null)
 const query=useQuery({queryKey:['product-inventory',keyword,state,page,size],queryFn:()=>api.get<PageResult<Row>>('/product-inventory',{keyword,stock_state:state,page,page_size:size}),refetchInterval:60000})
 const stockLabel=(stock:Stock)=>stock.qty!=null?qty(stock.qty):!stock.synced_at?(stock.sync_status==='failed'?'同步失败':'待同步'):'无记录'
 const warehouse=(row:Row,code:string)=>{const stock=row.warehouses[code];return <div style={{textAlign:'left',whiteSpace:'normal'}}>
  <div style={{fontSize:18,fontWeight:600,color:stock.qty==null?'var(--crm-text-3)':'var(--crm-text-1)'}}>{stockLabel(stock)}</div>
  <div style={{fontSize:12,color:'var(--crm-text-3)',marginTop:4}}>{stock.sync_status==='failed'?'同步失败，保留上次数据':stock.synced_at?`同步于 ${formatBeijingTime(stock.synced_at)}`:'尚未同步'}</div>
 </div>}
 return <div className="page-container"><PageHeader title="产品库存" subtitle="按具体规格查看山东、金华库存，包装资料独立维护"/>
 <SectionCard className="auto-height"><div className="toolbar" style={{flexWrap:'wrap'}}>
 <Input placeholder="搜索商品名称或SKU编码" value={input} onChange={setInput} onEnterPress={()=>{setKeyword(input.trim());setPage(1)}} style={{width:300,maxWidth:'100%'}}/>
 <Button theme="borderless" onClick={()=>{setKeyword(input.trim());setPage(1)}}>查询</Button>
 <Select placeholder="库存情况" showClear value={state} onChange={v=>{setState(v as string|undefined);setPage(1)}} optionList={[{value:'positive',label:'任一仓有库存'},{value:'zero',label:'任一仓零库存'},{value:'missing',label:'任一仓无记录或未同步'}]} style={{width:200}}/>
 <div style={{flex:1}}/><Button theme="outline" onClick={()=>void query.refetch()} loading={query.isFetching}>刷新页面</Button></div>
 <div style={{fontSize:12,color:'var(--crm-text-3)',marginBottom:16}}>显示聚水潭库存量，未扣减订单或拣货锁定；“无记录”不等于零库存。</div>
 {query.isError?<Button onClick={()=>void query.refetch()}>读取失败，点击重试</Button>:<Table<Row> className="product-inventory-table" rowKey="id" dataSource={query.data?.items??[]} loading={query.isLoading} columns={[
 {title:'商品 / 规格',width:'36%',align:'left',render:(_:unknown,row:Row)=><div style={{display:'flex',gap:12,alignItems:'center',textAlign:'left',whiteSpace:'normal'}}>
 {row.source_image_url?<img src={row.source_image_url} alt="" referrerPolicy="no-referrer" style={{width:48,height:48,flexShrink:0,objectFit:'contain',borderRadius:8}}/>:<div style={{width:48,height:48,background:'var(--crm-bg)',borderRadius:8,flexShrink:0}}/>}
 <div style={{minWidth:0,overflowWrap:'anywhere'}}><Link to={`/products/${row.product_id}`}>{row.name||row.product_name}</Link><div style={{color:'var(--crm-text-3)',fontSize:12,marginTop:4}}>{row.sku_code}{row.status !== 'active' && <span style={{marginLeft:8}}>· {'不可用'}</span>}</div></div></div>},
 {title:'山东库存',width:'24%',align:'left',render:(_:unknown,row:Row)=>warehouse(row,'13673110')},
 {title:'金华库存',width:'24%',align:'left',render:(_:unknown,row:Row)=>warehouse(row,'13708115')},
 {title:'包装与详情',width:'16%',align:'left',render:(_:unknown,row:Row)=><button className="crm-text-action" type="button" onClick={()=>setDetail(row)}>查看资料</button>}
 ]} pagination={{currentPage:page,pageSize:size,total:query.data?.total??0,showSizeChanger:true,pageSizeOpts:[10,20,50],onPageChange:setPage,onPageSizeChange:v=>{setSize(v);setPage(1)}}}/>}</SectionCard>
 <SideSheet style={{maxWidth:'100vw'}} title={detail?.name||'商品资料'} visible={!!detail} onCancel={()=>setDetail(null)} width={560}>
 {detail&&<div style={{display:'grid',gap:20}}>
 {(['bulk','express'] as const).map(mode=><SectionCard key={mode} title={mode==='bulk'?'大货包装':'快递包装'}>
 <div>尺寸：{detail[`${mode}_length`]!=null&&detail[`${mode}_width`]!=null&&detail[`${mode}_height`]!=null?`${detail[`${mode}_length`]} × ${detail[`${mode}_width`]} × ${detail[`${mode}_height`]} mm`:'未维护'}</div>
 <div style={{marginTop:8}}>含包装重量：{detail[`${mode}_gross_weight`]==null?'未维护':`${detail[`${mode}_gross_weight`]} kg`}</div></SectionCard>)}
 <div>整件尺寸：{[detail.carton_length,detail.carton_width,detail.carton_height].every(v=>v!=null)?`${detail.carton_length} × ${detail.carton_width} × ${detail.carton_height} mm`:'未维护'}<br/>每件装数：{detail.carton_qty??'未维护'}<br/>整件毛重：{detail.carton_weight==null?'未维护':`${detail.carton_weight} kg`}</div>
 {Object.entries(detail.warehouses).map(([code,stock])=><SectionCard key={code} title={stock.name}>
 <div>库存量：{stockLabel(stock)}</div><div>订单锁定：{qty(stock.order_lock)}　拣货锁定：{qty(stock.pick_lock)}</div>
 <div style={{fontSize:12,color:'var(--crm-text-3)',marginTop:8}}>仓库更新时间：{stock.source_modified_at?formatBeijingTime(stock.source_modified_at):'未提供'}<br/>最近同步：{stock.synced_at?formatBeijingTime(stock.synced_at):'尚未同步'}</div></SectionCard>)}
 <Link to={`/products/${detail.product_id}`}>进入产品详情维护包装资料</Link></div>}
 </SideSheet></div>
}
