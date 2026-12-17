"""Process boundary for the one allowed write call on the JST bridge."""
import contextlib
import io
import json
import os
from pathlib import Path
import sys


def main():
    root = Path(sys.argv[1]).resolve()
    route = "/open/jushuitan/orders/upload"
    if sys.argv[2] != route:
        raise ValueError("Unsupported bridge endpoint")
    orders = json.load(sys.stdin)
    if not isinstance(orders, list) or len(orders) != 1:
        raise ValueError("Exactly one quote order is required")
    sys.path.insert(0, str(root))
    os.chdir(root)
    with contextlib.redirect_stdout(io.StringIO()):
        from app.clients.jst_client import JSTClient
        result = JSTClient(db=None)._signed_request("POST", route, orders, log_to_db=False)
    print(json.dumps(result, ensure_ascii=False, default=str))


if __name__ == "__main__":
    main()
