"""Single verified SKU photo update. No bulk writes or automatic retries."""
import json
import re
import sys
import time
from pathlib import Path


def transfer(client, code, style, identity, url):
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
    if item.get('pic_big') or item.get('pic'):
        return 'occupied'
    master, = client.query_mall_items(page_no=1, page_size=50, i_ids=[style])['datas']
    if (master['i_id'] != style or master['name'] != item['name']
            or master.get('pic') or not any(s['sku_id'] == code and not s.get('pic')
                and not s.get('pic_big') for s in master['skus'])):
        return 'blocked'
    payload = dict(sku_id=code, i_id=style, name=item['name'], sku_pic=url)
    response = client._signed_request('POST', 'jushuitan.itemsku.upload',
                                      {'items': [payload]}, log_to_db=False)
    ack, = response['datas']
    if not ack.get('is_success') or ack.get('sku_id') != code:
        return 'unknown'
    for delay in (0, 2):
        time.sleep(delay)
        current = read()
        if (current.get('pic_big') or current.get('pic')) == url:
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
