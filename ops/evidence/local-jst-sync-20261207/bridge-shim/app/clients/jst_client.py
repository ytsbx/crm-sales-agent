"""Local-only JST client shim.

The real bridge and its credentials live on the CRM server.  This shim keeps
them there: every catalog call is forwarded over the existing SSH alias and
executed by the server's bridge.  No token is copied to this machine.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
from pathlib import Path

SSH_HOST = "rag"
SSH_CONFIG = str(Path.home() / ".ssh" / "config")
SSH_CONTROL = "/tmp/crm-jst-ssh-%r@%h:%p"

REMOTE_SCRIPT = r'''
import contextlib
import io
import json
import os
import sys

sys.path.insert(0, "/opt/jst-erp-bridge")
os.chdir("/opt/jst-erp-bridge")

try:
    from app.clients.jst_client import JSTClient
    client = JSTClient(db=None)
    op = payload["op"]
    with contextlib.redirect_stdout(io.StringIO()):
        if op == "sku":
            result = client.query_sku(
                page_no=payload["page_no"],
                page_size=payload["page_size"],
                modified_begin=payload["modified_begin"],
                modified_end=payload["modified_end"],
            )
        elif op == "mall":
            result = client.query_mall_items(
                page_no=payload["page_no"],
                page_size=payload["page_size"],
                i_ids=payload["i_ids"],
            )
        elif op == "signed":
            client.METHOD_MAP = {
                **client.METHOD_MAP,
                payload["path"]: payload["method_name"],
            }
            result = client._signed_request(
                payload["http_method"],
                payload["path"],
                payload["params"],
                log_to_db=False,
            )
        else:
            raise ValueError("unknown operation")
    print(json.dumps(result, ensure_ascii=False))
finally:
    try:
        client._client.close()
    except Exception:
        pass
'''


class JSTClientError(RuntimeError):
    pass


class JSTClient:
    """Drop-in subset of the server bridge client used by jst_catalog_read.py."""

    def __init__(self, db=None):
        self.db = db
        # 本地 shim 不直接调聚水潭网关，只把接口路径翻译成远程的方法名再转过去。
        # 这张表必须与远程 /opt/jst-erp-bridge 的 METHOD_MAP 保持一致，
        # 少了任何一条，_signed_request 就会把 method_name=None 传给远程并报「桥接读取失败」。
        self.METHOD_MAP = {
            "/open/shops/query": "shops.query",
            "/open/logisticscompany/query": "logisticscompany.query",
            "/open/sku/query": "sku.query",
            "/open/category/query": "category.query",
            "/open/mall/item/query": "mall.item.query",
            "/open/inventory/query": "inventory.query",
            "/open/inventory/count/query": "inventory.count.query",
            "/open/orders/single/query": "orders.single.query",
            "/open/order/action/query": "order.action.query",
            "/open/refund/single/query": "refund.single.query",
            "/open/aftersale/received/query": "aftersale.received.query",
            "/open/purchase/query": "purchase.query",
            "/open/supplier/query": "supplier.query",
            "/open/logistic/query": "logistic.query",
            "/open/orders/out/simple/query": "orders.out.simple.query",
            "/open/webapi/wmsapi/purchasein/purchaseinquery": "purchasein.query",
            "jushuitan.distributor.query": "jushuitan.distributor.query",
        }
        self._client = self

    def close(self):
        return None

    def _remote(self, payload: dict) -> dict:
        env = {
            "HOME": os.path.expanduser("~"),
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "LANG": os.environ.get("LANG", "en_US.UTF-8"),
            "LC_ALL": os.environ.get("LC_ALL", "en_US.UTF-8"),
            "TZ": os.environ.get("TZ", "Asia/Shanghai"),
        }
        payload_b64 = base64.b64encode(
            json.dumps(payload, ensure_ascii=False).encode("utf-8")
        ).decode("ascii")
        remote_script = (
            "import base64, json\n"
            f"payload = json.loads(base64.b64decode('{payload_b64}').decode('utf-8'))\n"
            + REMOTE_SCRIPT
        )
        command = [
            "/usr/bin/ssh",
            "-F", SSH_CONFIG,
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=8",
            "-o", "ControlMaster=auto",
            "-o", f"ControlPath={SSH_CONTROL}",
            "-o", "ControlPersist=600",
            SSH_HOST,
            "/usr/bin/python3.10", "-",
        ]
        completed = subprocess.run(
            command,
            input=remote_script,
            text=True,
            capture_output=True,
            timeout=90,
            env=env,
        )
        if completed.returncode != 0 or not completed.stdout.strip():
            raise JSTClientError("聚水潭桥接读取失败")
        try:
            result = json.loads(completed.stdout)
        except json.JSONDecodeError as error:
            raise JSTClientError("聚水潭桥接返回格式错误") from error
        if not isinstance(result, dict):
            raise JSTClientError("聚水潭桥接返回格式错误")
        return result

    def query_sku(self, *, page_no=1, page_size=100, modified_begin=None, modified_end=None):
        return self._remote({
            "op": "sku",
            "page_no": page_no,
            "page_size": page_size,
            "modified_begin": modified_begin,
            "modified_end": modified_end,
        })

    def query_mall_items(self, *, page_no=1, page_size=50, i_ids=None):
        return self._remote({
            "op": "mall",
            "page_no": page_no,
            "page_size": page_size,
            "i_ids": i_ids or [],
        })

    def _signed_request(self, http_method, path, params, *, log_to_db=False):
        return self._remote({
            "op": "signed",
            "http_method": http_method,
            "path": path,
            "method_name": self.METHOD_MAP.get(path),
            "params": params,
        })
