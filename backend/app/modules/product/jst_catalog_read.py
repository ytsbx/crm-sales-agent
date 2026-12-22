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
from urllib.parse import urlsplit


def parse_page(result, expected_page, *, kind="sku"):
    # The installed gateway returns both top-level and data-wrapped envelopes.
    data = result.get('data') if isinstance(result.get('data'), dict) else result
    if not isinstance(data, dict) or not isinstance(data.get('datas'), list):
        raise ValueError('Invalid catalog response')
    page, next_page = data.get('page_index'), data.get('has_next')
    if page != expected_page or type(next_page) is not bool or (next_page and not data['datas']):
        raise ValueError('Invalid catalog pagination')
    fields = ('autoid','sku_id','i_id','name','pic','pic_big','enabled','cost_price','sale_price','market_price','weight')
    records = [{key:row.get(key) for key in fields if key in row or not key.endswith('_price')}
               for row in data['datas']]
    for raw, record in zip(data['datas'], records):
        if 'remark' in raw:
            record['remark'] = raw['remark']
    if kind == 'sku':
        for raw, record in zip(data['datas'], records):
            for key in ('properties_value', 'color', 'unit'):
                if key in raw:
                    record[key] = raw[key]
    if kind == 'bundle':
        for raw, record in zip(data['datas'], records):
            items = raw.get('items')
            if not isinstance(items, list):
                raise ValueError('Incomplete bundle components')
            record['items'] = [{key:item.get(key) for key in ('src_sku_id','qty')} for item in items]
    return {'page':page,'has_next':next_page,'records':records}


def _style_images(row):
    """Return usable style-level pictures, in preferred order."""
    images = []
    for key in ('pic_big', 'pic'):
        candidate = str(row.get(key) or '').strip()
        if not candidate:
            continue
        try:
            url = urlsplit(candidate)
        except ValueError:
            continue
        if url.scheme == 'https' and url.hostname and not url.username and not url.password:
            if candidate not in images:
                images.append(candidate)
    return images


def read_style_info(client, style_ids):
    """Read the parent style name and main image from the mall item record."""
    ids = list(dict.fromkeys(style_ids))
    info = {}
    for offset in range(0, len(ids), 20):
        batch = ids[offset:offset + 20]
        result = client.query_mall_items(page_no=1, page_size=50, i_ids=batch)
        data = result.get('data') if isinstance(result.get('data'), dict) else result
        if not isinstance(data, dict) or not isinstance(data.get('datas'), list) or data.get('has_next') is not False:
            raise ValueError('Incomplete style response')
        for row in data['datas']:
            code, name = row.get('i_id'), row.get('name')
            if code not in batch or code in info or not isinstance(name, str) or not name.strip() or len(name.strip()) > 200:
                raise ValueError('Invalid style identity or name')
            images = _style_images(row)
            info[code] = {'name': name.strip(), 'image': images[0] if images else None, 'images': images}
    return info


def read_style_names(client, style_ids):
    return {code: values['name'] for code, values in read_style_info(client, style_ids).items()}


def checked_catalog(result, kind="sku"):
    page = parse_page(result, 1)
    body = result.get('data') if isinstance(result.get('data'), dict) else result
    rows = page['records']
    if (result.get('issuccess') is not True or result.get('code') != 0 or page['has_next']
            or body.get('data_count') != len(rows) or body.get('page_count') != int(bool(rows))):
        raise ValueError('Incomplete SKU lookup')
    # Keep the daily identity check compatible. The review only uses top-level
    # catalog fields, never component prices. Preserve omitted vs explicit null.
    return [dict(sku_id=r['sku_id'], enabled=r['enabled'],
                 autoid=r['sku_id'] if kind == 'bundle' else r['autoid'],
                 catalog={key: raw[key] for key in (*r, 'currency', 'currency_code') if key in raw})
            for r, raw in zip(rows, body['datas'])]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bridge-root', required=True, type=Path)
    parser.add_argument('--begin')
    parser.add_argument('--end')
    parser.add_argument('--page', default=1, type=int)
    parser.add_argument('--style-ids')
    parser.add_argument('--check-codes')
    parser.add_argument('--kind', choices=['sku','bundle'], default='sku')
    args = parser.parse_args()
    if not args.style_ids and not args.check_codes and (not args.begin or not args.end):
        parser.error('begin and end are required for catalog pages')
    logging.disable(logging.CRITICAL)
    sys.path.insert(0, str(args.bridge_root.resolve()))
    # Reuse the bridge's existing dotenv configuration, without copying credentials into CRM.
    import os
    os.chdir(args.bridge_root)
    with contextlib.redirect_stdout(io.StringIO()):
        from app.clients.jst_client import JSTClient
        from crm_jst_budget import guard
        client = guard(JSTClient(db=None))
        try:
            if args.check_codes:
                codes = json.loads(args.check_codes)
                if not isinstance(codes, list) or not 1 <= len(codes) <= 50 or any(
                        not isinstance(c, str) or not c.strip() or ',' in c or len(c) > 64 for c in codes):
                    raise ValueError('Invalid SKU codes')
                if args.kind == 'bundle':
                    client.METHOD_MAP = {**client.METHOD_MAP, '/open/combine/sku/query':'combine.sku.query'}
                    result = client._signed_request('POST', '/open/combine/sku/query', {
                        'page_index':1, 'page_size':50, 'sku_ids':','.join(codes)}, log_to_db=False)
                else:
                    result = client.query_sku(page_no=1, page_size=100, sku_ids=','.join(codes))
                data = checked_catalog(result, args.kind)
            elif args.style_ids:
                ids = args.style_ids.split(',')
                if not 1 <= len(ids) <= 20 or any(not code.strip() or len(code) > 64 for code in ids):
                    raise ValueError('Invalid style ids')
                style_info = read_style_info(client, ids)
                data = {
                    'style_names': {code: values['name'] for code, values in style_info.items()},
                    'style_info': style_info,
                }
            elif args.kind == 'bundle':
                # 官方旧网关方法；只改当前客户端实例，不修改桥接服务或其配置。
                client.METHOD_MAP = {**client.METHOD_MAP, '/open/combine/sku/query':'combine.sku.query'}
                result = client._signed_request('POST', '/open/combine/sku/query', {
                    'page_index':args.page, 'page_size':50,
                    'modified_begin':args.begin, 'modified_end':args.end,
                }, log_to_db=False)
            else:
                result = client.query_sku(page_no=args.page, page_size=100,
                                          modified_begin=args.begin, modified_end=args.end)
            if not args.style_ids and not args.check_codes:
                data = parse_page(result, args.page, kind=args.kind)
                if args.kind == 'sku':
                    ids = [row['i_id'] for row in data['records'] if row.get('i_id')]
                    info = read_style_info(client, ids)
                    for row in data['records']:
                        style = info.get(row.get('i_id')) or {}
                        row['style_name'] = style.get('name')
                        row['style_image'] = style.get('image')
                        row['style_images'] = style.get('images') or []
        finally:
            client._client.close()
    print(json.dumps(data, ensure_ascii=False))


if __name__ == '__main__':
    try:
        main()
    except BaseException:
        # Exception text/HTTP URLs can contain credentials. Never send them to CRM or logs.
        print('{"error":"聚水潭商品读取失败，请检查授权或服务配置"}')
        sys.exit(1)
