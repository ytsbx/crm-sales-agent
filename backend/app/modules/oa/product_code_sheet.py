"""按 OA 基础、组合样表生成逐行附件。"""
from base64 import b64decode
from io import BytesIO
from typing import Annotated, Literal

from openpyxl import Workbook
from openpyxl.drawing.image import Image
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from PIL import Image as Photo
from pydantic import BaseModel, Field, StringConstraints, model_validator

from app.core.errors import AppError, ErrorCode

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class Picture(BaseModel):
    photo: str = Field(min_length=1, max_length=2_800_000)


class Basic(Picture):
    product_name: Text
    customized: Literal["是", "否"]
    size: Text
    weight: float = Field(gt=0, lt=1e12, multiple_of=0.000001, allow_inf_nan=False)
    material: Text
    packing: Text


class Part(BaseModel):
    name: Text
    code: Text


class Combo(Picture):
    primary_product_code: Text
    parts: list[Part] = Field(min_length=1, max_length=30)


class Application(BaseModel):
    code_type: Literal["基础商品编码", "组合商品编码", "基础+组合编码"]
    purpose: Literal["大货生产用", "销售发货用"]
    sales_customer: Text | None = None
    basic_items: list[Basic] = Field(default_factory=list, max_length=30)
    combo_items: list[Combo] = Field(default_factory=list, max_length=30)

    @model_validator(mode="after")
    def check_rows(self):
        if (bool(self.basic_items) != ("基础" in self.code_type)
                or bool(self.combo_items) != ("组合" in self.code_type)
                or not 1 <= len(self.basic_items) + len(self.combo_items) <= 30):
            raise ValueError("请按编码类型填写对应明细，每次最多 30 行")
        if self.purpose == "销售发货用" and not self.sales_customer:
            raise ValueError("请填写销售客户名称")
        return self


def sheet(item: Basic | Combo) -> bytes:
    try:
        with Photo.open(BytesIO(b64decode(item.photo, validate=True)), formats=["JPEG", "PNG"]) as source:
            if source.width * source.height > 16_000_000:
                raise ValueError
            source.thumbnail((800, 800))
            photo = source.convert("RGBA")
            canvas = Photo.new("RGB", (800, 800), "white")
            canvas.paste(photo, ((800-photo.width)//2, (800-photo.height)//2), photo)
            stream = BytesIO()
            canvas.save(stream, format="JPEG", quality=90)
            stream.seek(0)
    except (ValueError, OSError, Photo.DecompressionBombError) as exc:
        raise AppError(ErrorCode.PARAM_ERROR, "商品图片需为有效的 JPG 或 PNG，最多 1600 万像素", 422) from exc
    book = Workbook()
    ws = book.active
    ws.title = "Sheet1"
    if isinstance(item, Basic):
        title = "基础商品编码表格模版"
        labels = ["商品名称", "商品尺寸", "产品属性", "产品重量", "包装尺寸"]
        values = [item.product_name, item.size, item.material, item.weight, item.packing]
    else:
        title = "组合商品编码表格模版"
        labels = ["主商品编码", *(p.name for p in item.parts)]
        values = [item.primary_product_code, *(p.code for p in item.parts)]
    ws.cell(1, 1, title).font = Font(size=16, bold=True)
    ws.merge_cells(start_row=1, end_row=1, start_column=1, end_column=len(labels)+2)
    for col, (label, value) in enumerate(zip(["序号", "商品图片", *labels], [1, None, *values]), 1):
        ws.column_dimensions[get_column_letter(col)].width = 22
        header = ws.cell(3, col, label)
        header.fill = PatternFill("solid", fgColor="DCEAF8")
        cell = ws.cell(4, col, value)
        for entry in (header, cell):
            if isinstance(entry.value, str):
                entry.data_type = "s"
            entry.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    ws.row_dimensions[4].height = 110
    pic = Image(stream)
    pic.width = pic.height = 140
    ws.add_image(pic, "B4")
    output = BytesIO()
    book.save(output)
    return output.getvalue()
