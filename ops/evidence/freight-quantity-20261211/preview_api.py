import sys,json
from pathlib import Path
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
sys.path.insert(0,str(Path.cwd()/'backend'))
from app.modules.pricing.express_freight import ExpressEstimateRequest,estimate,public_catalog,ExpressBatchEstimateRequest,estimate_batch
class Handler(BaseHTTPRequestHandler):
 def respond(self,data,status=200):
  raw=json.dumps({'code':0 if status==200 else 40001,'message':'ok' if status==200 else str(data),'data':data},ensure_ascii=False,default=str).encode()
  self.send_response(status);self.send_header('Content-Type','application/json');self.end_headers();self.wfile.write(raw)
 def do_GET(self):
  if self.path.endswith('/logistics/express-catalog'):self.respond(public_catalog())
  elif self.path.endswith('/pricing/sku-options'):self.respond([{'id':1,'sku_code':'LOCAL-PREVIEW','name':'七巧浴桶 · 隔离验收示例','unit':'件'}])
  elif self.path.endswith('/logistics/express-packaging/1'):self.respond({'length_cm':36,'width_cm':28,'height_cm':16,'weight_kg':3.2,'unit':'件','carton_qty':10,'carton':{'length_cm':60,'width_cm':40,'height_cm':50,'weight_kg':32.5}})
  else:self.respond([],404)
 def do_POST(self):
  try:
   body=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
   self.respond(estimate_batch(ExpressBatchEstimateRequest(**body)) if self.path.endswith('express-batch-estimate') else estimate(ExpressEstimateRequest(**body)))
  except Exception as e:self.respond(str(e),422)
 def log_message(self,*args):pass
ThreadingHTTPServer(('127.0.0.1',8092),Handler).serve_forever()
