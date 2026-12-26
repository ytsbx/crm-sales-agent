"""Process-level tests using disposable scripts. No browser, server or CRM connection."""
import base64
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from collect import Collector, TIMES, _validate


KEY = "a" * 32
DAY = "2026-10-01"
BATCH = json.dumps(dict(start=DAY, end=DAY, orders=[dict(oid="123", tracking="A1")]))


def req(script, args=(), data="", op="run", key=KEY):
    return dict(id=key, script=script, args=list(args), input=data, op=op)


class WorkerTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.exports = self.root / "exports"
        self.exports.mkdir(mode=0o700)
        self.worker = Collector(self.root, sys.executable)
        self.addCleanup(self.worker.close)

    def install(self, script, body):
        (self.root / "browser.cjs").write_text(
            "import sys, json, os, time\nsys.argv.pop(1)\nfrom pathlib import Path\n"
            "p = Path.cwd() / 'exports' / '订单_1234.xlsx'\n" + body)

    def test_forms(self):
        forms = [
            ("refund_scope.cjs", ["1"], ""),
            ("pending_scope.cjs", ["--sent-split", "1"], ""),
            ("split_logs.cjs", [DAY, DAY, "3"], ""),
            ("sales_report.cjs", ["--profit", "A_1-2"], ""),
            ("outbound_cost.cjs", ["1"], ""),
            ("supply_profit.cjs", [], BATCH),
            ("supply_prices.cjs", [], '[{"id":"12","name":"样本","codes":["甲"]}]'),
            ("report.cjs", [DAY, DAY, "--estimates"], '["12"]'),
            ("jst_order_web_browser.cjs", [], '{"oid_list":["1"]}'),
            ("jst_supply_browser.cjs", [], '{"oid_list":["1"]}'),
        ]
        for script, args, data in forms:
            with self.subTest(script=script):
                self.install(script, "print(json.dumps([sys.argv[1:], sys.stdin.read().strip()]))")
                result = self.worker.process(req(script, args, data))
                self.assertEqual(result["code"], 0)
                actual, stdin = json.loads(result["out"])
                self.assertEqual(actual, args)
                self.assertEqual(json.loads(stdin) if data else stdin, json.loads(data) if data else "")
        by_oid = json.dumps(dict(start=DAY, end=DAY, byOid=True, orders=[dict(oid="1", offline=True)]))
        self.assertEqual(json.loads(_validate("profit_fetch.cjs", [], by_oid, "feed")), json.loads(by_oid))

    def test_refuses_untrusted_commands_and_bad_scopes(self):
        for bad in [None, {}, req("browser.cjs", ["login"]), req("../export.cjs", ["1"]),
                    req("export.cjs", ["--cost", "--pricing", "1"]), req("export.cjs", ["1;exit"]),
                    req("export.cjs", ["1"], key="nonhex"), req("pending_scope.cjs", ["2", "2"]),
                    req("report.cjs", ["2026-10-01", "2026-11-01"]),
                    req("report.cjs", [DAY, DAY, "--estimates"], '["xyz","xyz"]'),
                    req("profit_fetch.cjs", [], BATCH), req("profit_fetch.cjs", [], BATCH + "\n" + BATCH, "feed"),
                    req("jst_supply_browser.cjs", [], '{"oid_list":["9999999999999999999"]}'),
                    req("supply_profit.cjs", [], BATCH.replace("A1", "A\n")),
                    req("refund_scope.cjs", list("1234567")), req("split_logs.cjs", ["no date"])]:
            self.assertEqual(self.worker.process(bad)["code"], 2)

    def test_xlsx_export_and_cleanup(self):
        for flag in ("", "--pricing", "--cost", "--split-parents"):
            self.install("export.cjs", "p.write_bytes(b'PK\\x03\\x04data')\n" + {
                "--pricing": "print(json.dumps(dict(target=str(p), estimates={'1': {}})))",
                "--split-parents": "print(json.dumps(dict(target=str(p), ids=['1'])))",
            }.get(flag, "print(p)"))
            result = self.worker.process(req("export.cjs", ([flag] if flag else []) + ["1"]))
            self.assertEqual(result["code"], 0)
            self.assertNotIn(str(self.root), result["out"])
            self.assertIn("@xlsx", result["out"])
            self.assertEqual(base64.b64decode(result["file"]), b"PK\x03\x04data")
            self.assertEqual(list(self.exports.iterdir()), [])
        self.install("export.cjs", "print(json.dumps({'ids': []}))")
        result = self.worker.process(req("export.cjs", ["--split-parents", "R_123"]))
        self.assertNotIn("file", result)
        self.assertEqual(json.loads(result["out"]), {"ids": []})

    def test_export_rejects_invalid_files(self):
        sample = self.root / "sample.xlsx"
        sample.write_bytes(b"PK\x03\x04existing")
        for body in [
                "p.symlink_to('../sample.xlsx')", "os.link('sample.xlsx', p)",
                "p.write_bytes(b'PK\\x03\\x04'); os.truncate(p, 12 * 1024**2 + 1)",
                "p.write_bytes(b'not a workbook')", "p = Path.cwd() / 'sample.xlsx'"]:
            self.install("export.cjs", body + "\nprint(p)")
            result = self.worker.process(req("export.cjs", ["1"]))
            self.assertNotEqual(result["code"], 0)
            self.assertNotIn("file", result)
            self.assertEqual(sample.read_bytes(), b"PK\x03\x04existing")
            self.assertEqual(list(self.exports.iterdir()), [])

    def test_preserves_other_exports(self):
        old = self.exports / "订单_1234.xlsx"
        old.touch()
        self.install("export.cjs", "print(p)")
        self.assertNotEqual(self.worker.process(req("export.cjs", ["1"]))["code"], 0)
        self.assertTrue(old.exists())

    def test_feed_reuses_browser_and_handles_close(self):
        self.install("profit_fetch.cjs", """
for i, line in enumerate(sys.stdin):
    sys.stderr.write('x' * 100000)
    print(json.dumps([os.getpid(), i, json.loads(line)]), flush=True)
""")
        first = req("profit_fetch.cjs", [], BATCH, "feed")
        response = self.worker.process(first)
        self.assertEqual(response["code"], 0)
        pid, offset, data = json.loads(response["out"])
        self.assertEqual((offset, data), (0, json.loads(BATCH)))
        self.assertEqual(self.worker.process(dict(first, id="b" * 32))["code"], 20)
        self.assertEqual(self.worker.process(req("export.cjs", ["1"]))["code"], 20)
        second = self.worker.process(dict(first, input=BATCH + "\n"))
        self.assertEqual(json.loads(second["out"]), [pid, 1, data])
        self.assertEqual(self.worker.process(req("profit_fetch.cjs", op="close"))["code"], 0)
        self.assertIsNone(self.worker._proc)

    def test_feed_paused_or_bad_response(self):
        for code, body in [(77, "sys.exit(77)"), (1, "print('[]');print('[]')"), (1, "print('{}')")]:
            self.install("profit_fetch.cjs", "sys.stdin.readline()\n" + body)
            result = self.worker.process(req("profit_fetch.cjs", [], BATCH, "feed"))
            self.assertEqual(result["code"], code)
            self.assertFalse(result["out"])
            self.assertIsNone(self.worker._proc)

    def test_does_not_pass_arbitrary_stderr(self):
        for text in ("登录已失效", "CRM_SCOPE_PARTIAL:1,2", "CRM_PROFILE_BUSY", "杂项隐私"):
            self.install("outbound_cost.cjs", "print('sensitive'); print(%r, file=sys.stderr); sys.exit(42)" % text)
            result = self.worker.process(req("outbound_cost.cjs", ["1"]))
            self.assertEqual(result["code"], 42)
            self.assertFalse(result["out"])
            self.assertEqual(result["err"], text if text != "杂项隐私" else "CRM_LOCAL_FAILED")

    def test_prefers_login_markers_over_generic_failures(self):
        for marker in ("CRM_LOGIN_REQUIRED", "CRM_COMPANY_MISMATCH"):
            self.install("profit_fetch.cjs", "sys.stdin.readline()\n"
                         "print(%r, file=sys.stderr)\nprint('聚胜算批次查询失败', file=sys.stderr)\nsys.exit(1)" % marker)
            result = self.worker.process(req("profit_fetch.cjs", [], BATCH, "feed"))
            self.assertEqual(result["code"], 1)
            self.assertEqual(result["err"], marker)
            self.assertIsNone(self.worker._proc)

    def test_multiline_and_timeout(self):
        self.install("report.cjs", "print('part1');print('part2')")
        command = req("report.cjs", [DAY, DAY])
        self.assertEqual(self.worker.process(command)["out"], "part1\npart2\n")
        self.install("report.cjs", "print('partial', flush=True);time.sleep(60)")
        with patch.dict(TIMES, {"report.cjs": .2}):
            result = self.worker.process(command)
        self.assertEqual(result["code"], 124)
        self.assertEqual(result["out"], "")
        self.assertIsNone(self.worker._proc)


if __name__ == "__main__":
    unittest.main()

class SupplyCaseTest(unittest.TestCase):
    def test_bound(self):
        ids = [str(i) for i in range(1,15)]
        for arg in ([], ids+['18'], ['1','1'], ['0']):
            with self.assertRaises(ValueError):
                _validate('refund_scope.cjs',['--supply-cases',*arg],'','run')
        self.assertEqual(_validate('refund_scope.cjs',['--supply-cases',*ids],'','run'),b'')
