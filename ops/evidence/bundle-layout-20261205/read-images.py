# coding: utf-8
import os,sys,json,logging,contextlib,io
logging.disable(logging.CRITICAL)
os.chdir('/opt/jst-erp-bridge');sys.path.insert(0,os.getcwd())
with contextlib.redirect_stdout(io.StringIO()):
 from app.clients.jst_client import JSTClient
 c=JSTClient(db=None)
 c.METHOD_MAP={**c.METHOD_MAP,'/open/combine/sku/query':'combine.sku.query'}
 try:
  r=c._signed_request('POST','/open/combine/sku/query',{'page_index':1,'page_size':50,'sku_ids':'993343MX-B-1205,993343MX-B-1201,993343MX-B-1202,993343MX-B-1203'},log_to_db=False)
 finally:c._client.close()
d=r.get('data') if isinstance(r.get('data'),dict) else r
rows=d.get('datas',[])
print(json.dumps({'count':len(rows),'has_next':d.get('has_next'),'records':[{'code':x.get('sku_id'),'name':x.get('name'),'enabled':x.get('enabled'),'pic':x.get('pic'),'pic_big':x.get('pic_big'),'items':[{'code':v.get('src_sku_id'),'qty':str(v.get('qty'))} for v in x.get('items',[])]} for x in rows]},ensure_ascii=False))
