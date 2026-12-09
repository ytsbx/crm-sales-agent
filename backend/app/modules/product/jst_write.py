"""Upload one itemsku batch to JST through the existing bridge client; emit the raw result.

Run with the bridge's Python interpreter (same pattern as jst_catalog_read.py).
No database handle, no log writes, no token changes. Side effect: the upload itself.
"""
import argparse
import contextlib
import io
import json
import logging
from pathlib import Path
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bridge-root', required=True, type=Path)
    parser.add_argument('--items', required=True, help='JSON list of itemsku upload rows')
    args = parser.parse_args()
    items = json.loads(args.items)
    if not isinstance(items, list) or not items or len(items) > 150:
        raise ValueError('itemsku upload batch must be 1..150 rows')
    logging.disable(logging.CRITICAL)
    sys.path.insert(0, str(args.bridge_root.resolve()))
    import os
    os.chdir(args.bridge_root)
    with contextlib.redirect_stdout(io.StringIO()):
        from app.clients.jst_client import JSTClient
        client = JSTClient(db=None)
        try:
            result = client._signed_request(
                'POST', 'jushuitan.itemsku.upload', {'items': items}, log_to_db=False,
            )
            payload = {'code': str(result.get('code')), 'msg': result.get('msg'),
                       'data': result.get('data')}
        except Exception as error:  # 业务错误码/网络错误都带回去，供出箱记 last_error
            payload = {'code': getattr(error, 'code', 'EXC'), 'msg': str(error), 'data': None}
    print(json.dumps(payload, ensure_ascii=False, default=str))


if __name__ == '__main__':
    main()