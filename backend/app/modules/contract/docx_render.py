"""用 Word 模板渲染销售合同（docx）。

## 为什么不走"HTML 转 Word"

合同要**保留客户/法务签字确认过的排版**：字体、行距、表格线、页码。HTML 转出来的
Word 一改就是另一种样子。所以这里直接拿 docx 当模板，只替换里面的占位符。

## 占位符两种

1. `{{变量}}`——系统必须填的。渲染完还有残留，说明数据缺了，**由调用方拦下**。
2. `【必填：…】` 这类红字提示——**不强制替换**。用户明确口径：只把六项高风险字段
   做成表单，其余红字留给业务员导出后在 Word 里改。所以这里只统计、不报错。

## 明细行怎么长出来

模板里明细表只有一行（那行放着 `{{产品名称}}` 等占位符）。有几条明细就复制几行，
每行单独替换。复制的是**整行 XML**，所以行高、边框、字号跟模板完全一致。
"""

from __future__ import annotations

import io
import re
from copy import deepcopy
from pathlib import Path

from docx import Document
from docx.shared import Pt

TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "custom_contract.docx"

TOKEN_RE = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")

#: 明细行的列映射：(字段, 模板里的第几列)。**列号必须写死**，不能按顺序推——
#: 模板第 6 列是"外观图片"（放设计稿），要跳过；按顺序推会把备注写进图片格。
ITEM_COLUMNS = (
    ("产品名称", 0),
    ("产品编码", 1),
    ("规格型号", 2),
    ("不含税单价", 3),
    ("数量", 4),
    ("单项金额", 5),
    ("产品备注", 7),
)

#: 红字提示的类型。统计出来给前端提示"还有几处要人工确认"，但不阻断导出。
HINT_PREFIXES = ("【必填", "【必选", "【审阅确认", "【必传", "【选填")


def _replace_in_paragraph(
    paragraph, mapping: dict[str, str], literals: dict[str, str]
) -> bool:
    """在一个段落里替换占位符。

    为什么要合并 run：Word 常把 `{{产品名称}}` 切成 `{{产品`、`名称}}` 两个 run，
    逐个 run 替换永远匹配不上。这里的做法是——整段有占位符时，把整段文字拼起来
    替换，再把结果写回**第一个 run**（保住这一段的字体），其余 run 清空。
    代价是段内混排的字体（比如一句话里一半红一半黑）会被统一成第一段的样式；
    合同正文没有这种混排，模板里也没有。
    """
    text = "".join(run.text for run in paragraph.runs)
    new_text = text
    if "{{" in new_text:
        new_text = TOKEN_RE.sub(lambda m: mapping.get(m.group(1).strip(), m.group(0)), new_text)
    # 红字提示是**整段文字**替换（「【必填：8】」直接换成 8），不是占位符语法，
    # 所以两条路径分开走：先换 {{变量}}，再换这些固定短语。
    for literal, value in literals.items():
        if literal in new_text:
            new_text = new_text.replace(literal, value)
    if new_text == text:
        return False
    if paragraph.runs:
        paragraph.runs[0].text = new_text
        for run in paragraph.runs[1:]:
            run.text = ""
    else:
        paragraph.add_run(new_text)
    return True


def _replace_in_container(
    container, mapping: dict[str, str], literals: dict[str, str]
) -> bool:
    """段落 + 表格（含嵌套表格）全扫一遍。"""
    changed = False
    for paragraph in container.paragraphs:
        changed |= _replace_in_paragraph(paragraph, mapping, literals)
    for table in container.tables:
        for row in table.rows:
            for cell in row.cells:
                changed |= _replace_in_container(cell, mapping, literals)
    return changed


def _set_cell_text(cell, value: str) -> None:
    """写单元格，保留第一段的格式。"""
    paragraph = cell.paragraphs[0]
    if paragraph.runs:
        paragraph.runs[0].text = value
        for run in paragraph.runs[1:]:
            run.text = ""
    else:
        run = paragraph.add_run(value)
        run.font.size = Pt(10.5)


def _fill_items_table(document, items: list[dict]) -> None:
    """找到明细表，按条数复制模板行并逐行填。"""
    target_table = None
    template_row_index = None
    for table in document.tables:
        for row_index, row in enumerate(table.rows):
            if any("{{产品名称}}" in cell.text for cell in row.cells):
                target_table = table
                template_row_index = row_index
                break
        if target_table is not None:
            break

    if target_table is None:
        raise ValueError("合同模板里找不到明细行（缺少 {{产品名称}}）")
    if not items:
        raise ValueError("合同至少要有一条产品明细")

    template_row = target_table.rows[template_row_index]
    # 先把模板行复制够：第 1 条复用原行，其余各插一行同款。
    for _ in range(len(items) - 1):
        new_tr = deepcopy(template_row._tr)
        template_row._tr.addnext(new_tr)

    # 重新取行：刚插进去的行在 XML 里已经就位，按坐标重新读一遍最稳。
    rows = target_table.rows[template_row_index: template_row_index + len(items)]
    for row, item in zip(rows, items):
        for field, column in ITEM_COLUMNS:
            if column >= len(row.cells):
                continue
            _set_cell_text(row.cells[column], str(item.get(field, "")))


def _drop_template_note(document) -> None:
    """删掉模板自带的「CRM系统模板标注说明」那一段。

    这段是给配置模板的人看的，正式合同里不该出现。按文字特征找，不按序号——
    以后模板前面加一行，按序号删就会删错段。
    """
    for paragraph in list(document.paragraphs):
        if "CRM系统模板标注说明" in paragraph.text:
            element = paragraph._element
            element.getparent().remove(element)


def find_unfilled(document) -> tuple[list[str], int]:
    """扫残留：`{{变量}}` 名单 + 红字提示条数。"""
    texts: list[str] = [p.text for p in document.paragraphs]
    for table in document.tables:
        for row in table.rows:
            for cell in row.cells:
                texts.append(cell.text)
    joined = "\n".join(texts)

    missing = sorted({m.group(1).strip() for m in TOKEN_RE.finditer(joined)})
    hints = sum(joined.count(prefix) for prefix in HINT_PREFIXES)
    return missing, hints


def render_contract(context: dict[str, str], items: list[dict]) -> tuple[bytes, list[str], int]:
    """渲染合同。

    返回 `(docx 字节, 未替换变量, 剩余红字提示数)`。
    没替换的变量由调用方决定是否 400——渲染器本身不抛，方便预览时也拿得到结果。
    """
    document = Document(str(TEMPLATE_PATH))

    _drop_template_note(document)
    _fill_items_table(document, items)

    # 明细行填完再整体替换：合计、税费这些占位符在别的行里，一起走同一张映射表。
    # 键里带【】的是"红字提示短语"，其余是 {{变量}} 名。
    mapping = {k: str(v) for k, v in context.items() if not k.startswith("【")}
    literals = {k: str(v) for k, v in context.items() if k.startswith("【")}
    _replace_in_container(document, mapping, literals)
    for section in document.sections:
        for header_footer in (section.header, section.footer):
            _replace_in_container(header_footer, mapping, literals)

    missing, hints = find_unfilled(document)

    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue(), missing, hints
