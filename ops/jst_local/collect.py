"""Mac-side private browser worker. No remote commands, executable paths or URLs."""
import base64
from datetime import date
import json
import os
from pathlib import Path
import re
import selectors
import signal
import stat
import subprocess
import time


MIB = 1024 * 1024
FILE_MAX = 12 * MIB
TIMES = {
    "export.cjs": 285, "pending_scope.cjs": 110, "refund_scope.cjs": 93,
    "split_logs.cjs": 143, "outbound_cost.cjs": 200, "sales_report.cjs": 94,
    "supply_prices.cjs": 157, "supply_profit.cjs": 69, "profit_fetch.cjs": 118,
    "report.cjs": 2350, "jst_order_web_browser.cjs": 70, "jst_supply_browser.cjs": 38,
}
EXPORT_FLAGS = {"--check-only", "--cost", "--pricing", "--split-references",
                "--split-parents", "--special-labels"}
XLSX = re.compile(r"订单_[0-9_]+\.xlsx")
ERR = {
    "CRM_PROFILE_BUSY", "CRM_LOGIN_REQUIRED", "CRM_COMPANY_MISMATCH", "CRM_INTERVENTION", "CRM_ORDER_EVIDENCE_INCOMPLETE",
    "CRM_EDGE_OFFLINE", "CRM_DOCUMENT_CHANGED", "CRM_OFF_HOURS", "CRM_EDGE_ACTION_FAILED",
    "CRM_EDGE_PAGE_FAILED", "CRM_TARGET_NOT_FOUND", "CRM_AMBIGUOUS_TARGET","CRM_EXPORT_FAILED",
    "登录已失效", "聚水潭登录已失效，请人工登录", "要求短信验证，暂停自动导出",
    "同条件导出冷却中", "内部订单号筛选值不一致", "未找到：指定订单的结果数",
    "未找到：对应的可见内部订单号", "未找到：订单菜单", "未找到：订单表",
    "未找到：导出已筛订单", "未找到：导出确认说明", "服务器未按时收到文件",
    "导出文件名异常", "聚胜算接口拒绝查询或限流，暂停本批", "聚胜算页面等待超时",
    "聚胜算筛选条件未通过核验", "聚胜算报表结构未通过核验", "聚胜算批次查询失败",
}


def _safe_error(raw):
    messages = raw.decode("utf-8", "replace").splitlines()
    for marker in ("CRM_COMPANY_MISMATCH", "CRM_LOGIN_REQUIRED"):
        if marker in messages:
            return marker
    for msg in reversed(messages):
        if msg in ERR or re.fullmatch(r"CRM_SCOPE_PARTIAL:[0-9]{1,16}(?:,[0-9]{1,16}){0,49}", msg):
            return msg
    return "CRM_LOCAL_FAILED"


def _check(condition):
    if not condition:
        raise ValueError()


def _ids(values, limit, pattern=r"[1-9][0-9]{0,15}"):
    _check(isinstance(values, list) and 0 < len(values) <= limit and
           all(isinstance(v, str) and re.fullmatch(pattern, v) for v in values) and
           len(set(values)) == len(values))


