"""只读复用已有桥接客户端，从stdin收分仓SKU请求，输出库存白名单。"""
import contextlib,io,json,logging,os,sys

def parse_stock_page(r,expected_page):
    d=r.get('data') if isinstance(r.get('data'),dict) else r
    rows=d.get('inventorys')
    if rows is None:rows=d.get('datas')
    if not isinstance(rows,list) or d.get('page_index')!=expected_page or type(d.get('has_next')) is not bool:
        raise ValueError('incomplete pagination')
    return {'page':d['page_index'],'has_next':d['has_next'],
      'records':[{k:x.get(k) for k in ('sku_id','qty','order_lock','pick_lock','modified','wms_co_id')} for x in rows]}

def main():
    data=json.load(sys.stdin)
    codes=data['codes'];warehouse=data['warehouse']
    if not codes or len(codes)>100 or warehouse not in ('13673110','13708115'):
        raise ValueError('invalid request')
    logging.disable(logging.CRITICAL)
    os.chdir(sys.argv[1]);sys.path.insert(0,os.getcwd())
    with contextlib.redirect_stdout(io.StringIO()):
        from app.clients.jst_client import JSTClient
        from crm_jst_budget import guard
        c=guard(JSTClient(db=None))
        try:r=c.query_inventory(page_no=data['page'],page_size=100,wms_co_id=warehouse,sku_ids=','.join(codes))
        finally:c._client.close()
    print(json.dumps(parse_stock_page(r,data['page'])))


def failure_kind(exc):
    # Only emit allowlisted diagnostics, never provider messages or credentials.
    if type(exc).__name__ == 'Busy':
        return {'聚水潭调用排队超时': 'queue', '聚水潭调用预算已用完': 'budget',
                '聚水潭接口冷却中': 'cooldown', '聚水潭要求降低调用频率': 'throttle'}.get(str(exc), 'busy')
    code = str(getattr(exc, 'code', ''))
    if code in ('NETWORK', 'TIMEOUT'):
        return code.lower()
    if code.isdecimal() and len(code) <= 8:
        return 'api_' + code
    if isinstance(exc, ValueError):
        return 'invalid_response'
    return 'reader'


if __name__=='__main__':
    try:main()
    except Exception as exc:
        print(json.dumps({'error': failure_kind(exc)}))
        sys.exit(1)
