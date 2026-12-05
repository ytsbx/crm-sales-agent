import { createServer } from 'node:http'
import { readFileSync, existsSync } from 'node:fs'
import { join, extname } from 'node:path'
const root='/tmp/crm-survey-self-results-20261205/candidate/frontend/dist'
const actor=role=>({id:101,name:'本机问卷测试',username:'survey-test',roles:[role],permissions:['customer:view'],data_scope:'all'})
const own={id:'synthetic-own',name:'本机问卷测试',created_at:'2026-12-05T01:00:00Z',score:100,grade:'非常满意',needs_followup:false,answers:{customer_name:'自己的测试客户',order_number:'TEST-OWN',scores:Array(12).fill(5),suggestions:'自己的建议'}}
const other={...own,id:'synthetic-other',name:'其他业务员',answers:{...own.answers,customer_name:'他人的测试客户'}}
const summary=(id,name)=>({salesperson_id:id,name,count:1,average:100,passing:1,needs_followup:0})
const server=createServer((req,res)=>{
 const url=new URL(req.url,'http://localhost');const path=url.pathname
 if(path.startsWith('/test-login/')){
  const role=path.split('/').at(-1)
  res.setHeader('Content-Type','text/html');res.end(`<script>localStorage.setItem('crm-auth',JSON.stringify({state:{token:'synthetic-${role}',user:${JSON.stringify(actor(role))}},version:0}));location.replace('/settings?tab=profile')</script>`);return
 }
 if(path.startsWith('/api/')){
  const role=req.headers.authorization?.includes('admin')?'admin':'salesperson';let data={}
  if(path.endsWith('/auth/me'))data=actor(role)
  else if(path.includes('/permissions'))data={permissions:['customer:view'],names:{'customer:view':'查看客户'}}
  else if(path.endsWith('/satisfaction/results'))data={summary:role==='admin'?[summary(101,'本机问卷测试'),summary(102,'其他业务员')]:[summary(101,'本机问卷测试')],items:role==='admin'?[own,other]:[own],questions:Array.from({length:12},(_,i)=>'评价问题'+(i+1)),total:role==='admin'?2:1,page_size:20}
  else if(path.endsWith('/satisfaction/my-link'))data={path:'/customer-survey/test-only',public_url:null}
  else if(path.includes('unread'))data={count:0,unread_count:0}
  else if(path.includes('notification'))data={items:[],total:0}
  else if(path.includes('users')||path.endsWith('/orders')||path.endsWith('/opportunities'))data={items:[],total:0}
  res.setHeader('Content-Type','application/json');res.end(JSON.stringify({code:0,message:'ok',data}));return
 }
 const file=join(root,path==='/'?'index.html':path)
 const target=existsSync(file)&&extname(file)?file:join(root,'index.html')
 res.setHeader('Content-Type',({'.js':'text/javascript','.css':'text/css','.svg':'image/svg+xml'})[extname(target)]??'text/html')
 res.end(readFileSync(target))
})
server.listen(18793,'127.0.0.1',()=>console.log('Isolated UI fixture http://127.0.0.1:18793'))
