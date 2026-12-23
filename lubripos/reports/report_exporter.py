"""Generic report exporters: any report dict -> styled PDF or Excel.

A report dict (see report_service) carries columns + rows + summary. These
two functions render it consistently, so all 8 reports share one renderer.
Money columns/summary values are integer minor units; we format with the
shop currency for PDF and as real numbers (with a money number-format) for
Excel so totals stay computable in the sheet.
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import (
    KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle,
)

from ..core.money import format_money

# Monochrome palette: black text, grey rules, light-grey header fill
# so invoices/reports print cleanly on black-and-white printers.
ACCENT = colors.black
MUTED = colors.HexColor("#555555")
LINE = colors.HexColor("#999999")
HEADER_BG = colors.HexColor("#e6e6e6")


def _currency(company: dict) -> tuple[str, int, int]:
    symbol = company.get("currency_symbol", "Rs")
    mu = company.get("currency_minor_units", 100)
    decimals = max(0, len(str(mu)) - 1)
    return symbol, mu, decimals


_METHODS = ["Cash", "Bank", "EasyPaisa", "JazzCash"]


def _content_col_widths(cols, rows, avail, symbol, mu, font_size=8):
    """Give every column at least the width its OWN widest content needs on a
    single line, so cells don't wrap and EVERY row is the same (single-line)
    height. Numeric columns keep full width; leftover goes to text columns. If
    the row genuinely can't fit the page width, everything scales down together."""
    def disp(c, val):
        if val is None:
            return ""
        return format_money(int(val or 0), symbol, mu) if c.get("money") else str(val)

    char_w = font_size * 0.62
    pad = 10
    mins, is_text = [], []
    for c in cols:
        widest = len(str(c.get("label", "")))
        for row in rows:
            widest = max(widest, len(disp(c, row.get(c["key"]))))
        mins.append(max(widest, 2) * char_w + pad)
        is_text.append(c.get("align", "left") != "right")

    total_min = sum(mins) or 1
    num_min = sum(m for m, t in zip(mins, is_text) if not t)
    text_min = sum(m for m, t in zip(mins, is_text) if t)
    if total_min >= avail:
        if any(is_text) and num_min < avail and text_min > 0:
            room = avail - num_min
            widths = [m if not t else max(room * m / text_min, 6 * char_w)
                      for m, t in zip(mins, is_text)]
        else:
            widths = [avail * m / total_min for m in mins]
    else:
        extra = avail - total_min
        text_weight = text_min or total_min
        any_text = any(is_text)
        widths = [m + (extra * m / text_weight if (t or not any_text) else 0)
                  for m, t in zip(mins, is_text)]
    # Final safety clamp: the floors / per-column minimums above can push the
    # total past the printable width, which makes ReportLab run the right-most
    # column (e.g. "Value") off the page edge so its amounts are clipped. If that
    # happens, scale every column down proportionally so the whole row fits the
    # page. Worst case a tight numeric cell wraps to a second line, but no column
    # is ever cut off. (Use Landscape for very wide reports to avoid wrapping.)
    total = sum(widths)
    if total > avail:
        widths = [w * avail / total for w in widths]
    return widths


def _box_style():
    return TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.4, LINE),
        ("INNERGRID", (0, 0), (-1, -1), 0.3, LINE),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
    ])


