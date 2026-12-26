"""In-memory CRM拆单核对 workbooks only. No personal data or network."""
import io
import json
from pathlib import Path
import subprocess
import sys
import unittest
import zipfile

import split_sheet as reader


NS = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
REL = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
PKG = 'http://schemas.openxmlformats.org/package/2006/relationships'
SCOPE = {"ids": ["13", "11", "12"], "split": ["13", "11"]}
LONG = '00000000001111222333444'
ROWS = (
    '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c>'
    '<c r="C1" t="s"><v>2</v></c><c r="D1" t="s"><v>3</v></c></row>'
    '<row r="2"><c r="A2"><v>11</v></c><c r="B2" t="str"><v>S1</v></c>'
    '<c r="C2" t="inlineStr"><is><t>' + LONG + '</t></is></c></row>'
    '<row r="3"><c r="A3" t="n"><v>12.0</v></c><c r="B3" t="s"><v>4</v></c>'
    '<c r="C3" t="str"><v>P2</v></c></row>'
    '<row r="4"><c r="A4" t="str"><v>13</v></c><c r="B4"><v>999</v></c>'
    '<c r="D4" t="str"><v>平台</v></c></row>'
)


def book(rows=ROWS, names=reader.HEADERS[:4], extra=None):
    entries = {
        "[Content_Types].xml": '<Types/>',
        "_rels/.rels": '<Relationships/>',
        "xl/_rels/workbook.xml.rels": (
            f'<Relationships xmlns="{PKG}"><Relationship Id="rId1" Type="{REL}/worksheet"'
            ' Target="worksheets/sheet1.xml"/></Relationships>'),
        "xl/workbook.xml": (f'<workbook xmlns="{NS}" xmlns:r="{REL}"><sheets>'
                            '<sheet name="test" sheetId="1" r:id="rId1"/></sheets></workbook>'),
        reader.SHEET: f'<worksheet xmlns="{NS}"><sheetData>{rows}</sheetData></worksheet>',
        "xl/sharedStrings.xml": f'<sst xmlns="{NS}">' + ''.join(
            f'<si><t>{s}</t></si>' for s in (*names, "S2")) + '</sst>'
    }
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as z:
        for path, text in {**entries, **(extra or {})}.items():
            z.writestr(path, text)
    return stream.getvalue()


def run_cli(data):
    return subprocess.run([sys.executable, "-I", "-B", str(Path(reader.__file__))],
                          input=data, capture_output=True, timeout=5)


class SplitSheet(unittest.TestCase):
    def test_required_export_suffix_and_cdata(self):
        rows = ROWS.replace('<v>3</v></c></row>', '<v>3</v></c><c r="E1" t="str"><v>发货商品</v></c></row>')
        rows = rows.replace(LONG, '<![CDATA[' + LONG + ']]>')
        self.assertEqual(reader.parse(SCOPE, book(rows)), [{"oid": "11", "original": LONG}])
        with self.assertRaises(ValueError):
            reader.parse(SCOPE, book(rows.replace("发货商品", "其他")))

    def test_cli_only_returns_marked_nonempty_parents(self):
        result = run_cli(json.dumps(SCOPE).encode() + b"\n" + book())
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stderr, b"")
        self.assertEqual(len(result.stdout.splitlines()), 1)
        self.assertEqual(json.loads(result.stdout), [{"oid": "11", "original": LONG}])

    def test_optional_platform_and_order(self):
        rows = ROWS.replace('<c r="D1" t="s"><v>3</v></c>', '').replace(
            '<c r="D4" t="str"><v>平台</v></c>', '<c r="C4" t="str"><v>R_1-2</v></c>')
        self.assertEqual(reader.parse(SCOPE, book(rows)), [
            {"oid": "13", "original": "R_1-2"}, {"oid": "11", "original": LONG}])
        self.assertEqual(reader.parse(dict(SCOPE, split=[]), book()), [])

    def test_scope_failures(self):
        for scope in (dict(SCOPE, split=["1"]), dict(SCOPE, ids=["11", "12", "13", "13"]),
                      dict(SCOPE, ids=[11, 12, 13]), dict(SCOPE, split=["13", "13"]),
                      dict(SCOPE, ids=["11", "13"]), dict(SCOPE, extra="test")):
            with self.assertRaises(ValueError):
                reader.parse(scope, book())

    def test_reject_bad_rows_and_rounded_ids(self):
        for old, new in [
            ('<v>12.0', '<v>11'), ('<v>12.0', '<v>15'), ('<v>12.0', '<v>12.5'),
            ('r="C2"', 'r="B2"'), ('r="C2"', 'r="C3"'), ('r="3"', 'r="5"'),
            ('r="3"', 'r="3" hidden="1"'), ('<v>999', '<v>1234567890123456'),
            ('<v>999', '<v>1.23e+17'), ('<v>4</v>', '<v>-1</v>'),
            ('<v>999', '<f>1+1</f><v>999'), ('<v>S1', '<v>'),
            (LONG, 'P-1,P-2'), (LONG, '=3+1'), ('<v>P2', '<v>P2 P3'),
            ('<v>999</v>', '<v>999</v><v>141</v>'),
        ]:
            with self.subTest(change=new), self.assertRaises(ValueError):
                reader.parse(SCOPE, book(ROWS.replace(old, new)))

    def test_reject_duplicate_or_foreign_headers(self):
        for header in ('线上订单号', '订单号', '原始线上订单号', '收件人'):
            with self.assertRaises(ValueError):
                reader.parse(SCOPE, book(names=(*reader.HEADERS[:3], header)))

    def test_cli_rejects_unsafe_files_and_does_not_echo_contents(self):
        valid = json.dumps(SCOPE).encode() + b"\n"
        for data in [b"invalid", b'{"ids":[],"ids":["11"],"split":[]}\n'+book(),
                     valid + book()[:-5], valid + b"PK\x03\x04bad",
                     *(valid + book(extra={k: v}) for k, v in [
                         ("xl/worksheets/sheet2.xml", "<worksheet/>"),
                         ("xl/vbaProject.bin", "test"), ("../test.xml", "<xml/>"),
                         ("xl/styles.xml", "<!DOCTYPE a><a/>"),
                         ("xl/styles.xml", "<a>" + "a" * (2 * 1024 * 1024) + "</a>"),
                         ("_rels/.rels", '<r TargetMode="External"/>'),
                         ("xl/_rels/workbook.xml.rels", '<r/>')
                     ])]:
            result = run_cli(data)
            self.assertEqual((result.returncode, result.stdout, result.stderr),
                             (1, b"", b"CRM_INVALID_SPLIT_SHEET\n"))


if __name__ == "__main__":
    unittest.main()
