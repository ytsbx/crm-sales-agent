"""打样需求单 / 下单文件的 PDF 渲染（文档 §四「对外模板及生成文件」）。

与报价单、合同同一套中文字体方案（reportlab STSong-Light，不依赖系统字体）。
正文只读 `input_snapshot`（由 service 组装），**不实时回查业务表**：
否则客户资料一改，已经发给工厂的那份文件正文就跟着变了。
"""

import re
from io import BytesIO
from typing import Any
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.platypus import (
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)
from reportlab.platypus.flowables import HRFlowable

CN_FONT = "STSong-Light"

#: A4 去掉左右页边距后的可用宽度：所有表格都按这个宽度铺满，
#: 不要每张表各留一截右侧空白。
CONTENT_WIDTH = 174 * mm

#: 对外单据统一的一套浅色系：标签灰底、细边框、深灰正文。
#: 之前是「标题 + 裸段落」的默认样式，章节像贴在纸上，改成表格后更像一份单据。
LABEL_BG = colors.HexColor("#F5F7FA")
BORDER = colors.HexColor("#DCE3EA")
TEXT = colors.HexColor("#1F2937")
MUTED = colors.HexColor("#64748B")
ACCENT = colors.HexColor("#2F5D8A")

#: 出图程序版本（第八批 §8.10）。改渲染逻辑时**必须**动这个字符串：
#: 它落进 `biz_docs.renderer_version`，用来解释"同一份快照为什么两次出图不同"。
#: 旧原件不会因此改变——它存的是字节，不是"再渲染一遍的承诺"。
RENDERER_VERSION = "bizdoc-pdf/3"


def _register_font() -> None:
    try:
        pdfmetrics.getFont(CN_FONT)
    except KeyError:
        pdfmetrics.registerFont(UnicodeCIDFont(CN_FONT))


def _styles() -> dict[str, ParagraphStyle]:
    base = getSampleStyleSheet()
    return {
        # 抬头：公司名压小、标题放大，下面用一条细线收住，避免"公司名和标题各飘一处"。
        "brand": ParagraphStyle(
            "DocBrand",
            parent=base["Normal"],
            fontName=CN_FONT,
            fontSize=8.5,
            leading=12,
            textColor=MUTED,
        ),
        "title": ParagraphStyle(
            "DocTitle",
            parent=base["Title"],
            fontName=CN_FONT,
            fontSize=20,
            leading=28,
            alignment=TA_CENTER,
            textColor=TEXT,
            spaceAfter=0,
        ),
        "meta_label": ParagraphStyle(
            "DocMetaLabel",
            parent=base["Normal"],
            fontName=CN_FONT,
            fontSize=9,
            leading=13,
            textColor=colors.HexColor("#475569"),
        ),
        "meta_value": ParagraphStyle(
            "DocMetaValue",
            parent=base["Normal"],
            fontName=CN_FONT,
            fontSize=9,
            leading=13,
            textColor=TEXT,
        ),
        "section": ParagraphStyle(
            "DocSection",
            parent=base["Normal"],
            fontName=CN_FONT,
            fontSize=10.5,
            leading=15,
            textColor=ACCENT,
            spaceBefore=14,
            spaceAfter=6,
            wordWrap="CJK",
        ),
        "cell": ParagraphStyle(
            "DocCell",
            parent=base["Normal"],
            fontName=CN_FONT,
            fontSize=9,
            leading=13,
            textColor=TEXT,
            wordWrap="CJK",
        ),
        "cell_label": ParagraphStyle(
            "DocCellLabel",
            parent=base["Normal"],
            fontName=CN_FONT,
            fontSize=9,
            leading=13,
            textColor=colors.HexColor("#475569"),
            wordWrap="CJK",
        ),
        "header": ParagraphStyle(
            "DocTableHeader",
            parent=base["Normal"],
            fontName=CN_FONT,
            fontSize=9,
            leading=13,
            textColor=colors.HexColor("#334155"),
            alignment=TA_CENTER,
            wordWrap="CJK",
        ),
        "body": ParagraphStyle(
            "DocBody",
            parent=base["Normal"],
            fontName=CN_FONT,
            fontSize=9.5,
            leading=16,
            textColor=TEXT,
            spaceAfter=3,
            wordWrap="CJK",
        ),
        # 模板正文的编号行（1. / 2. / 3.）做成悬挂缩进：编号顶格、文字对齐，
        # 比每行都从最左边重新开始更像一份条款。
        "list": ParagraphStyle(
            "DocList",
            parent=base["Normal"],
            fontName=CN_FONT,
            fontSize=9.5,
            leading=16,
            textColor=TEXT,
            leftIndent=12,
            firstLineIndent=-12,
            spaceAfter=3,
            wordWrap="CJK",
        ),
        # 草稿/副本提示做成浅红底提示条，不再是一行裸红字。
        "notice": ParagraphStyle(
            "DocNotice",
            parent=base["Normal"],
            fontName=CN_FONT,
            fontSize=9.2,
            leading=14,
            textColor=colors.HexColor("#B42318"),
            wordWrap="CJK",
        ),
        "footer": ParagraphStyle(
            "DocFooter",
            parent=base["Normal"],
            fontName=CN_FONT,
            fontSize=7.2,
            leading=11,
            textColor=colors.HexColor("#94A3B8"),
            wordWrap="CJK",
        ),
    }

