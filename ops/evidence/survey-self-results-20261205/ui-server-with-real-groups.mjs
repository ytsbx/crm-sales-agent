import { createServer } from 'node:http'
import { readFileSync, existsSync } from 'node:fs'
import { join, extname } from 'node:path'
const root='/tmp/crm-survey-self-results-20261205/candidate/frontend/dist'
const questionGroups=[{"title": "服务响应", "questions": ["咨询后首次响应及时，工作时间内 10 分钟内回复", "回复完整清晰，需求一次问清，不需要反复追问", "主动同步备货、生产、发货等进度，不需催问"]}, {"title": "专业能力", "questions": ["熟悉产品规格、材质、起订量与阶梯价格，报价准确", "能给出选品、改款、包装等可行建议", "订单处理准确，规格、数量、地址、唛头无差错"]}, {"title": "服务态度", "questions": ["沟通礼貌、用语专业，尊重客户意见", "遇到问题耐心解释，愿意协助解决而非推诿", "承诺的事情能兑现，不虚报库存、交期与价格"]}, {"title": "交付与售后", "questions": ["按约定交期交货，延期提前告知并给出补救方案", "主动提供物流单号与到货跟踪，异常及时反馈", "质量/数量异常时响应快，退换补发方案合理"]}]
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
  else if(path.endsWith('/satisfaction/results'))data={summary:role==='admin'?[summary(101,'本机问卷测试'),summary(102,'其他业务员')]:[summary(101,'本机问卷测试')],items:role==='admin'?[own,other]:[own],questions:questionGroups.flatMap(group=>group.questions),question_groups:questionGroups,total:role==='admin'?2:1,page_size:20}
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
