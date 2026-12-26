"""Read one CRM拆单核对 export from stdin. Never unpack or echo the workbook."""
import io
import json
import re
import stat
import sys
import xml.etree.ElementTree as ET
import zipfile


NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
RID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
SHEET = "xl/worksheets/sheet1.xml"
# The ERP adds 发货商品 even when only the three IDs and required platform
# column are selected. Never return it or use it to infer an order link.
HEADERS = ("内部订单号", "线上订单号", "原始线上订单号", "平台站点", "发货商品")
OID = re.compile(r"[1-9][0-9]{0,15}")
REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
MAX_BYTES = 12 * 1024 * 1024


def check(condition):
    if not condition:
        raise ValueError("invalid split sheet")


def parts(raw):
    check(len(raw) <= MAX_BYTES and raw.startswith(b"PK\x03\x04"))
    roots = {}
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        entries = archive.infolist()
        check(0 < len(entries) <= 64 and sum(e.file_size for e in entries) <= MAX_BYTES)
        names = set()
        for entry in entries:
            name = entry.filename
            check(name == entry.orig_filename and name.casefold() not in names and
                  not stat.S_ISLNK(entry.external_attr >> 16) and not entry.flag_bits & 1 and
                  entry.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED) and
                  entry.file_size <= 2 * 1024 * 1024 and "\\" not in name and
                  not any(p in ("", ".", "..") for p in name.rstrip("/").split("/")))
            names.add(name.casefold())
            if entry.is_dir():
                continue
            check(name.endswith((".xml", ".rels")) and "externalLinks" not in name and
                  (not name.startswith("xl/worksheets/") or name == SHEET))
            text = archive.read(entry).decode("utf-8-sig")
            check("\x00" not in text and "<!" not in text.replace("<![CDATA[", ""))
            root = ET.fromstring(text)
            for tag in root.iter():
                check(tag.tag.rsplit("}", 1)[-1] not in ("f", "formula", "externalReference", "mergeCell"))
                check(tag.get("TargetMode", "Internal") == "Internal")
                check("macroenabled" not in tag.get("ContentType", "").lower())
            if name in ("xl/workbook.xml", "xl/_rels/workbook.xml.rels", SHEET, "xl/sharedStrings.xml"):
                roots[name] = root
    check("[content_types].xml" in names and "_rels/.rels" in names)
    sheets = roots["xl/workbook.xml"].findall(NS + "sheets/" + NS + "sheet")
    check(len(sheets) == 1 and sheets[0].get("state", "visible") == "visible")
    rid = sheets[0].get(RID)
    rel = [r for r in roots["xl/_rels/workbook.xml.rels"] if r.get("Id") == rid]
    check(rid and len(rel) == 1 and rel[0].get("Type", "").endswith("/worksheet") and
          rel[0].get("Target") in ("worksheets/sheet1.xml", "/" + SHEET))
    check(roots[SHEET].tag == NS + "worksheet")
    return roots[SHEET], roots.get("xl/sharedStrings.xml")


def literal(node):
    if not len(node):
        return ""
    check(len(node) == 1 and node[0].tag == NS + "t" and not len(node[0]))
    return (node[0].text or "").strip()


def value(cell, strings):
    if not len(cell):
        return ""
    kind = cell.get("t", "n")
    check(len(cell) == 1)
    if kind == "inlineStr":
        check(cell[0].tag == NS + "is")
        return literal(cell[0])
    check(cell[0].tag == NS + "v" and not len(cell[0]))
    raw = (cell[0].text or "").strip()
    if kind == "s":
        check(re.fullmatch(r"[0-9]{1,6}", raw) and int(raw) < len(strings))
        return literal(strings[int(raw)])
    if kind == "str" or not raw:
        return raw
    # Excel numbers have only 15 significant digits. Longer IDs must be text.
    check(kind == "n" and re.fullmatch(r"(?:0|[1-9][0-9]{0,14})(?:\.0+)?", raw))
    return raw.split(".", 1)[0]


def parse(scope, raw):
    check(isinstance(scope, dict) and set(scope) == {"ids", "split"})
    ids, split = scope["ids"], scope["split"]
    check(isinstance(ids, list) and isinstance(split, list) and 0 < len(ids) <= 50 and
          len(split) <= len(ids) and all(isinstance(k, str) and OID.fullmatch(k) for k in ids + split))
    check(len(set(ids)) == len(ids) and len(set(split)) == len(split) and set(split) <= set(ids))
    sheet, shared = parts(raw)
    strings = [] if shared is None else list(shared)
    check(all(s.tag == NS + "si" for s in strings))
    check(all(col.get("hidden", "0") in ("false", "0") for col in sheet.iter(NS + "col")))
    data = sheet.findall(NS + "sheetData")
    check(len(data) == 1 and len(data[0]) == len(ids) + 1)
    header, seen = {}, {}
    for index, row in enumerate(data[0], 1):
        check(row.tag == NS + "row" and row.get("r") == str(index) and
              row.get("hidden", "0") in ("false", "0"))
        cells = {}
        for cell in row:
            addr = cell.get("r", "")
            check(cell.tag == NS + "c" and re.fullmatch("[A-E]" + str(index), addr))
            key = addr[0]
            check(key not in cells and (index == 1 or key in header))
            cells[key] = value(cell, strings)
        if index == 1:
            check(len(set(cells.values())) == len(cells) and
                  set(HEADERS[:3]) <= set(cells.values()) <= set(HEADERS))
            header = cells
            continue
        record = {header[key]: val for key, val in cells.items()}
        oid = record.get(HEADERS[0])
        original = record.get(HEADERS[2], "")
        check(oid in ids and oid not in seen and REF.fullmatch(record.get(HEADERS[1], "")))
        check(not original or REF.fullmatch(original))
        seen[oid] = original
    check(set(seen) == set(ids))
    return [{"oid": k, "original": seen[k]} for k in ids if k in split and seen[k]]


def unique_keys(pairs):
    check(len(pairs) == len(dict(pairs)))
    return dict(pairs)


if __name__ == "__main__":
    try:
        line = sys.stdin.buffer.readline(4096)
        check(line.endswith(b"\n") and len(sys.argv) == 1)
        request = json.loads(line, object_pairs_hook=unique_keys)
        print(json.dumps(parse(request, sys.stdin.buffer.read(MAX_BYTES + 1)), separators=(",", ":")))
    except Exception:
        print("CRM_INVALID_SPLIT_SHEET", file=sys.stderr)
        sys.exit(1)
