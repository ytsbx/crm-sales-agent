"""报价单 PDF 生成（对客版）。

设计目标：让客户拿到一份像正式报价文件的 PDF，而不是系统表格导出。
- 抬头只保留客户、报价单号、报价日期、有效期；商机/负责人/审批状态等内部字段不进对客文件。
- 明细用「产品名称 + 规格」表达，不把内部 SKU 编码塞进主表。
- 金额汇总右对齐，零金额行不占位置；附加费用不再单独重复一张表。
- 条款只保留付款/交货与备注，页脚改成对客说明，不暴露内部成本快照。

用 reportlab 自带的 STSong-Light 中文字体，不依赖系统字体文件，
所以换一台机器也不会出现「方块字」。
"""

from io import BytesIO
from decimal import Decimal
from typing import Any
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.platypus import (
    HRFlowable,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from app.core.money import format_unit_price

CN_FONT = "STSong-Light"

# 对客文件配色：深墨蓝做主色，浅灰蓝做分隔/底色，正蓝只做一条强调线。
INK = colors.HexColor("#1F2A44")
MUTED = colors.HexColor("#667085")
LINE = colors.HexColor("#E4E9F2")
SOFT = colors.HexColor("#F6F8FC")
ACCENT = colors.HexColor("#2F6DF6")


def _register_font() -> None:
    try:
        pdfmetrics.getFont(CN_FONT)
    except KeyError:
        pdfmetrics.registerFont(UnicodeCIDFont(CN_FONT))


def _fit_numeric_cells(rows, widths, columns, *, font_size, start_row=1) -> TableStyle:
    """仅缩小放不下的数字；保留完整文本、列宽及普通单元格字号。"""
    commands = []
    for row in range(start_row, len(rows)):
        for column in columns:
            text = rows[row][column]
            width = pdfmetrics.stringWidth(text, CN_FONT, font_size)
            # 与 Table 默认左右各 6pt 内边距一致。
            available = widths[column] - 12
            if width > available:
                commands.append(
                    ("FONTSIZE", (column, row), (column, row), font_size * available / width)
                )
    return TableStyle(commands)


def _decimal(value: Any) -> Decimal:
    """金额统一走 Decimal，避免 PDF 上的合计出现浮点尾差。"""
    if value is None or value == "":
        return Decimal("0")
    return Decimal(str(value))


def _group_number_text(text: str) -> str:
    """给整数部分加千分位，小数部分原样保留（不四舍五入单价精度）。"""
    sign = ""
    if text.startswith("-"):
        sign, text = "-", text[1:]
    integer, dot, fraction = text.partition(".")
    grouped = f"{int(integer or '0'):,}"
    return f"{sign}{grouped}{dot}{fraction}"


def _money(value: Any) -> str:
    amount = _decimal(value)
    sign = "-" if amount < 0 else ""
    return f"{sign}¥{abs(amount):,.2f}"


def _html(value: Any) -> str:
    """所有用户可填文本进 Paragraph 前必须转义，避免被当成 HTML/图片标签。"""
    return escape(str(value or ""))


def _quantity_text(item: dict[str, Any]) -> str:
    quantity = Decimal(str(item.get("quantity", 0)))
    text = format(quantity, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    text = _group_number_text(text)
    unit = str(item.get("unit") or "").strip()
    return f"{text} {unit}" if unit else text


def _item_name(item: dict[str, Any]) -> str:
    """产品名称优先用快照名称；定制项没有 SKU 名称时用需求编号兜底。"""
    name = str(item.get("sku_name") or "").strip()
    if name:
        return name
    inquiry_no = str(item.get("inquiry_no") or "").strip()
    if inquiry_no:
        return f"定制需求 {inquiry_no}"
    if item.get("is_custom"):
        return "定制需求"
    return str(item.get("sku_code") or "未命名产品").strip()


def render_quote_pdf(data: dict[str, Any]) -> bytes:
    """把报价单渲染成 PDF 字节流。

    data 结构由 quote.router 组装，包含报价单头、明细、附加费用与合计。
    """
    _register_font()
    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=18 * mm,
        rightMargin=18 * mm,
        topMargin=16 * mm,
        bottomMargin=16 * mm,
        title=f"报价单 {data.get('quote_no', '')}",
        author=str(data.get("company_name") or ""),
    )
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "CNTitle",
        parent=styles["Title"],
        fontName=CN_FONT,
        fontSize=24,
        leading=30,
        textColor=INK,
        spaceAfter=0,
    )
    subtitle_style = ParagraphStyle(
        "CNSubtitle",
        parent=styles["Normal"],
        fontName=CN_FONT,
        fontSize=8,
        leading=12,
        textColor=MUTED,
        alignment=TA_CENTER,
    )
    company_style = ParagraphStyle(
        "CNCompany",
        parent=styles["Normal"],
        fontName=CN_FONT,
        fontSize=10,
        leading=15,
        textColor=MUTED,
        alignment=TA_CENTER,
    )
    meta_label = ParagraphStyle(
        "CNMetaLabel",
        parent=styles["Normal"],
        fontName=CN_FONT,
        fontSize=8,
        leading=12,
        textColor=MUTED,
    )
    meta_value = ParagraphStyle(
        "CNMetaValue",
        parent=styles["Normal"],
        fontName=CN_FONT,
        fontSize=10,
        leading=15,
        textColor=INK,
    )
    item_name_style = ParagraphStyle(
        "CNItemName",
        parent=styles["Normal"],
        fontName=CN_FONT,
        fontSize=9,
        leading=13,
        textColor=INK,
    )
    item_spec_style = ParagraphStyle(
        "CNItemSpec",
        parent=styles["Normal"],
        fontName=CN_FONT,
        fontSize=8.5,
        leading=12,
        textColor=MUTED,
    )
    note_style = ParagraphStyle(
        "CNNote",
        parent=styles["Normal"],
        fontName=CN_FONT,
        fontSize=8.5,
        leading=13,
        textColor=MUTED,
    )
    term_label_style = ParagraphStyle(
        "CNTermLabel",
        parent=styles["Normal"],
        fontName=CN_FONT,
        fontSize=9,
        leading=14,
        textColor=MUTED,
    )
    term_value_style = ParagraphStyle(
        "CNTermValue",
        parent=styles["Normal"],
        fontName=CN_FONT,
        fontSize=9.5,
        leading=14,
        textColor=INK,
    )
    footer_style = ParagraphStyle(
        "CNFooter",
        parent=styles["Normal"],
        fontName=CN_FONT,
        fontSize=8,
        leading=13,
        textColor=MUTED,
        alignment=TA_LEFT,
    )

    story: list[Any] = []

    # 抬头：公司名 → 报价单标题 → 强调线。没有公司名时不硬留空白。
    if data.get("company_name"):
        story.append(Paragraph(_html(data["company_name"]), company_style))
        story.append(Spacer(1, 2 * mm))
    story.append(Paragraph("报 价 单", title_style))
    story.append(Paragraph("QUOTATION", subtitle_style))
    story.append(
        HRFlowable(
            width="100%",
            thickness=1.2,
            color=ACCENT,
            spaceBefore=4 * mm,
            spaceAfter=5 * mm,
        )
    )

    # 抬头信息：只留对客需要的四项。商机、负责人、审批状态、版本都不再进 PDF。
    quote_no = data.get("quote_no") or "-"
    customer_name = data.get("customer_name") or "待核实"
    quote_date = data.get("quote_date") or "-"
    valid_until = data.get("valid_until") or "待核实"
    meta_rows = [
        [
            Paragraph("客户", meta_label),
            Paragraph(_html(customer_name), meta_value),
            Paragraph("报价单号", meta_label),
            Paragraph(_html(quote_no), meta_value),
        ],
        [
            Paragraph("报价日期", meta_label),
            Paragraph(_html(quote_date), meta_value),
            Paragraph("有效期至", meta_label),
            Paragraph(_html(valid_until), meta_value),
        ],
    ]
    meta_table = Table(meta_rows, colWidths=[18 * mm, 67 * mm, 22 * mm, 67 * mm])
    meta_table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )
    story.append(meta_table)
    story.append(Spacer(1, 6 * mm))

    # 明细：产品名称 + 规格是客户识别产品的信息；内部 SKU 不占主列。
    header = ["序号", "产品名称", "规格", "数量", "单价(元)", "金额(元)"]
    rows: list[list[Any]] = [header]
    for index, item in enumerate(data.get("items", []), start=1):
        name = _item_name(item)
        spec = str(item.get("specification") or "").strip()
        if item.get('tax_inclusive_unit_price_exact') is not None:
            spec += f"\n含税参考单价：{format_unit_price(item['tax_inclusive_unit_price_exact'])}"
        rows.append(
            [
                str(index),
                Paragraph(_html(name), item_name_style),
                Paragraph(_html(spec or "—"), item_spec_style),
                _quantity_text(item),
                # 单价保留实际成交精度、末尾不补零（第二轮审查 P2，2026-10-12）：
                # 截成两位会让“单价 × 数量”对不上金额那一栏。
                format_unit_price(item.get("quoted_price", 0)),
                f"{_decimal(item.get('amount', 0)):,.2f}",
            ]
        )
    item_widths = [10 * mm, 55 * mm, 43 * mm, 18 * mm, 24 * mm, 24 * mm]
    items_table = Table(rows, colWidths=item_widths, repeatRows=1)
    items_table.setStyle(
        TableStyle(
            [
                ("FONTNAME", (0, 0), (-1, -1), CN_FONT),
                ("FONTSIZE", (0, 0), (-1, -1), 9),
                ("TEXTCOLOR", (0, 0), (-1, -1), INK),
                ("BACKGROUND", (0, 0), (-1, 0), INK),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), CN_FONT),
                ("ALIGN", (0, 0), (0, -1), "CENTER"),
                ("ALIGN", (3, 0), (5, 0), "RIGHT"),
                ("ALIGN", (3, 1), (5, -1), "RIGHT"),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("LEFTPADDING", (0, 0), (-1, -1), 5),
                ("RIGHTPADDING", (0, 0), (-1, -1), 5),
                ("TOPPADDING", (0, 0), (-1, -1), 7),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
                ("LINEBELOW", (0, 0), (-1, -1), 0.4, LINE),
                ("LINEBELOW", (0, 0), (-1, 0), 0.8, INK),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, SOFT]),
            ]
        )
    )
    items_table.setStyle(_fit_numeric_cells(rows, item_widths, [3, 4, 5], font_size=9))
    story.append(items_table)

    # 单价口径说明放在表格下方，不再塞进金额汇总表里当一行。
    unit_price_note = str(data.get("unit_price_note") or "").strip()
    if unit_price_note:
        story.append(Spacer(1, 2.5 * mm))
        story.append(Paragraph(f"注：{_html(unit_price_note)}", note_style))

    # 金额汇总：只列实际发生的行；0 元运费/其他费用/折扣不再占一行。
    summary = data.get("summary") or {}
    logistics = summary.get("logistics_amount")
    other_charge = summary.get("other_charge_amount")
    if logistics is None:
        logistics = data.get("logistics_amount")
    if other_charge is None:
        other_charge = data.get("other_charge_amount")
    logistics_amount = _decimal(logistics) if logistics is not None else None
    other_amount = _decimal(other_charge) if other_charge is not None else Decimal("0")
    tax_amount = _decimal(summary.get('invoice_tax_amount_exact', 0))
    if not summary.get("price_includes_tax"):
        other_amount -= tax_amount
    subtotal_amount = _decimal(data.get("subtotal_amount", 0))
    discount_amount = _decimal(data.get("discount_amount", 0))

    total_rows: list[list[str]] = [["商品货款", _money(subtotal_amount)]]
    if logistics_amount is not None:
        if logistics_amount != 0:
            total_rows.append(["运费（代收代付）", _money(logistics_amount)])
        if other_amount != 0:
            total_rows.append(["其他费用", _money(other_amount)])
    else:
        # 历史文件没有拆分列：保留原来的“附加费用”一行，不改写老口径。
        charge_amount = _decimal(data.get("charge_amount", 0))
        if charge_amount != 0:
            total_rows.append(["附加费用", _money(charge_amount)])
    if summary.get('invoice_type'):
        total_rows.append([f"{'其中税费' if summary.get('price_includes_tax') else '税费'}（{summary.get('invoice_type_label')} {summary.get('invoice_tax_rate')}%）", _money(tax_amount)])
    if discount_amount != 0:
        total_rows.append(["优惠", _money(discount_amount)])
    total_rows.append(["合计金额", _money(data.get("total_amount", 0))])

    total_index = len(total_rows) - 1
    total_table = Table(total_rows, colWidths=[56 * mm, 30 * mm], hAlign="RIGHT")
    total_table.setStyle(
        TableStyle(
            [
                ("FONTNAME", (0, 0), (-1, -1), CN_FONT),
                ("FONTSIZE", (0, 0), (-1, -1), 10),
                ("TEXTCOLOR", (0, 0), (-1, -1), INK),
                ("ALIGN", (1, 0), (1, -1), "RIGHT"),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                ("LINEABOVE", (0, total_index), (-1, total_index), 0.8, INK),
                ("BACKGROUND", (0, total_index), (-1, total_index), SOFT),
                ("TOPPADDING", (0, total_index), (-1, total_index), 7),
                ("BOTTOMPADDING", (0, total_index), (-1, total_index), 7),
            ]
        )
    )
    total_table.setStyle(
        _fit_numeric_cells(total_rows, [56 * mm, 30 * mm], [1], font_size=10, start_row=0)
    )
    story.append(Spacer(1, 5 * mm))
    story.append(total_table)
    story.append(Spacer(1, 7 * mm))

    # 条款：只留付款、交货和备注；有效期已经在抬头出现，不再重复第二遍。
    term_rows: list[list[Any]] = [
        [
            Paragraph("付款条件", term_label_style),
            Paragraph(_html(data.get("payment_terms") or "双方另行约定"), term_value_style),
        ],
        [
            Paragraph("交货条件", term_label_style),
            Paragraph(_html(data.get("delivery_terms") or "双方另行约定"), term_value_style),
        ],
    ]
    if data.get("remark"):
        term_rows.append(
            [
                Paragraph("备注", term_label_style),
                Paragraph(_html(data["remark"]), term_value_style),
            ]
        )
    term_table = Table(term_rows, colWidths=[24 * mm, 150 * mm])
    term_table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("BACKGROUND", (0, 0), (-1, -1), SOFT),
                ("LEFTPADDING", (0, 0), (-1, -1), 8),
                ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    story.append(term_table)
    story.append(Spacer(1, 10 * mm))
    story.append(
        HRFlowable(width="100%", thickness=0.5, color=LINE, spaceBefore=0, spaceAfter=3 * mm)
    )
    story.append(
        Paragraph(
            "感谢您的询价。本报价单仅供报价参考，最终价格与条款以双方确认的合同为准。",
            footer_style,
        )
    )

    def _page_footer(canvas, document):
        canvas.saveState()
        canvas.setFont(CN_FONT, 7.5)
        canvas.setFillColor(MUTED)
        canvas.setStrokeColor(LINE)
        canvas.setLineWidth(0.5)
        canvas.line(18 * mm, 12 * mm, A4[0] - 18 * mm, 12 * mm)
        canvas.drawString(18 * mm, 8 * mm, f"{quote_no} · 报价单")
        canvas.drawRightString(A4[0] - 18 * mm, 8 * mm, f"第 {document.page} 页")
        canvas.restoreState()

    doc.build(story, onFirstPage=_page_footer, onLaterPages=_page_footer)
    return buffer.getvalue()
