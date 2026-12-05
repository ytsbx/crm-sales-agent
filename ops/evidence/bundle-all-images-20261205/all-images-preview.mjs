import {createServer} from '/Users/zhaorongkai/Desktop/CRM-Sales-Agent-V1.1/frontend/node_modules/vite/dist/node/index.js'
import {readFileSync,writeFileSync} from 'node:fs'
const source=JSON.parse(readFileSync('/tmp/crm-product-display-20261205/bundle-source.json','utf8'))
const names={'0030201':'普通浴袋5个装;130*120（φ60/70浴桶）','0030406':'浴桶收纳袋（七巧浴桶70#）','3343MX-B-12':'七巧浴桶【G版保温款【12块板】70*65梦幻星空','0030301':'普通保温盖'}
const removed=new Set();const calls=[];writeFileSync('/tmp/crm-bundles-layout-20261205/delete-calls.json','[]');
const items=source.records.map((r,i)=>({id:100+i,sku_code:r.code,jst_bundle_code:r.code,name:r.name,status:'active',weight:null,unit_package_volume:null,components:r.items.map((v,n)=>({code:v.code,quantity:v.qty,product_id:n+1,sku_id:n+1,name:names[v.code],unit:null}))}))
const server=await createServer({root:'/Users/zhaorongkai/Desktop/CRM-Sales-Agent-V1.1/frontend',configFile:false,cacheDir:'/tmp/crm-bundles-layout-20261205/vite-cache',server:{host:'127.0.0.1',port:5198,strictPort:true},plugins:[{name:'isolated-bundle-preview',configureServer(s){s.middlewares.use(async(req,res,next)=>{
 if(req.url==='/bundle-preview'){
 res.setHeader('Content-Type','text/html');res.end(await s.transformIndexHtml(req.url,`<html><head><meta name="viewport" content="width=device-width, initial-scale=1"/></head><body style="margin:0;background:#f4f6fa"><div id="root"></div><script type="module">
import '@douyinfe/semi-ui/react19-adapter';import React from 'react';import{createRoot}from'react-dom/client';import{MemoryRouter}from'react-router-dom';import{QueryClient,QueryClientProvider}from'@tanstack/react-query';import{Toast}from'@douyinfe/semi-ui';import{useAuthStore}from'/src/shared/store/auth.ts';import Panel from'/src/modules/product/ProductBundlesPanel.tsx';import '/node_modules/@douyinfe/semi-ui/dist/css/semi.min.css';import '/src/index.css';
useAuthStore.setState({user:{id:1,name:'隔离预览',roles:['admin'],permissions:[]}});
const q=new QueryClient();const callback=(label)=>(sku)=>Toast.info(label+'：'+sku.sku_code);createRoot(document.getElementById('root')).render(React.createElement(MemoryRouter,null,React.createElement(QueryClientProvider,{client:q},React.createElement('main',{style:{maxWidth:1320,margin:'24px auto',padding:'0 24px'}},React.createElement(Panel,{productId:991,onEdit:callback('维护资料'),onImages:callback('图片资料'),onMaster:callback('来源与确认'),onToggle:callback('状态')})))));
</script></body></html>`));return }
 if(req.url?.startsWith('/api/v1/products/991/bundles')){res.setHeader('Content-Type','application/json');res.end(JSON.stringify({code:0,message:'ok',data:{items,total:items.length,page:1,page_size:20}}));return}
 if(req.url?.startsWith('/api/v1/business/sku/files/batch')){res.setHeader('Content-Type','application/json');res.end(JSON.stringify({code:0,data:{100:[901,902].filter(id=>!removed.has(id)).map(id=>({id,file_name:'test-image-'+id+'.png',mime_type:'image/png',size:100,storage_provider:'local'}))}}));return}
 if(req.url?.match(/^\/api\/v1\/files\/(901|902)\/preview/)){res.setHeader('Content-Type','image/png');res.end(readFileSync('/tmp/crm-bundles-layout-20261205/preview.png'));return}
 if(req.method==='DELETE' && req.url?.match(/^\/api\/v1\/files\/(901|902)$/)){const id=Number(req.url.split('/').pop());calls.push(id);writeFileSync('/tmp/crm-bundles-layout-20261205/delete-calls.json',JSON.stringify(calls));res.setHeader('Content-Type','application/json');if(id===902){res.statusCode=422;res.end(JSON.stringify({code:42201,message:'该图片被其他业务引用，不能删除'}));return}removed.add(id);res.end(JSON.stringify({code:0,data:null}));return}
 if(req.url?.startsWith('/api/')){res.statusCode=404;res.end();return}next()
})}}]});await server.listen();console.log('isolated bundle preview ready')
