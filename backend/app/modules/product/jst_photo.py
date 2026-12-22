"""Single verified SKU photo update. No bulk writes or automatic retries."""
import json
import re
import sys
import time
from pathlib import Path


def transfer(client, code, style, identity, url, style_photo=False):
    if not re.fullmatch(r'https://crm\.mandla\.cn/api/v1/sku-photos/[0-9a-f]{64}\.jpg', url):
        return 'blocked'

    def read():
        result = client.query_sku(page_size=50, sku_ids=code)
        item, = result['datas']
        if (result.get('has_next') or item['sku_id'] != code or item['i_id'] != style
                or str(item['autoid']) != identity or not item['name']):
            raise ValueError('identity mismatch')
        return item

    item = read()
    if not style_photo and (item.get('pic_big') or item.get('pic')):
        return 'occupied'
    # 款式名和公共图属于整个系列，只核对款式下的目标规格。
    def read_style():
        result = client.query_mall_items(page_no=1, page_size=50, i_ids=[style])
        if result.get('has_next') or len(result['datas']) != 1:
            return None, None
        master = result['datas'][0]
        children = [s for s in master['skus'] if s.get('sku_id') == code]
        if master['i_id'] != style or len(children) != 1:
            return None, None
        child = children[0]
        if child.get('i_id') != style or child.get('name') != item['name']:
            return None, None
        return master, child

    master, child = read_style()
    if not child:
        return 'blocked'
    target = master if style_photo else child
    if target.get('pic') or target.get('pic_big'):
        return 'occupied'
    payload = dict(sku_id=code, i_id=style, name=item['name'])
    payload['pic' if style_photo else 'sku_pic'] = url
    response = client._signed_request('POST', 'jushuitan.itemsku.upload',
                                      {'items': [payload]}, log_to_db=False)
    ack, = response['datas']
    if not ack.get('is_success') or ack.get('sku_id') != code:
        return 'unknown'
    for delay in (0, 2):
        time.sleep(delay)
        current = read()
        if style_photo:
            latest, updated = read_style()
            def photos(row):
                return row.get('pic'), row.get('pic_big')

            def children(row):
                return {s['sku_id']: (s.get('name'), photos(s)) for s in row['skus']}

            if (updated and (latest.get('pic_big') or latest.get('pic')) == url
                    and master.get('name') == latest.get('name') and current['name'] == item['name']
                    and children(master) == children(latest) and photos(current) == photos(item)):
                return 'confirmed'
            continue
        if (current.get('pic_big') or current.get('pic')) == url:
            latest, updated = read_style()
            if (updated and current['name'] == item['name']
                    and (updated.get('pic_big') or updated.get('pic')) == url
                    and all(master.get(k) == latest.get(k) for k in ('pic', 'pic_big', 'name'))):
                return 'confirmed'
    return 'unknown'


if __name__ == '__main__':
    import contextlib
    import io
    import logging
    logging.disable(logging.CRITICAL)
    sys.path.insert(0, str(Path.cwd()))
    with contextlib.redirect_stdout(io.StringIO()):
        from app.clients.jst_client import JSTClient
        from crm_jst_budget import guard
        status = transfer(guard(JSTClient(db=None)), **json.load(sys.stdin))
    print(status)
