import json,re
from pathlib import Path
root=Path('ops/evidence/freight-redesign-20261211')
books=json.loads((root/'workbook-cells.json').read_text())
sheets={s['sheet']:{c['cell']:c['value'] for row in s['rows'] for c in row} for s in books[1]['sheets']}
def province(v):
 for suffix in ['维吾尔自治区','壮族自治区','回族自治区','自治区','省','市']:
  if v.endswith(suffix):v=v[:-len(suffix)]
 return '内蒙古' if v=='内蒙' else v
carriers=[]
def carrier(name,origin,cols,start,end,rounding,divisor='8000',**extra):
 s=sheets[origin+name];zones={}; regions={}
 for row in range(start,end+1):
  z=s.get('A'+str(row));p=s.get(('E' if name=='极兔' else 'B')+str(row))
  if z and p:regions[province(p)]=z
 for row in range(2,8):
  zone=s.get('A'+str(row))
  if not zone or zone=='重量向上取整':continue
  tiers=[]
  for col,limit in cols:
   v=s.get(col+str(row))
   if v is None:continue
   tier={'up_to':limit}
   if isinstance(v,(int,float)):tier['flat']=str(v)
   elif re.fullmatch(r'\d+(?:\.\d+)?\+\d+(?:\.\d+)?',str(v)):
    tier['base'],tier['per_kg']=str(v).split('+')
   elif v=='12元/kg':tier.update(base='0',per_kg='12')
   else:continue
   tiers.append(tier)
  if tiers:zones[zone]=tiers
 item={'name':origin+name,'origin':origin,'zones':zones,'provinces':regions,'rounding':rounding,'divisor':divisor,'source':f'运费报价 · {origin+name}','notes':[],**extra}
 carriers.append(item);return item
carrier('申通','金华',[('B','0.3'),('C','1'),('D','2'),('E','3'),('F',None)],8,38,'integer_half_up',volume_trigger='sum90')
carrier('韵达','金华',[('B',None)],9,39,'half_kg_up',minimum_exclusive='3',notes=['原表仅列3kg以上价格；计泡系数暂按8000估算。'])
yto=carrier('圆通','金华',[('C',None)],8,35,'integer_up',minimum_exclusive='3',notes=['采用10月13日修改列；重量按整公斤向上取整估算，原表未注明进位规则。','长条浴桶、小怪兽产品专用一口价未自动套用。'])
yto['zones']['新疆西藏']=[{'up_to':None,'base':'15','per_kg':'13'}]
yto['provinces'].update({'新疆':'新疆西藏','西藏':'新疆西藏'})
carrier('申通','山东',[('B','1'),('C','2'),('D','3'),('E','20'),('F','30')],10,38,'none',notes=['3kg以上按原表示例：面单费＋完整计费重量×单价，不减首重。','超过30kg或缺少明确目的地分区时不出价。'])
jt=carrier('极兔','金华',[('B','0.5'),('C','1'),('D','2'),('E','3'),('F','10'),('G','20')],12,42,'integer_up',divisor='6000',volume_trigger='side50_sum90',max_weight='20',max_side='80',max_sum='120',notes=['价格按单元格取值；计泡门槛及6000系数、限长限重来自附图。'])
jt['zones']['偏远']=[{'up_to':'20','base':'0','per_kg':'12'}]
jt['provinces'].update({'新疆':'偏远','西藏':'偏远'})
s=sheets['山东中通'];regions={};zones={}
for row in range(3,34):
 p=province(s['C'+str(row)])
 regions[p]=p
 zones[p]=[{'up_to':limit,'flat':str(s[col+str(row)])} for col,limit in [('D','1'),('E','2'),('F','3')]]+[{'up_to':None,'base':str(s['G'+str(row)]),'per_kg':str(s['H'+str(row)])}]
carriers.append({'name':'山东中通','origin':'山东','zones':zones,'provinces':regions,'rounding':'none','divisor':'8000','source':'运费报价 · 山东中通','notes':['3kg以上按原表3.08kg示例保留实际计费重量，不减首重。','原表注明不含税、需自行送到分拨中心。']})
regions={};zones={}
for idx,(names,base,price) in enumerate([('浙江 江苏 上海 安徽','4','0.8'),('广东 天津 山东 福建 江西 河北 河南 湖北 湖南','4','1.2'),('山西 陕西 贵州 重庆 广西 四川 辽宁 黑龙江 吉林 云南','4','1.5'),('海南 甘肃 内蒙古 宁夏 青海','4','5'),('新疆 西藏','14','14'),('北京','4','2.5')]):
 z=str(idx);zones[z]=[{'up_to':'50','base':base,'per_kg':price}]
 for p in names.split():regions[p]=z
carriers.append({'name':'金华中通','origin':'金华','zones':zones,'provinces':regions,'rounding':'integer_up','divisor':'8000','max_weight':'50','source':'运费报价 · 金华中通附图','notes':['面单费不含首重：面单费＋完整计费公斤数×单价。']})
packaging=json.loads((root/'packaging-candidates.json').read_text())
packages=[{'id':i+1,'name':r['name'],'source':r['source_sheet']+' '+r['source_cell'],'bulk_dimensions':r['bulk_dimensions'],'express_dimensions':r['express_dimensions'],'weight_kg':r['weight_kg']} for i,r in enumerate(packaging)]
result={'version':'2026-12-11','notice':'参考估算，最终以承运商实际账单为准；表格与截图冲突时优先表格单元格。','carriers':carriers,'packages':packages}
p=Path('backend/app/modules/pricing/freight_catalog.json');p.write_text(json.dumps(result,ensure_ascii=False,indent=2))
print('carriers',len(carriers),'packages',len(packages),'province routes',sum(len(c['provinces']) for c in carriers))
