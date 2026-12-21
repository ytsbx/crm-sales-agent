"""OA 商品编码申请 V1 的原版 Excel 附件，保持用户文件原样。"""
from io import BytesIO
from pathlib import Path
from typing import Annotated, Literal
from zipfile import BadZipFile, ZipFile

from pydantic import BaseModel, Field, StringConstraints, model_validator

from app.core.errors import AppError, ErrorCode

TEMPLATES = Path(__file__).with_name("templates")
NAMES = {"basic": "基础商品编码信息表.xlsx", "combo": "组合商品编码信息表.xlsx"}
MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
MAX_SIZE = 20 * 1024 * 1024
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class Suggestion(BaseModel):
    reference_id: int = Field(gt=0, lt=2**63)
    reference_code: str = Field(min_length=1, max_length=64)
    code: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")


class Basic(BaseModel):
    suggestion: Suggestion | None = None
    product_name: Text
    customized: Literal["是", "否"]
    size: Text
    weight: float = Field(gt=0, lt=1e12, multiple_of=0.000001, allow_inf_nan=False)


class Combo(BaseModel):
    suggestion: Suggestion | None = None
    primary_product_code: Text


class Application(BaseModel):
    code_type: Literal["基础商品编码", "组合商品编码", "基础+组合编码"]
    purpose: Literal["大货生产用", "销售发货用"]
    sales_customer: Text | None = None
    customer_id: int | None = Field(default=None, gt=0, lt=2**63)
    applicant: Text | None = None
    department: Text | None = None
    basic_items: list[Basic] = Field(default_factory=list, max_length=30)
    combo_items: list[Combo] = Field(default_factory=list, max_length=30)

    @model_validator(mode="after")
    def check_rows(self):
        if (bool(self.basic_items) != ("基础" in self.code_type)
                or bool(self.combo_items) != ("组合" in self.code_type)
                or not 1 <= len(self.basic_items) + len(self.combo_items) <= 30):
            raise ValueError("请按编码类型填写对应明细，每次最多 30 行")
        if self.purpose == "销售发货用" and not (self.sales_customer or self.customer_id):
            raise ValueError("请填写销售客户名称")
        return self


def validate_excel(name: str, content: bytes):
    if (not name.lower().endswith(".xlsx") or len(name) > 200 or not name.isprintable()
            or "/" in name or chr(92) in name or len(content) > MAX_SIZE):
        raise AppError(ErrorCode.PARAM_ERROR, "请选择不超过 20 MB 的 .xlsx 文件，文件名最长 200 字", 422)
    try:
        with ZipFile(BytesIO(content)) as archive:
            names = set(archive.namelist())
            valid = (content.startswith(b"PK") and {"[Content_Types].xml", "xl/workbook.xml"} <= names
                     and any(n.startswith("xl/worksheets/") and n.endswith(".xml") for n in names)
                     and "xl/vbaProject.bin" not in names)
    except BadZipFile:
        valid = False
    if not valid:
        raise AppError(ErrorCode.PARAM_ERROR, f"请检查「{name}」是否为有效的 Excel 工作簿", 422)


HINT_LABEL = "建议编码"


def suggested_copy(template: bytes, code: str) -> bytes:
    """Edit only a copy of the trusted template, retaining the original cells and files."""
    from lxml import etree as xml

    with ZipFile(BytesIO(template)) as archive:
        text_style = str(len(xml.fromstring(archive.read("xl/styles.xml")).find("{*}cellXfs")))
    out = BytesIO()
    with ZipFile(BytesIO(template)) as src, ZipFile(out, "w") as dest:
        for entry in src.infolist():
            data = src.read(entry)
            if entry.filename == "xl/worksheets/sheet1.xml":
                sheet = xml.fromstring(data)
                ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
                sheet.find(ns + "dimension").set("ref", "A1:G8")
                row = xml.SubElement(sheet.find(ns + "sheetData"), ns + "row", r="8", ht="30", customHeight="1")
                for col, style, label in (("B", "3", HINT_LABEL), ("C", text_style, code),
                                          ("D", "0", "可修改，正式编码以聚水潭为准")):
                    cell = xml.SubElement(row, ns + "c", r=col+"8", t="inlineStr", s=style)
                    xml.SubElement(xml.SubElement(cell, ns + "is"), ns + "t").text = label
                data = xml.tostring(sheet, encoding="UTF-8", xml_declaration=True, standalone=True)
            elif entry.filename == "xl/styles.xml":
                styles = xml.fromstring(data)
                xfs = styles.find("{*}cellXfs")
                from copy import deepcopy
                editable = deepcopy(xfs[4])
                alignment = editable.find("{*}alignment")
                if alignment is not None:
                    alignment.set("wrapText", "0")
                    alignment.set("shrinkToFit", "1")
                editable.set("numFmtId", "49")  # Text keeps leading zeroes.
                editable.set("applyNumberFormat", "1")
                xfs.append(editable)
                xfs.set("count", str(len(xfs)))
                data = xml.tostring(styles, encoding="UTF-8", xml_declaration=True, standalone=True)
            dest.writestr(entry, data)
    return out.getvalue()


def verify_sheet_hint(content: bytes, expected: str | None):
    """Read only the hint cells. Do not evaluate formulas or resave the uploaded file."""
    from lxml import etree as xml

    try:
        with ZipFile(BytesIO(content)) as archive:
            def read(part):
                info = archive.getinfo(part)
                if info.file_size > 8 * 1024 * 1024:
                    raise ValueError()
                return xml.fromstring(archive.read(info), parser=xml.XMLParser(
                    resolve_entities=False, no_network=True, load_dtd=False))

            root = read("xl/worksheets/sheet1.xml")
            strings = None

            def value(cell):
                nonlocal strings
                if cell is None:
                    return ""
                if cell.find("{*}f") is not None:
                    return None
                if cell.get("t") == "inlineStr":
                    return "".join(t.text or "" for t in cell.iterfind(".//{*}t"))
                raw = cell.findtext("{*}v") or ""
                if cell.get("t") == "s":
                    if strings is None:
                        strings = read("xl/sharedStrings.xml")
                    return "".join(t.text or "" for t in strings[int(raw)].iterfind(".//{*}t"))
                return raw

            label = root.find(".//{*}c[@r='B8']")
            if value(label) != HINT_LABEL:
                if expected:
                    raise AppError(ErrorCode.PARAM_ERROR, "请下载带建议编码的 Excel 副本并上传，保留第 8 行", 422)
                return
            entries = root.findall(".//{*}c[@r='C8']")
            code = value(entries[0]) if len(entries) == 1 else None
            if not code or code != expected:
                raise AppError(ErrorCode.PARAM_ERROR, "Excel 的 C8 建议编码与申请表不一致，请在 CRM 修改并重新确认", 422)
    except (BadZipFile, KeyError, ValueError, IndexError, RuntimeError, xml.XMLSyntaxError) as exc:
        raise AppError(ErrorCode.PARAM_ERROR, "无法核对 Excel 建议编码，请使用原模板或重新下载副本", 422) from exc
