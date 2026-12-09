"""订单写回聚水潭的子进程 helper（与商品回写 jst_write.py 同套路）。

用桥接自己的解释器跑，借桥接 JSTClient 的签名/_token；本进程不碰数据库、不改 token。
三种模式：
  upload —— 官方 /open/jushuitan/orders/upload，biz 报文是**数组**（一次≤50单），
            所以走 _request 直接传 list，绕开 _signed_request 的 dict 归一化；
  query  —— 只读 orders/single/query，按 so_id+时间窗取订单状态（取消闸用）；
  shops  —— 只读 shops/query，给写回弹窗的店铺下拉用。
副作用仅 upload 模式本身；query/shops 纯读。
"""
import argparse
import contextlib
import io
import json
import logging
from pathlib import Path
import sys
from datetime import datetime, timedelta


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bridge-root', required=True, type=Path)
    parser.add_argument('--mode', required=True, choices=['upload', 'query', 'shops'])
    parser.add_argument('--orders', help='upload: JSON 数组报文')
    parser.add_argument('--so-id', help='query: 线上单号（=CRM 订单号）')
    parser.add_argument('--shop-id', help='query: 店铺编号')
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    sys.path.insert(0, str(args.bridge_root.resolve()))
    import os
    os.chdir(args.bridge_root)
    with contextlib.redirect_stdout(io.StringIO()):
        from app.clients.jst_client import JSTClient
        client = JSTClient(db=None)
        try:
            if args.mode == 'upload':
                orders = json.loads(args.orders)
                if not isinstance(orders, list) or not orders or len(orders) > 50:
                    raise ValueError('orders.upload 报文必须是 1..50 条的数组')
                method = 'jushuitan.orders.upload'
                result = client._request(
                    method, params=client._build_common_params(method),
                    body=orders, log_to_db=False,
                )
            elif args.mode == 'query':
                end = datetime.now()
                begin = end - timedelta(days=60)
                result = client._signed_request(
                    'POST', '/open/orders/single/query',
                    {'so_ids': [args.so_id], 'shop_id': int(args.shop_id),
                     'modified_begin': begin.strftime('%Y-%m-%d %H:%M:%S'),
                     'modified_end': end.strftime('%Y-%m-%d %H:%M:%S')},
                    log_to_db=False,
                )
            else:
                result = client._signed_request('POST', '/open/shops/query', {}, log_to_db=False)
            payload = {'code': str(result.get('code')), 'msg': result.get('msg'),
                       'data': result.get('data'), 'orders': result.get('orders'),
                       'shops': result.get('shops') or result.get('datas')}
        except Exception as error:  # 业务错误码/网络错误都带回去，供出箱记 last_error
            payload = {'code': getattr(error, 'code', 'EXC'), 'msg': str(error),
                       'data': None, 'orders': None, 'shops': None}
    print(json.dumps(payload, ensure_ascii=False, default=str))


if __name__ == '__main__':
    main()