def _multi_pdf(story, report, symbol, mu, cell, with_cards, avail=760):
    """Append a multi-section report to a story. with_cards=True adds the
    day-close KPI + payment strip; with_cards=False appends a summary block."""
    def money(v):
        return format_money(int(v or 0), symbol, mu)

    hsec = ParagraphStyle("sec", parent=cell, fontSize=9.5, leading=11,
                          spaceBefore=4, spaceAfter=1)

    if with_cards:
        kpi_cells = []
        for s in report.get("summary", []):
            val = money(s["value"]) if s.get("money") else str(s["value"])
            kpi_cells.append(Paragraph(f"<b>{s['label']}</b><br/>{val}", cell))
        if kpi_cells:
            # wrap into rows of 4 so the summary reads as a clean grid instead of
            # one cramped strip of many narrow columns.
            per_row = 4
            grid = [kpi_cells[i:i + per_row]
                    for i in range(0, len(kpi_cells), per_row)]
            if grid and len(grid[-1]) < per_row:
                grid[-1] += [Paragraph("", cell)] * (per_row - len(grid[-1]))
            kt = Table(grid, hAlign="LEFT")
            kt.setStyle(_box_style())
            story.append(kt)
            story.append(Spacer(1, 6))

        # cash-vs-digital split (only channels that actually took money)
        pays = report.get("payments", {})
        pcells = [Paragraph(f"<b>{m}</b><br/>{money(pays.get(m, 0))}", cell)
                  for m in _METHODS if pays.get(m)]
        if pcells:
            if len(pcells) < 4:
                pcells += [Paragraph("", cell)] * (4 - len(pcells))
            pt = Table([pcells], hAlign="LEFT")
            pt.setStyle(_box_style())
            story.append(pt)
        story.append(Spacer(1, 10))

    for sec in report.get("sections", []):
        cols = sec["columns"]
        data = [[Paragraph(f"<b>{c['label']}</b>", cell) for c in cols]]
        for row in sec["rows"]:
            line = []
            for c in cols:
                val = row.get(c["key"])
                txt = money(val) if c.get("money") else ("" if val is None else escape(str(val)))
                line.append(Paragraph(txt, cell))
            data.append(line)
        if len(data) == 1:
            data.append([Paragraph("<i>None.</i>", cell)]
                        + [Paragraph("", cell)] * (len(cols) - 1))
        total_line = ([Paragraph(f"<b>{sec['total_label']}</b>", cell)]
                      + [Paragraph("", cell)] * (len(cols) - 2)
                      + [Paragraph(f"<b>{money(sec['total'])}</b>", cell)])
        data.append(total_line)
        aligns = [c.get("align", "left").upper() for c in cols]
        col_widths = _content_col_widths(cols, sec["rows"], avail, symbol, mu)
        tbl = Table(data, repeatRows=1, hAlign="LEFT", colWidths=col_widths)
        style = [
            ("BACKGROUND", (0, 0), (-1, 0), HEADER_BG),
            ("ROWBACKGROUNDS", (0, 1), (-1, -2), [colors.white, colors.HexColor("#f2f2f2")]),
            ("LINEABOVE", (0, -1), (-1, -1), 0.5, LINE),
            ("TOPPADDING", (0, 0), (-1, -1), 2),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
            ("LEFTPADDING", (0, 0), (-1, -1), 5),
            ("RIGHTPADDING", (0, 0), (-1, -1), 5),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ]
        for idx, a in enumerate(aligns):
            style.append(("ALIGN", (idx, 0), (idx, -1), a))
        tbl.setStyle(TableStyle(style))
        # keep the section heading with its table so a section never breaks across
        # pages (if a section is taller than a whole page, ReportLab still flows it)
        story.append(KeepTogether([
            Paragraph(f"<b>{escape(str(sec['name']))}</b>", hsec), tbl, Spacer(1, 4)]))

    if not with_cards:
        summ_rows = []
        for s in report.get("summary", []):
            v = money(s["value"]) if s.get("money") else str(s["value"])
            summ_rows.append([Paragraph(f"<b>{s['label']}</b>", cell), Paragraph(v, cell)])
        if summ_rows:
            summ = Table(summ_rows, colWidths=[70 * mm, 50 * mm], hAlign="RIGHT")
            summ.setStyle(TableStyle([
                ("ALIGN", (1, 0), (1, -1), "RIGHT"),
                ("LINEABOVE", (0, 0), (-1, 0), 0.5, LINE),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ]))
            story.append(Spacer(1, 6))
            story.append(summ)


