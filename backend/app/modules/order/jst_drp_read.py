"""聚水潭分销商列表只读读取（jushuitan.distributor.query）。"""
import contextlib
import io
import json
import os
from pathlib import Path
import sys


def parse_page(result, page):
    datas = result.get("datas")
    if (str(result.get("code")) != "0" or result.get("page_index") != page
            or type(result.get("has_next")) is not bool or not isinstance(datas, list)
            or (result.get("has_next") and not datas)):
        raise ValueError("Invalid distributor page")
    return {"items": datas, "has_next": result["has_next"]}


if __name__ == "__main__":
    bridge_root = Path(sys.argv[1]).resolve()
    params = json.loads(sys.argv[2])
    sys.path.insert(0, str(bridge_root))
    os.chdir(bridge_root)
    with contextlib.redirect_stdout(io.StringIO()):
        from app.clients.jst_client import JSTClient
        result = JSTClient(db=None)._signed_request(
            "POST", "jushuitan.distributor.query", params, log_to_db=False,
        )
    print(json.dumps(parse_page(result, params["page_index"]), ensure_ascii=False, default=str))