def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(value)


def _esc(value: Any) -> str:
    """进 Paragraph 前必须转义：reportlab 按 XML 解析内容，

    公司名/客户名/正文里的 `<` 或未转义的 `&` 会让渲染抛异常（下载接口 500）。
    注意：Table 的字符串单元格按纯文本绘制、不走 XML 解析，所以只转 Paragraph。
    """
    return escape(_text(value))


def _inline(value: Any) -> str:
    """Paragraph 文本的安全版：先转义，再把 STSong 缺字形的符号交给 Helvetica。

    `·`（产品名里的分隔点）在 STSong-Light 里没有可见字形，直接印会消失；
    `×` 在 STSong 里是全角宽度，规格 `400×300` 看起来像 `400× 300`。这两个符号
    换成内置 Helvetica 后只影响字形，不改变文本内容；其余字符仍走中文字体。
    """
    text = _esc(value)
    for symbol in ("·", "×", "•"):
        text = text.replace(symbol, f'<font name="Helvetica">{symbol}</font>')
    return text


_LIST_PREFIX = re.compile(r"^(\d+)[.、]\s*(?=\D)")


def _list_line(value: Any) -> str:
    """把模板正文的 `1.xxx` / `2、xxx` 统一成 `1. xxx`，只动行首编号后的空白。"""
    line = _text(value).strip()
    return _LIST_PREFIX.sub(r"\1. ", line, count=1)


_ORDER_DRAFT_TITLE_SUFFIX = re.compile(r"[-—]?\s*编号\s*\d+\s*$")


def _display_title(data: dict[str, Any]) -> str:
    """订单草稿需求单的纸面标题去掉内部「编号 13」；其他单据原样。"""
    title = _text(data.get("title")).strip()
    if data.get("is_order_draft"):
        title = _ORDER_DRAFT_TITLE_SUFFIX.sub("", title).rstrip("-— ")
    return title or "订单草稿需求单"


def _part_spec(row: dict[str, Any]) -> str:
    """明细行的「车间依据」：材质 / 工艺 / 图纸版本，拼成一格。

    为什么拼一格而不是铺三列：明细表本来就有名字/规格/数量/单位/备注，
    再铺三列会把每列挤到放不下中文。而这三项车间总是连起来用
    （用什么料、怎么做、按哪版图），合成一格读起来反而更顺。
    """
    parts = [
        str(value).strip()
        for value in (row.get("material"), row.get("craft"))
        if value and str(value).strip()
    ]
    text = " / ".join(parts)
    version = str(row.get("drawing_version") or "").strip()
    if version:
        text = f"{text}（图纸 {version}）" if text else f"图纸 {version}"
    return text


def _p(value: Any, style: ParagraphStyle) -> Paragraph:
    """表格里的文本统一走 Paragraph：长客户名/长规格才能自动换行。"""
    return Paragraph(_inline(value), style)


def _items_table(rows: list[list[str]], headers: list[str], widths: list[float]) -> Table:
    """明细/差异共用表格：表头灰底、细网格、正文可换行。

    以前表头用裸字符串、宽度按各表自己写，几张表右边缘参差不齐；
    现在统一用 Paragraph 单元格，宽度由调用方按 `CONTENT_WIDTH` 分配。
    """
    style = _styles()
    body = [
        [_p(cell, style["cell"]) for cell in row]
        for row in rows
    ]
    table = Table(
        [[_p(header, style["header"]) for header in headers], *body],
        colWidths=widths,
        repeatRows=1,
        hAlign="LEFT",
    )
    table.setStyle(
        TableStyle(
            [
                ("FONTNAME", (0, 0), (-1, -1), CN_FONT),
                ("FONTSIZE", (0, 0), (-1, -1), 9),
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#EEF3F8")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#334155")),
                ("GRID", (0, 0), (-1, -1), 0.4, BORDER),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                # 数量、单位列居中；产品/规格/备注保持左对齐，方便扫读。
                ("ALIGN", (2, 1), (3, -1), "CENTER"),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#FBFCFE")]),
            ]
        )
    )
    return table