# ===================== PDF =====================
def to_pdf(report: dict[str, Any], company: dict[str, Any], output_path: str | Path) -> str:
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    symbol, mu, _ = _currency(company)

    styles = getSampleStyleSheet()
    # Compact by design: small headings, tight leading and margins so many more
    # rows fit per page (less paper for the same data).
    h_shop = ParagraphStyle("shop", parent=styles["Title"], fontSize=13, alignment=TA_LEFT,
                            textColor=colors.black, spaceAfter=0, leading=15)
    h_title = ParagraphStyle("title", parent=styles["Title"], fontSize=12, alignment=TA_LEFT,
                             textColor=ACCENT, spaceBefore=1, leading=14)
    p_muted = ParagraphStyle("muted", parent=styles["Normal"], fontSize=8, textColor=MUTED)
    cell = ParagraphStyle("cell", parent=styles["Normal"], fontSize=8, leading=9.5)

    # Page orientation: PORTRAIT by default (the shop prints on portrait paper);
    # a very wide report can still opt in with report["orientation"] = "landscape".
    page = landscape(A4) if str(report.get("orientation")).lower() == "landscape" else A4
    doc = SimpleDocTemplate(
        str(output_path), pagesize=page,
        leftMargin=10 * mm, rightMargin=10 * mm, topMargin=10 * mm, bottomMargin=10 * mm,
        title=report["title"],
    )
    story: list = [
        Paragraph(escape(company.get("shop_name") or "Penguix"), h_shop),
        Paragraph(escape(report["title"]), h_title),
        Paragraph(f"{escape(report.get('subtitle') or '')} &nbsp;&nbsp;|&nbsp;&nbsp; "
                  f"Generated {datetime.now().strftime('%Y-%m-%d %H:%M')}", p_muted),
        Spacer(1, 4),
    ]

    if report.get("layout") in ("day_close", "sections"):
        _multi_pdf(story, report, symbol, mu, cell,
                   with_cards=report.get("layout") == "day_close", avail=doc.width)
        doc.build(story)
        return str(output_path)

    cols = report["columns"]
    header = [Paragraph(f"<b>{c['label']}</b>", cell) for c in cols]
    table_data = [header]
    for row in report["rows"]:
        line = []
        for c in cols:
            val = row.get(c["key"])
            if val is None:
                txt = ""
            elif c.get("money"):
                txt = format_money(int(val), symbol, mu)
            else:
                txt = escape(str(val))
            line.append(Paragraph(txt, cell))
        table_data.append(line)

    if len(table_data) == 1:
        table_data.append([Paragraph("<i>No data for this period.</i>", cell)]
                          + [Paragraph("", cell)] * (len(cols) - 1))

    aligns = [c.get("align", "left").upper() for c in cols]
    col_widths = _content_col_widths(cols, report["rows"], doc.width, symbol, mu)
    tbl = Table(table_data, repeatRows=1, hAlign="LEFT", colWidths=col_widths)
    style = [
        ("BACKGROUND", (0, 0), (-1, 0), HEADER_BG),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.black),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f2f2f2")]),
        ("LINEBELOW", (0, -1), (-1, -1), 0.4, LINE),
        ("TOPPADDING", (0, 0), (-1, -1), 2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]
    for i, a in enumerate(aligns):
        style.append(("ALIGN", (i, 0), (i, -1), a))
    tbl.setStyle(TableStyle(style))
    story.append(tbl)
    story.append(Spacer(1, 6))

    # summary block
    summ_rows = []
    for s in report.get("summary", []):
        v = format_money(int(s["value"]), symbol, mu) if s.get("money") else str(s["value"])
        summ_rows.append([Paragraph(f"<b>{s['label']}</b>", cell), Paragraph(v, cell)])
    if summ_rows:
        summ = Table(summ_rows, colWidths=[70 * mm, 50 * mm], hAlign="RIGHT")
        summ.setStyle(TableStyle([
            ("ALIGN", (1, 0), (1, -1), "RIGHT"),
            ("LINEABOVE", (0, 0), (-1, 0), 0.5, LINE),
            ("TOPPADDING", (0, 0), (-1, -1), 1.5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5),
        ]))
        story.append(summ)

    doc.build(story)
    return str(output_path)


