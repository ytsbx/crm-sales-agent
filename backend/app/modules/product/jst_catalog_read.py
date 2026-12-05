"""Read one JST catalog page using the existing bridge client; emit approved fields only.

Run with the bridge's Python interpreter. No database handle, log writes or token changes.
"""
import argparse
import contextlib
import io
import json
import logging
from pathlib import Path
import sys


def parse_page(result, expected_page, *, kind="sku"):
    # The installed gateway returns both top-level and data-wrapped envelopes.
    data = result.get('data') if isinstance(result.get('data'), dict) else result
    if not isinstance(data, dict) or not isinstance(data.get('datas'), list):
        raise ValueError('Invalid catalog response')
    page, next_page = data.get('page_index'), data.get('has_next')
    if page != expected_page or type(next_page) is not bool or (next_page and not data['datas']):
        raise ValueError('Invalid catalog pagination')
    fields = ('autoid','sku_id','i_id','name','pic','pic_big','enabled')
    records = [{key:row.get(key) for key in fields} for row in data['datas']]
    if kind == 'bundle':
        for raw, record in zip(data['datas'], records):
            items = raw.get('items')
            if not isinstance(items, list):
                raise ValueError('Incomplete bundle components')
            record['items'] = [{key:item.get(key) for key in ('src_sku_id','qty')} for item in items]
    return {'page':page,'has_next':next_page,'records':records}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bridge-root', required=True, type=Path)
    parser.add_argument('--begin', required=True)
    parser.add_argument('--end', required=True)
    parser.add_argument('--page', required=True, type=int)
    parser.add_argument('--kind', choices=['sku','bundle'], default='sku')
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    sys.path.insert(0, str(args.bridge_root.resolve()))
    # Reuse the bridge's existing dotenv configuration, without copying credentials into CRM.
    import os
    os.chdir(args.bridge_root)
    with contextlib.redirect_stdout(io.StringIO()):
        from app.clients.jst_client import JSTClient
        client = JSTClient(db=None)
        try:
            if args.kind == 'bundle':
                # 官方旧网关方法；只改当前客户端实例，不修改桥接服务或其配置。
                client.METHOD_MAP = {**client.METHOD_MAP, '/open/combine/sku/query':'combine.sku.query'}
                result = client._signed_request('POST', '/open/combine/sku/query', {
                    'page_index':args.page, 'page_size':50,
                    'modified_begin':args.begin, 'modified_end':args.end,
                }, log_to_db=False)
            else:
                result = client.query_sku(page_no=args.page, page_size=100,
                                          modified_begin=args.begin, modified_end=args.end)
        finally:
            client._client.close()
    print(json.dumps(parse_page(result, args.page, kind=args.kind), ensure_ascii=False))


if __name__ == '__main__':
    try:
        main()
    except BaseException:
        # Exception text/HTTP URLs can contain credentials. Never send them to CRM or logs.
        print('{"error":"聚水潭商品读取失败，请检查授权或服务配置"}')
        sys.exit(1)
