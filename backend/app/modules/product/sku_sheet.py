"""SKU overview labels and packaging workbook. All dimensions in the sheet are cm."""
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
from zipfile import ZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font
from .schema import SkuUpdate

FIELDS = ("bulk_length", "bulk_width", "bulk_height", "carton_length",
          "carton_width", "carton_height", "carton_qty")
PACKING_ISSUES = {"box": FIELDS[3:], "inner": FIELDS[:3], "outer": FIELDS[3:6],
                  "qty": ("carton_qty",), "net": ("unit_net_weight",), "gross": ("unit_gross_weight",)}
HEADER = ("商品编码", "SKU 名称", "颜色及规格", "资料检查", "基本售价", "成本价", "库存",
          "内箱长(cm)", "内箱宽(cm)", "内箱高(cm)", "外箱长(cm)", "外箱宽(cm)", "外箱高(cm)",
          "装箱数", "包装版本")
LABELS = {"image": "缺产品图", "sale_price": "缺基本售价", "cost": "缺成本价", "box": "缺箱规", "stock": "库存不足"}


LABELS.update(inner="缺内箱", outer="缺外箱", qty="缺装箱数", net="缺净重", gross="缺毛重", abnormal="包装异常")


def stock(row):
    amounts = [Decimal(str(w["qty"])) for w in row["warehouses"].values() if w.get("qty") is not None]
    return sum(amounts) if amounts else None


def issues(row):
    result = []
    if not (row.get("source_image_url") or row.get("display_photo_id") or row.get("has_crm_cover") or row.get("main_image_url")):
        result.append("image")
    if row.get("sale_price") is None:
        result.append("sale_price")
    if row.get("factory_cost") is None:
        result.append("cost")
    result.extend(packaging_issues(row))
    qty = stock(row)
    if qty is not None and qty <= 0:
        result.append("stock")
    return result


def packaging_issues(row):
    result = [key for key, fields in PACKING_ISSUES.items() if any(not row.get(k) for k in fields)]
    if row.get("packing_warnings"):
        result.append("abnormal")
    return result


def version(row):
    values = [str(row["sku_code"])] + [str(Decimal(str(row[k])).normalize()) if row.get(k) is not None else "-" for k in FIELDS]
    return sha256(repr(values).encode()).hexdigest()


def export_sheet(rows):
    book = Workbook()
    sheet = book.active
    sheet.title = "SKU 包装维护"
    sheet.append(HEADER)
    sheet.freeze_panes = "B2"
    for col in sheet[1]:
        editable = 8 <= col.column <= 14
        col.font = Font(bold=True, color="1265DE" if editable else "364861")
        sheet.column_dimensions[col.column_letter].width = 36 if col.column in (2,3,4) else 18
    for number, row in enumerate(rows, 2):
        sheet.append([row["sku_code"], row["name"], row.get("specification"),
                      "、".join(LABELS[k] for k in row["issues"]), row["sale_price"], row["factory_cost"], stock(row),
                      *[Decimal(str(row[k])) / 10 if row.get(k) is not None else None for k in FIELDS[:-1]],
                      row.get("carton_qty"), version(row)])
        for index in (1,2,3):
            sheet.cell(number, index).data_type = "s"
    sheet.auto_filter.ref = sheet.dimensions
    output = BytesIO()
    book.save(output)
    return output.getvalue()


def parse_sheet(raw):
    with ZipFile(BytesIO(raw)) as archive:
        if sum(i.file_size for i in archive.infolist()) > 40_000_000:
            raise ValueError("文件过大")
    book = load_workbook(BytesIO(raw), read_only=True)
    try:
        sheet = book.worksheets[0]
        if (sheet.max_row or 0) > 10001 or sheet.max_column != len(HEADER):
            raise ValueError("请使用导出的原表，每次最多一万行")
        rows = sheet.values
        if next(rows, None) != HEADER:
            raise ValueError("请保留导出表头和列顺序")
        result = {}
        for n, values in enumerate(rows, 2):
            if all(v is None for v in values):
                continue
            code = values[0]
            if not isinstance(code, str) or not code.strip() or code in result or not values[-1]:
                raise ValueError(f"第 {n} 行编码重复、非文本或缺少版本")
            try:
                changes = {}
                for field, v in zip(FIELDS, values[7:14]):
                    if v is None or (isinstance(v, str) and not v.strip()):
                        continue
                    num = Decimal(str(v))
                    if not num.is_finite() or not 0 < num <= 99999999:
                        raise ValueError
                    if field != "carton_qty":
                        num *= 10
                        if num != num.quantize(Decimal(".001")):
                            raise ValueError
                    changes[field] = num
                result[code] = (values[-1], SkuUpdate(**changes).model_dump(exclude_unset=True))
            except Exception as exc:
                raise ValueError(f"第 {n} 行箱规须为正数（最多四位小数），装箱数须为正整数") from exc
        if not result:
            raise ValueError("没有可导入的行")
        return result
    finally:
        book.close()