def _dates(first, last, days):
    _check(all(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", d) for d in (first, last))
           and 0 <= (date.fromisoformat(last) - date.fromisoformat(first)).days <= days)


def _validate(script, args, data, op):
    """Only permit the narrow forms emitted by the CRM task runners."""
    _check(script in TIMES and isinstance(args, list) and len(args) <= 51 and
           all(isinstance(a, str) and len(a) <= 100 for a in args))
    _check(isinstance(data, str) and len(data) <= 65536)
    _check(op in (("feed", "close") if script == "profit_fetch.cjs" else ("run",)))
    if op == "close":
        _check(not args and not data)
        return b""
    if script == "report.cjs":
        _check(len(args) == 2 or (len(args) == 3 and args[2] == "--estimates"))
        _dates(*args[:2], 30)
        if len(args) == 3:
            _ids(json.loads(data), 300, r"[A-Za-z0-9_-]{2,100}")
            return data.encode()
    elif script in ("profit_fetch.cjs", "supply_profit.cjs"):
        _check(not args)
        batch = json.loads(data)
        _dates(batch["start"], batch["end"], 30)
        _check(set(batch) <= {"orders", "start", "end", "byOid"})
        items, by_oid = batch["orders"], batch.get("byOid", False)
        _check(isinstance(items, list) and type(by_oid) is bool)
        _ids([i["oid"] for i in items], 25, r"[1-9][0-9]{0,17}")
        _check(all(set(i) <= {"oid", "offline", "tracking"} and
                   type(i.get("offline", False)) is bool for i in items))
        if by_oid:
            _check(len(items) == 1 and batch["start"] == batch["end"] and
                   "offline" in items[0] and "tracking" not in items[0])
        else:
            _ids([i["tracking"] for i in items], 25, r"[A-Za-z0-9_-]{2,100}")
        # One and only one line goes to the persistent process.
        return (json.dumps(batch, separators=(",", ":")) + "\n").encode()
    elif script == "supply_prices.cjs":
        _check(not args)
        partner, = json.loads(data)
        _check(set(partner) == {"id", "name", "codes"} and
               re.fullmatch(r"[0-9]{1,24}", str(partner["id"])) and
               isinstance(partner["name"], str) and 0 < len(partner["name"]) <= 256)
        _ids(partner["codes"], 8, r"[^,，\x00-\x1f]{1,256}")
        return data.encode()
    elif script in ("jst_supply_browser.cjs", "jst_order_web_browser.cjs"):
        _check(not args)
        body = json.loads(data)
        _check(set(body) == {"oid_list"})
        _ids(body["oid_list"], 300 if script == "jst_supply_browser.cjs" else 50,
             r"[1-9][0-9]{0,18}")
        _check(all(int(v) < 2**63 for v in body["oid_list"]))
        return data.encode()
    elif script == "export.cjs":
        if args[:1] == ["--split-parents"]:
            _ids(args[1:], 12, r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
        else:
            _ids(args[1:] if args and args[0] in EXPORT_FLAGS else args, 50)
    elif script == "pending_scope.cjs":
        _ids(args[1:] if args[:1] == ["--sent-split"] else args, 20)
    elif script == "refund_scope.cjs":
        if args[:1] == ["--supply-cases"]:
            _ids(args[1:], 14)
        elif args[:1] == ["--sent-partner"]:
            _check(len(args)>=4 and re.fullmatch(r"[1-9][0-9]{0,15}", args[1]) and
                   re.fullmatch(r"[一-龥A-Za-z0-9（）()·-]{2,80}",args[2]))
            _ids(args[3:],10)
        else:
            _ids(args, 6)
    elif script == "outbound_cost.cjs":
        _ids(args, 50, r"[1-9][0-9]{0,17}")
    elif script == "split_logs.cjs":
        _dates(*args[:2], 150)
        _ids(args[2:], 12)
    elif script == "sales_report.cjs":
        _ids(args[1:] if args[:1] == ["--profit"] else args, 15, r"[A-Za-z0-9_.-]{1,100}")
    else:
        raise ValueError()
    _check(not data)
    return b""


def _exchange(proc, data, seconds, limit, feed=False):
    """Drain both pipes, including during a feed, with one deadline for all I/O."""
    out, err = bytearray(), bytearray()
    until = time.monotonic() + seconds
    with selectors.DefaultSelector() as watch:
        for stream in (proc.stdout, proc.stderr):
            watch.register(stream, selectors.EVENT_READ)
        if data:
            watch.register(proc.stdin, selectors.EVENT_WRITE)
        else:
            proc.stdin.close()
        while watch.get_map():
            left = until - time.monotonic()
            if left <= 0:
                raise TimeoutError()
            for key, _ in watch.select(left):
                if key.fileobj is proc.stdin:
                    data = data[os.write(key.fd, data[:4096]):]
                    if not data:
                        watch.unregister(proc.stdin)
                        if not feed:
                            proc.stdin.close()
                    continue
                chunk = os.read(key.fd, 65536)
                if not chunk:
                    watch.unregister(key.fileobj)
                elif key.fileobj is proc.stderr:
                    err = (err + chunk)[-8192:]
                else:
                    out.extend(chunk)
                    _check(len(out) <= limit)
                    if feed and b"\n" in chunk:
                        _check(not data and out.endswith(b"\n") and out.count(b"\n") == 1)
                        _check(isinstance(json.loads(out), list))
                        return 0, out.decode(), ""
        code = proc.wait(timeout=max(0, until - time.monotonic()))
        _check(not feed or code)
        return (code, "", _safe_error(err)) if code else (0, out.decode(), "")


def _stop(proc):
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        stream.close()
    if proc.poll() is None:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(proc.pid, sig)
                proc.wait(timeout=3)
                break
            except ProcessLookupError:
                proc.wait()
                break
            except subprocess.TimeoutExpired:
                continue


def _attach(folder, result, flag):
    if flag in ("--special-labels", "--split-references", "--check-only"):
        return
    meta = json.loads(result["out"]) if flag in ("--pricing", "--split-parents") else None
    if flag == "--split-parents" and meta == {"ids": []}:
        return
    path = Path(meta["target"] if meta is not None else result["out"].strip())
    _check(path.parent == folder and XLSX.fullmatch(path.name))
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
        info = os.fstat(source.fileno())
        _check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and
               info.st_uid == os.getuid() and 0 < info.st_size <= FILE_MAX)
        raw = source.read(FILE_MAX + 1)
        _check(len(raw) == info.st_size and raw.startswith(b"PK\x03\x04"))
    result["out"] = json.dumps(dict(meta, target="@xlsx")) if meta is not None else "@xlsx"
    result["file"] = base64.b64encode(raw).decode("ascii")


class Collector:
    def __init__(self, root: Path, node: str):
        self.root = Path(root).resolve(strict=True)
        self.node = node
        self._proc = self._id = None

    def close(self):
        proc, self._proc, self._id = self._proc, None, None
        if proc is not None:
            _stop(proc)

    def process(self, request: dict) -> dict:
        key = ""
        try:
            _check(isinstance(request, dict) and re.fullmatch(r"[a-f0-9]{32}", request["id"]))
            key = request["id"]
            script, args, op = request["script"], request["args"], request["op"]
            data = _validate(script, args, request["input"], op)
        except Exception:
            return dict(id=key, code=2, out="", err="CRM_INVALID_REQUEST")
        if self._proc is not None and (self._id != key or op == "run"):
            return dict(id=key, code=20, out="", err="CRM_PROFILE_BUSY")
        if op == "close" and self._proc is None:
            return dict(id=key, code=0, out="", err="")
        try:
            return self._execute(key, script, args, op, data)
        except (TimeoutError, subprocess.TimeoutExpired):
            return dict(id=key, code=124, out="", err="CRM_LOCAL_TIMEOUT")
        except Exception:
            return dict(id=key, code=1, out="", err="CRM_LOCAL_FAILED")

    def _execute(self, key, script, args, op, data):
        folder = self.root / "exports"
        exporting = script == "export.cjs"
        path = self.root / "browser.cjs"
        _check(path.is_file() and not path.is_symlink())
        if exporting:
            info = folder.lstat()
            _check(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077)
            _check(not any(XLSX.fullmatch(p.name) for p in folder.iterdir()))
        feed = op == "feed"
        keep = False
        try:
            if self._proc is None:
                env = {k: os.environ[k] for k in ("HOME", "PATH", "TMPDIR", "USER", "LANG") if k in os.environ}
                self._proc = subprocess.Popen(
                    [self.node, str(path), script, *args], cwd=self.root, env=dict(env, TZ="Asia/Shanghai"),
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    bufsize=0, start_new_session=True, umask=0o077)
                self._id = key
            deadline = 8 if op == "close" else TIMES[script]
            if script == "export.cjs":
                deadline = {"--pricing": 198, "--cost": 203, "--split-parents": 173,
                            "--split-references": 150}.get(args[0], deadline)
            elif script == "report.cjs" and len(args) == 3:
                deadline = 163
            elif script == "pending_scope.cjs" and args[0] == "--sent-split":
                deadline = 73
            limit = 262144 if feed else (64 if script == "report.cjs" else 16) * MIB
            code, out, err = _exchange(self._proc, data, deadline, limit, feed)
            result = dict(id=key, code=code, out=out, err=err)
            if exporting and not code:
                _attach(folder, result, args[0])
            keep = feed and not code
            return result
        finally:
            if not keep:
                self.close()
            if exporting:
                # This worker has exclusive use of the private, initially empty spool.
                for item in folder.iterdir():
                    if XLSX.fullmatch(item.name):
                        item.unlink(missing_ok=True)
