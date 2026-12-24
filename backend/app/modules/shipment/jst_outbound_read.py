"""Read one JST sales-outbound page using the existing bridge client; emit trimmed fields only.

Run with the bridge's Python interpreter (same pattern as product/jst_catalog_read.py).
No database handle, no log writes, no token changes. Zero side effects: query only.
"""
import argparse
import contextlib
import io
import json
import logging
from pathlib import Path
import sys

MAIN_FIELDS = (
    'io_id', 'o_id', 'so_id', 'shop_id', 'shop_name', 'created', 'io_date', 'modified', 'status',
    'order_type', 'drp_co_id_from', 'labels', 'buyer_id', 'shop_buyer_id',
    'receiver_name', 'receiver_mobile', 'pay_amount', 'buyer_paid_amount',
    'freight', 'free_amount', 'ts', 'creator_name', 'order_staff_name', 'logistics_company', 'l_id', 'currency',
)
ITEM_FIELDS = ('ioi_id', 'sku_id', 'name', 'qty', 'sale_price', 'sale_amount',
               'buyer_paid_amount', 'sale_base_price', 'order_base_price')


def parse_page(result, expected_page):
    data = result.get('data') if isinstance(result.get('data'), dict) else result
    if not isinstance(data, dict) or not isinstance(data.get('datas'), list):
        raise ValueError('Invalid outbound response')
    page, has_next = data.get('page_index'), data.get('has_next')
    if page != expected_page or type(has_next) is not bool or (has_next and not data['datas']):
        raise ValueError('Invalid outbound pagination')
    if len(data['datas']) > 50:
        raise ValueError('Outbound page exceeds official max page_size')
    records = []
    for row in data['datas']:
        record = {key: row.get(key) for key in MAIN_FIELDS}
        items = row.get('items')
        if not isinstance(items, list):
            raise ValueError('Outbound record missing items list')
        record['items'] = [
            {**{key: item.get(key) for key in ITEM_FIELDS},
             **({'cost_price': item['inout_item_flds'].get('cost_price')}
                if isinstance(item.get('inout_item_flds'), dict) else {}),
             **{key: item[key] for key in ('oi_id', 'unit', 'combine_sku_id', 'combine_sku_qty') if item.get(key) is not None}}
            for item in items
        ]
        records.append(record)
    return {'page': page, 'has_next': has_next, 'data_count': data.get('data_count'), 'records': records}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bridge-root', required=True, type=Path)
    parser.add_argument('--params', required=True, help='JSON: page_index/modified_begin/modified_end/date_type')
    args = parser.parse_args()
    params = json.loads(args.params)
    page = int(params.get('page_index', 1))
    logging.disable(logging.CRITICAL)
    sys.path.insert(0, str(args.bridge_root.resolve()))
    import os
    os.chdir(args.bridge_root)
    with contextlib.redirect_stdout(io.StringIO()):
        from app.clients.jst_client import JSTClient
        from crm_jst_budget import guard
        client = guard(JSTClient(db=None))
        request = {
            'page_index': page,
            'page_size': 50,
            'inout_item_flds': ['cost_price', 'cost_amount', 'lock_cost_price'],
        }
        for key in ('modified_begin', 'modified_end', 'io_ids'):
            if key in params:
                request[key] = params[key]
        if not request.get('io_ids') and not (request.get('modified_begin') and request.get('modified_end')):
            raise ValueError('Outbound query requires an ID list or a complete time window')
        if params.get('date_type') is not None:
            request['date_type'] = int(params['date_type'])
        result = client._signed_request('POST', '/open/orders/out/simple/query', request, log_to_db=False)
        data = parse_page(result, page)
    print(json.dumps(data, ensure_ascii=False, default=str))


if __name__ == "__main__":
    # Production launches helpers with -I and suppresses stderr.
    import runpy
    runpy.run_path(str(Path(__file__).resolve().parents[1] / "shipment" / "reader_exit.py"))["run"](main)
