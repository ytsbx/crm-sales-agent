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


class Basic(BaseModel):
    product_name: Text
    customized: Literal["是", "否"]
    size: Text
    weight: float = Field(gt=0, lt=1e12, multiple_of=0.000001, allow_inf_nan=False)


class Combo(BaseModel):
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