def _meta_table(rows: list[list[str]]) -> Table:
    """单据抬头：支持四列两对「标签 / 值」或两列单行。

    订单草稿需求单不需要内部编号/版本/模板号，抬头只剩客户、联系人、日期，
    用两列表更干净；其他单据仍用四列两对。
    """
    style = _styles()
    two_col = bool(rows) and len(rows[0]) == 2
    body = []
    if two_col:
        for label, value in rows:
            body.append([_p(label, style["meta_label"]), _p(value, style["meta_value"])])
    else:
        for row in rows:
            body.append(
                [
                    _p(row[0], style["meta_label"]),
                    _p(row[1], style["meta_value"]),
                    _p(row[2], style["meta_label"]),
                    _p(row[3], style["meta_value"]),
                ]
            )
    widths = [30 * mm, 144 * mm] if two_col else [27 * mm, 60 * mm, 27 * mm, 60 * mm]
    table = Table(body, colWidths=widths, hAlign="LEFT")
    rules = [
        ("FONTNAME", (0, 0), (-1, -1), CN_FONT),
        ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("BACKGROUND", (0, 0), (0, -1), LABEL_BG),
        ("GRID", (0, 0), (-1, -1), 0.4, BORDER),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 7),
        ("RIGHTPADDING", (0, 0), (-1, -1), 7),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]
    if not two_col:
        rules.append(("BACKGROUND", (2, 0), (2, -1), LABEL_BG))
    table.setStyle(TableStyle(rules))
    return table


def _section_table(rows: list[tuple[str, str]]) -> Table:
    """条款/属性统一成两列信息表：标签列灰底，值列可长文换行。

    之前每条都是「一行小标题 + 一行正文」，短字段（币种、草稿修订）会拉出
    大量碎行；改成信息表后同类字段排在一起，单据看起来更像表而不是随笔。
    """
    style = _styles()
    body = [
        [_p(label, style["cell_label"]), _p(value, style["cell"])]
        for label, value in rows
    ]
    table = Table(body, colWidths=[30 * mm, 144 * mm], hAlign="LEFT")
    table.setStyle(
        TableStyle(
            [
                ("FONTNAME", (0, 0), (-1, -1), CN_FONT),
                ("FONTSIZE", (0, 0), (-1, -1), 9),
                ("BACKGROUND", (0, 0), (0, -1), LABEL_BG),
                ("BOX", (0, 0), (-1, -1), 0.5, BORDER),
                ("LINEBELOW", (0, 0), (-1, -2), 0.4, BORDER),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 8),
                ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    return table


def _notice_table(lines: list[str]) -> Table:
    """草稿/副本提示条：浅红底 + 细边框，避免裸红字像报错。"""
    style = _styles()
    table = Table(
        [[Paragraph("<br/>".join(_inline(line) for line in lines), style["notice"])]],
        colWidths=[CONTENT_WIDTH],
        hAlign="LEFT",
    )
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#FEF3F2")),
                ("BOX", (0, 0), (-1, -1), 0.6, colors.HexColor("#FECDCA")),
                ("LEFTPADDING", (0, 0), (-1, -1), 9),
                ("RIGHTPADDING", (0, 0), (-1, -1), 9),
                ("TOPPADDING", (0, 0), (-1, -1), 7),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
            ]
        )
    )
    return table


def _draw_page_number(canvas, doc: SimpleDocTemplate) -> None:
    """页脚只放页码，不挤在正文页脚说明里；多页时每一页都能定位。"""
    canvas.saveState()
    canvas.setFont(CN_FONT, 7.5)
    canvas.setFillColor(colors.HexColor("#94A3B8"))
    canvas.drawRightString(A4[0] - 18 * mm, 9 * mm, f"第 {doc.page} 页")
    canvas.restoreState()


