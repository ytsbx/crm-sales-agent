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
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt, RGBColor

TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "custom_contract.docx"

#: 正式合同只允许一种颜色。模板里的蓝色（系统变量）、红色（待办提示）都只是
#: 给系统和维护者看的标记，**不能出现在发给客户的文件里**（用户 2026-12-07 拍板
#: "合同肯定是要全黑"）。红字待办是唯一例外：业务员要照着它补内容、补完自己删，
#: 所以未替换的红字保持红色。
BLACK = RGBColor(0, 0, 0)

TOKEN_RE = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")


def _unify_font(run) -> None:
    """把填充值的字体钉成「中文宋体 + 西文 Times New Roman」。

    模板里标签和占位符都是 `ascii="SimSun" / eastAsia="宋体"`。中文字形没问题，
    但数字和字母（合同编号、信用代码、金额、电话）会走 SimSun 的半角西文，
    笔画比旁边中文细一截 —— 「法定代表人：121」看着像换了套字（2026-12-07 反馈）。
    正式合同的通行排法是中文宋体配西文 Times New Roman，这里显式写死；
    `hint="eastAsia"` 让中文标点也落到宋体上，不然逗号句号会跟着 ascii 跑。
    """
    rpr = run._element.get_or_add_rPr()
    rf = rpr.find(qn("w:rFonts"))
    if rf is None:
        rf = OxmlElement("w:rFonts")
        rpr.insert(0, rf)
    rf.set(qn("w:ascii"), "Times New Roman")
    rf.set(qn("w:hAnsi"), "Times New Roman")
    rf.set(qn("w:eastAsia"), "宋体")
    rf.set(qn("w:hint"), "eastAsia")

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


def _fill_run(run, mapping: dict[str, str], literals: dict[str, str]) -> bool:
    """在**单个 run 内**做替换；替换成功就把这一段刷成黑字。

    为什么按 run 而不是整段合并（2026-12-07 改）：
    模板里每个 `{{变量}}` 本身就是独立 run，单 run 替换已经够用；
    整段合并的代价是把同段里的红字待办一起吞进首 run——「联系方式：【必填：…】」
    这种句子，红提示会被染黑，业务员导出后找不到哪里还要补。
    所以：谁被替换了，谁刷黑；没被替换的红字提示原样留在自己的 run 里。
    """
    original = run.text
    if not original:
        return False
    new_text = original
    if "{{" in new_text:
        new_text = TOKEN_RE.sub(lambda m: mapping.get(m.group(1).strip(), m.group(0)), new_text)
    for literal, value in literals.items():
        if literal in new_text:
            new_text = new_text.replace(literal, value)
    if new_text == original:
        return False
    run.text = new_text
    _unify_font(run)
    run.font.color.rgb = BLACK
    return True


def _replace_in_paragraph(
    paragraph, mapping: dict[str, str], literals: dict[str, str]
) -> bool:
    """先逐 run 替换；只有占位符真的被 Word 拆到两个 run 里，才退回整段合并。

    合并是兜底而不是主路径：它保不住段内混排的颜色（红字提示会被染黑），
    只在"逐 run 一个都没换上、但整段文字里确实有 {{" 时才用。
    """
    changed = False
    for run in paragraph.runs:
        changed |= _fill_run(run, mapping, literals)
    if changed:
        return True

    text = "".join(run.text for run in paragraph.runs)
    if "{{" not in text:
        return False
    new_text = TOKEN_RE.sub(lambda m: mapping.get(m.group(1).strip(), m.group(0)), text)
    for literal, value in literals.items():
        if literal in new_text:
            new_text = new_text.replace(literal, value)
    if new_text == text:
        return False
    if paragraph.runs:
        paragraph.runs[0].text = new_text
        _unify_font(paragraph.runs[0])
        paragraph.runs[0].font.color.rgb = BLACK
        for run in paragraph.runs[1:]:
            run.text = ""
    else:
        run = paragraph.add_run(new_text)
        _unify_font(run)
        run.font.color.rgb = BLACK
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
    """写单元格，保留第一段的格式，但把颜色刷成黑（明细里的蓝占位符不能带出去）。"""
    paragraph = cell.paragraphs[0]
    if paragraph.runs:
        paragraph.runs[0].text = value
        _unify_font(paragraph.runs[0])
        paragraph.runs[0].font.color.rgb = BLACK
        for run in paragraph.runs[1:]:
            run.text = ""
    else:
        run = paragraph.add_run(value)
        _unify_font(run)
        run.font.size = Pt(10.5)
        run.font.color.rgb = BLACK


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
    kind = {'不开票':'none','普票':'normal','专票':'special'}.get(context.get('开票类型'))
    if kind in ('none', 'normal', 'special'):
        phrases = {'none':'无需开具发票', 'normal':'增值税普通发票', 'special':'增值税专用发票'}
        for paragraph in list(document.paragraphs):
            if '□ 本合同价格为' in paragraph.text:
                if phrases[kind] not in paragraph.text:
                    paragraph._element.getparent().remove(paragraph._element)
                else:
                    for run in paragraph.runs:
                        if '□' in run.text:
                            run.text = run.text.replace('□', '☑')
            elif kind == 'none' and paragraph.text.startswith('2.5') and '等额发票' in paragraph.text:
                paragraph.text = '2.5　按本合同开票约定，无需开具发票。'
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