def _day_close_xlsx(report, company, output_path, wb, ws, symbol, mu, money_fmt, with_payments=True):
    """Write the day-close report (summary, payment split, three sections)
    into a worksheet and save."""
    bold = Font(bold=True)
    title_font = Font(bold=True, size=14)
    header_fill = PatternFill("solid", fgColor="E6E6E6")
    header_font = Font(bold=True, color="000000")

    ws.cell(1, 1, company.get("shop_name") or "Penguix").font = title_font
    ws.cell(2, 1, report["title"]).font = bold
    ws.cell(3, 1, report.get("subtitle", "")).font = Font(italic=True, color="64748B")

    r = 5
    ws.cell(r, 1, "Summary").font = bold
    r += 1
    for s in report.get("summary", []):
        ws.cell(r, 1, s["label"]).font = bold
        c = ws.cell(r, 2)
        if s.get("money"):
            c.value = float(Decimal(int(s["value"])) / mu)
            c.number_format = money_fmt
        else:
            c.value = s["value"]
        r += 1

    if with_payments:
        r += 1
        ws.cell(r, 1, "Money received by method").font = bold
        r += 1
        pays = report.get("payments", {})
        for m in ("Cash", "Bank", "EasyPaisa", "JazzCash"):
            ws.cell(r, 1, m)
            c = ws.cell(r, 2)
            c.value = float(Decimal(int(pays.get(m, 0))) / mu)
            c.number_format = money_fmt
            r += 1

    r += 2
    for sec in report.get("sections", []):
        ws.cell(r, 1, sec["name"]).font = bold
        r += 1
        cols = sec["columns"]
        for j, c in enumerate(cols, start=1):
            cell = ws.cell(r, j, c["label"] + (f" ({symbol})" if c.get("money") else ""))
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="right" if c.get("align") == "right" else "left")
        r += 1
        for row in sec["rows"]:
            for j, c in enumerate(cols, start=1):
                val = row.get(c["key"])
                cell = ws.cell(r, j)
                if c.get("money"):
                    cell.value = float(Decimal(int(val or 0)) / mu)
                    cell.number_format = money_fmt
                    cell.alignment = Alignment(horizontal="right")
                else:
                    cell.value = "" if val is None else val
                    if c.get("align") == "right":
                        cell.alignment = Alignment(horizontal="right")
            r += 1
        ws.cell(r, 1, sec["total_label"]).font = bold
        tc = ws.cell(r, len(cols))
        tc.value = float(Decimal(int(sec["total"])) / mu)
        tc.number_format = money_fmt
        tc.font = bold
        r += 2

    for j in range(1, 6):
        ws.column_dimensions[get_column_letter(j)].width = 26 if j == 1 else 15
    wb.save(output_path)
    return str(output_path)



# ===================== Excel =====================
def to_xlsx(report: dict[str, Any], company: dict[str, Any], output_path: str | Path) -> str:
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    symbol, mu, decimals = _currency(company)
    money_fmt = f'#,##0.{"0" * decimals}' if decimals else "#,##0"

    wb = Workbook()
    ws = wb.active
    ws.title = report["key"][:31]

    if report.get("layout") in ("day_close", "sections"):
        return _day_close_xlsx(report, company, output_path, wb, ws, symbol, mu, money_fmt,
                               with_payments=report.get("layout") == "day_close")

    cols = report["columns"]
    ncols = len(cols)
    bold = Font(bold=True)
    title_font = Font(bold=True, size=14)
    header_fill = PatternFill("solid", fgColor="E6E6E6")
    header_font = Font(bold=True, color="000000")

    ws.cell(1, 1, company.get("shop_name") or "Penguix").font = title_font
    ws.cell(2, 1, report["title"]).font = bold
    ws.cell(3, 1, f"{report.get('subtitle','')}  |  Generated "
                  f"{datetime.now().strftime('%Y-%m-%d %H:%M')}")
    ws.cell(3, 1).font = Font(italic=True, color="64748B")

    header_row = 5
    for j, c in enumerate(cols, start=1):
        label = c["label"] + (f" ({symbol})" if c.get("money") else "")
        cell = ws.cell(header_row, j, label)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="right" if c.get("align") == "right" else "left")

    r = header_row + 1
    for row in report["rows"]:
        for j, c in enumerate(cols, start=1):
            val = row.get(c["key"])
            cell = ws.cell(r, j)
            if c.get("money") and val is None:
                cell.value = None
            elif c.get("money"):
                cell.value = float(Decimal(int(val or 0)) / mu)
                cell.number_format = money_fmt
                cell.alignment = Alignment(horizontal="right")
            else:
                cell.value = "" if val is None else val
                if c.get("align") == "right":
                    cell.alignment = Alignment(horizontal="right")
        r += 1

    # summary block (only when there is one — keeps a plain data export clean so
    # it round-trips through the product importer without a stray "Summary" row)
    if report.get("summary"):
        r += 1
        ws.cell(r, 1, "Summary").font = bold
        r += 1
    for s in report.get("summary", []):
        ws.cell(r, 1, s["label"]).font = bold
        cell = ws.cell(r, 2)
        if s.get("money"):
            cell.value = float(Decimal(int(s["value"])) / mu)
            cell.number_format = money_fmt
        else:
            cell.value = s["value"]
        r += 1

    # column widths
    for j in range(1, ncols + 1):
        width = max(12, len(str(cols[j - 1]["label"])) + 4)
        if j == 1:
            width = max(width, 24)
        ws.column_dimensions[get_column_letter(j)].width = width

    wb.save(output_path)
    return str(output_path)