def render_biz_doc_pdf(data: dict[str, Any]) -> bytes:
    """把一份对外单据渲染成 PDF 字节流。

    data 由 bizdoc.service 组装（单据头 + 来源 + 客户 + 明细 + 差异 + 条款 + 校验值）。
    """
    _register_font()
    style = _styles()
    # `doc_pdf_data` 新增标记之前生成的历史快照没有 `is_order_draft`，
    # 用标题兜底：草稿需求单的标题固定以「订单草稿需求单」开头。
    is_order_draft = bool(data.get("is_order_draft")) or _text(data.get("title")).startswith("订单草稿需求单")
    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        # SimpleDocTemplate 的 Frame 默认有 6pt 内边距；不扣掉的话表格会比
        # 正文标题线往右偏 6pt，左右页边距看起来一宽一窄。
        leftMargin=18 * mm - 6,
        rightMargin=18 * mm - 6,
        topMargin=16 * mm - 6,
        bottomMargin=18 * mm - 6,
        title=_display_title(data),
    )

    flow: list[Any] = []
    company = _text(data.get("company_name")).strip()
    # 草稿需求单的公司名为空时不再印占位的「本公司」；生产环境配了公司名才显示。
    if company or not is_order_draft:
        flow.append(Paragraph(_inline(company or "本公司"), style["brand"]))
        flow.append(Spacer(1, 2))
    flow.append(Paragraph(_inline(_display_title(data)), style["title"]))
    flow.append(
        HRFlowable(
            width=CONTENT_WIDTH,
            thickness=0.9,
            color=ACCENT,
            spaceBefore=7,
            spaceAfter=10,
        )
    )

    # 草稿/副本提示合并成一条提示带：两者都是"这份不能当正式原件"的信号，
    # 分两行裸红字既占地方又像系统报错。
    notices: list[str] = []
    if data.get("is_draft"):
        # 优先印**快照里记下的真实原因**（2026-10-14 审查修）：
        # 草稿有两条来源：① 模板变量未解析；② 调用方标的原因
        # （报价未过审批 / 主数据未确认 / 运费未确认）。情形②时 `token_issues`
        # 是空的，不能写死"模板变量未解析"。
        issues = data.get("token_issues") or []
        reason = _text(data.get("draft_reason")).strip()
        if issues:
            detail = "；".join(
                _text(issue.get("message") or issue.get("token")) for issue in issues
            )
            reason = f"{reason}（模板变量未解析：{detail}）" if reason else f"模板变量未解析：{detail}"
        notices.append("【草稿】本文件不是正式对外文件：" + (reason or "原因见生成记录"))

    # 副本标记（第八批 §8.10）：这一份不是生成时存档的那份字节，而是现在按快照
    # 重出的。必须在纸面上写明，否则一份"重建副本"会被当成当初发给客户的原件。
    if data.get("copy_notice"):
        notices.append(f"【{data['copy_notice']}】")

    if notices:
        flow.append(_notice_table(notices))
        flow.append(Spacer(1, 8))

    if is_order_draft:
        # 订单草稿需求单不印内部编号、版本、模板号和来源报价号，只留核对需要的
        # 客户、联系人、生成日期；内部编号仍完整保存在数据库和下载文件名里。
        meta_rows = [["客户", _text(data.get("customer_name")) or "-"]]
        contact = _text(data.get("contact_name")).strip()
        if contact:
            meta_rows.append(["联系人", contact])
        meta_rows.append(["生成日期", _text(data.get("created_date"))])
    else:
        meta_rows = [
            ["单据编号", _text(data.get("doc_no")), "单据版本", f"V{_text(data.get('version'))}"],
            ["生成日期", _text(data.get("created_date")), "单据状态", _text(data.get("status_label"))],
            ["客户", _text(data.get("customer_name")) or "-", "联系人", _text(data.get("contact_name")) or "-"],
        ]
        source = data.get("source") or {}
        if source.get("no"):
            meta_rows.append(
                [
                    "来源单据",
                    f"{_text(source.get('label'))} {_text(source.get('no'))}"
                    + (f"（第 {source['version']} 版）" if source.get("version") else ""),
                    "模板版本",
                    f"V{_text(data.get('template_version'))}",
                ]
            )
    flow.append(_meta_table(meta_rows))

    items = data.get("items") or []
    flow.append(Paragraph("明细", style["section"]))
    if items:
        # 「车间依据」（材质/工艺/图纸版本）是打样单才有的，逐行不同。
        # 下单文件与打样单共用这个渲染函数，所以只有真有值时才加这一列——
        # 否则会给下单文件白加一列空格子。
        has_part_spec = any(_part_spec(row) for row in items)
        headers = ["产品 / 需求", "规格", "数量", "单位"]
        if has_part_spec:
            # 六列必须仍然合计 174mm，否则表格会越过右侧页边距。
            widths = [44 * mm, 34 * mm, 14 * mm, 12 * mm, 42 * mm, 28 * mm]
            headers.append("材质 / 工艺 / 图纸")
        else:
            widths = [48 * mm, 42 * mm, 18 * mm, 14 * mm]
        headers.append("备注")
        if not has_part_spec:
            widths.append(52 * mm)

        rows = []
        for row in items:
            cells = [
                _text(row.get("name")),
                _text(row.get("spec")),
                _text(row.get("quantity")),
                _text(row.get("unit")),
            ]
            if has_part_spec:
                cells.append(_part_spec(row))
            cells.append(_text(row.get("remark")))
            rows.append(cells)
        flow.append(_items_table(rows, headers, widths))
    else:
        flow.append(Paragraph("（无明细）", style["body"]))

    diffs = data.get("diffs") or []
    if diffs:
        flow.append(Paragraph("与来源单据的差异", style["section"]))
        flow.append(
            _items_table(
                [
                    [
                        _text(row.get("item")),
                        _text(row.get("field")),
                        _text(row.get("before")) or "—",
                        _text(row.get("after")) or "—",
                    ]
                    for row in diffs
                ],
                ["明细行", "字段", "来源值", "本次值"],
                [55 * mm, 35 * mm, 42 * mm, 42 * mm],
            )
        )

    section_rows: list[tuple[str, str]] = []
    # 草稿需求单不印币种和「草稿修订」这种内部计数；其余交付/付款条款保留。
    hidden_labels = {"币种", "草稿修订"} if is_order_draft else set()
    for section in data.get("sections") or []:
        label = _text(section.get("label"))
        value = _text(section.get("value")).strip()
        if not value or label in hidden_labels:
            continue
        if is_order_draft and label == "单据性质":
            # 标题已经写了「订单草稿需求单」，正文不再重复「订单草稿」四个字。
            value = value.removeprefix("订单草稿，")
        # label 也必须转义（2026-10-14 审查修）：reportlab 的 Paragraph 按 XML
        # 解析，而 label 里可能拼了样品明细的自由文本（String(200)、无字符过滤）；
        # 含 </b>/<b> 这类标签形状的串会让渲染抛 ValueError，生成接口 500。
        section_rows.append((label, value))
    if section_rows:
        flow.append(Paragraph("订单信息" if is_order_draft else "单据信息", style["section"]))
        flow.append(_section_table(section_rows))

    body = _text(data.get("body")).strip()
    if body:
        flow.append(Paragraph("说明", style["section"]))
        for line in body.splitlines():
            if line.strip():
                flow.append(Paragraph(_inline(_list_line(line)), style["list"]))

    # 页脚：普通单据保留校验值与存档说明；订单草稿需求单是给核对/车间看的，
    # 不再印 SHA 和系统说明，只留页码（由 onPage 绘制）。
    if not is_order_draft:
        flow.append(Spacer(1, 18))
        flow.append(HRFlowable(width=CONTENT_WIDTH, thickness=0.5, color=BORDER, spaceAfter=5))
        flow.append(
            Paragraph(
                f"内容校验值（SHA-256，按本文的快照与模板版本计算）："
                f"{_inline(data.get('content_sha256'))}",
                style["footer"],
            )
        )
        flow.append(
            Paragraph(
                "本文件由系统按生成时的快照出图；之后改动业务资料不会改变本文内容，"
                "需要更新请重新生成一份（旧文件保留）。",
                style["footer"],
            )
        )
        # 按版本冻结时确实没记录的栏位（历史文件）：在纸面上说明"这些不是当时的空白，
        # 是系统没留存"，免得客户以为业务当时就是这么定的
        gaps = (data.get("frozen") or {}).get("gaps") or []
        if gaps:
            flow.append(
                Paragraph(
                    "未留存项（生成时未记录，待核实）："
                    + "；".join(
                        f"{_inline(gap.get('label'))}（{_inline(gap.get('display'))}）"
                        for gap in gaps[:8]
                    ),
                    style["footer"],
                )
            )

    doc.build(flow, onFirstPage=_draw_page_number, onLaterPages=_draw_page_number)
    return buffer.getvalue()
