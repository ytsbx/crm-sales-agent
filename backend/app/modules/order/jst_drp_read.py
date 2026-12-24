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


def main():
    bridge_root = Path(sys.argv[1]).resolve()
    params = json.loads(sys.argv[2])
    sys.path.insert(0, str(bridge_root))
    os.chdir(bridge_root)
    with contextlib.redirect_stdout(io.StringIO()):
        from app.clients.jst_client import JSTClient
        from crm_jst_budget import guard
        client = guard(JSTClient(db=None))
        if params.get("all_pages"):
            # 保留旧调用方式，分批调用时返回下一页。
            items, page = [], int(params.get("page_index", 1))
            limit = 10 if params.get("batch_pages") == 10 else 200
            next_page = None
            for _ in range(limit):
                result = client._signed_request(
                    "POST", "jushuitan.distributor.query",
                    {"page_index": page, "page_size": 50}, log_to_db=False,
                )
                chunk = parse_page(result, page)
                items.extend(chunk["items"])
                if not chunk["has_next"]:
                    break
                page += 1
            else:
                if limit == 200:
                    raise ValueError("Incomplete distributor directory")
                next_page = page
            payload = {"items": items, "next_page": next_page}
        else:
            result = client._signed_request(
                "POST", "jushuitan.distributor.query", params, log_to_db=False,
            )
            payload = parse_page(result, params["page_index"])
    print(json.dumps(payload, ensure_ascii=False, default=str))


if __name__ == "__main__":
    # Production launches helpers with -I and suppresses stderr.
    import runpy
    runpy.run_path(str(Path(__file__).resolve().parents[1] / "shipment" / "reader_exit.py"))["run"](main)
