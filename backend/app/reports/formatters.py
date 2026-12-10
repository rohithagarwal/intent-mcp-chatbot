"""Modular, reusable multi-format report formatters (PDF, Excel, Word, PowerPoint, CSV, JSON, MD)."""

from __future__ import annotations

import io
import json
import zipfile
from xml.sax.saxutils import escape as xml_escape

import openpyxl
import pandas as pd
from docx import Document as DocxDocument
from docx.shared import Inches, Pt
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from pptx import Presentation
from pptx.chart.data import CategoryChartData
from pptx.dml.color import RGBColor
from pptx.enum.chart import XL_CHART_TYPE
from pptx.util import Inches as PptInches
from pptx.util import Pt as PptPt
from reportlab.lib import colors
from reportlab.lib.pagesizes import landscape, letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from app.reports.schemas import ReportDataBundle, ReportFormat

SUPPORTED_FORMAT_CONTENT_TYPES: dict[ReportFormat, str] = {
    "pdf": "application/pdf",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "csv": "text/csv; charset=utf-8",
    "json": "application/json; charset=utf-8",
    "md": "text/markdown; charset=utf-8",
}


class ReportFormatError(ValueError):
    """Raised when an unsupported or corrupted report artifact is encountered."""


def _human_col(col: str) -> str:
    return col.replace("_", " ").title()


def _format_cell(value: object) -> str:
    if value is None:
        return "-"
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, float):
        return f"{value:,.2f}"
    return str(value)


def validate_artifact_bytes(fmt: ReportFormat, payload: bytes) -> None:
    """Verify structural integrity of generated report bytes for the target format."""
    if not payload:
        raise ReportFormatError(f"Generated {fmt} payload is empty.")

    if fmt == "pdf":
        if not payload.startswith(b"%PDF-"):
            raise ReportFormatError("Invalid PDF artifact header.")
    elif fmt in {"xlsx", "docx", "pptx"}:
        try:
            with zipfile.ZipFile(io.BytesIO(payload), "r") as zf:
                names = set(zf.namelist())
            if fmt == "xlsx" and not any(n.startswith("xl/") for n in names):
                raise ReportFormatError("Invalid XLSX archive structure.")
            if fmt == "docx" and "word/document.xml" not in names:
                raise ReportFormatError("Invalid DOCX archive structure.")
            if fmt == "pptx" and "ppt/presentation.xml" not in names:
                raise ReportFormatError("Invalid PPTX archive structure.")
        except zipfile.BadZipFile as exc:
            raise ReportFormatError(f"Corrupted {fmt.upper()} archive.") from exc
    elif fmt == "json":
        try:
            parsed = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ReportFormatError("Invalid JSON artifact payload.") from exc
        if not isinstance(parsed, dict) or "rows" not in parsed:
            raise ReportFormatError("JSON artifact missing required top-level structure.")
    elif fmt in {"csv", "md"}:
        try:
            text = payload.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ReportFormatError(f"Invalid UTF-8 text in {fmt} artifact.") from exc
        if not text.strip():
            raise ReportFormatError(f"Empty {fmt} text artifact.")
    else:
        raise ReportFormatError(f"Unsupported report format '{fmt}'.")


def _format_pdf(bundle: ReportDataBundle) -> bytes:
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=landscape(letter),
        leftMargin=0.55 * inch,
        rightMargin=0.55 * inch,
        topMargin=0.72 * inch,
        bottomMargin=0.60 * inch,
        title=bundle.title,
    )
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "ReportTitle",
        parent=styles["Heading1"],
        fontSize=16,
        textColor=colors.HexColor("#0F172A"),
        spaceAfter=4,
    )
    sub_style = ParagraphStyle(
        "ReportSub",
        parent=styles["Normal"],
        fontSize=9,
        textColor=colors.HexColor("#475569"),
        spaceAfter=10,
    )
    sec_style = ParagraphStyle(
        "SectionHead",
        parent=styles["Heading2"],
        fontSize=12,
        textColor=colors.HexColor("#0F172A"),
        spaceBefore=8,
        spaceAfter=6,
    )
    cell_style = ParagraphStyle("CellText", parent=styles["Normal"], fontSize=8, leading=10)
    hdr_style = ParagraphStyle(
        "HdrText", parent=styles["Normal"], fontSize=8, leading=10, textColor=colors.white
    )

    story: list[Any] = [
        Paragraph(xml_escape(bundle.title), title_style),
        Paragraph(
            xml_escape(f"{bundle.subtitle} | Generated: {bundle.generated_at} | Synthetic Data"),
            sub_style,
        ),
    ]

    if bundle.summary_metrics:
        story.append(Paragraph("Executive Summary", sec_style))
        metric_rows = [[Paragraph("<b>Metric</b>", hdr_style), Paragraph("<b>Value</b>", hdr_style)]]
        for k, v in bundle.summary_metrics.items():
            metric_rows.append(
                [Paragraph(xml_escape(_human_col(k)), cell_style), Paragraph(xml_escape(_format_cell(v)), cell_style)]
            )
        m_tbl = Table(metric_rows, colWidths=[3.0 * inch, 6.8 * inch], repeatRows=1)
        m_tbl.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1E293B")),
                    ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F8FAFC")]),
                    ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#CBD5E1")),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("PADDING", (0, 0), (-1, -1), 5),
                ]
            )
        )
        story.extend([m_tbl, Spacer(1, 10)])

    story.append(Paragraph("Detailed Records", sec_style))
    if not bundle.rows:
        story.append(Paragraph("No matching records found for the applied filters.", sub_style))
    else:
        cols = bundle.columns[:8]
        total_w = 9.8 * inch
        col_w = total_w / max(1, len(cols))
        tbl_rows = [[Paragraph(f"<b>{xml_escape(_human_col(c))}</b>", hdr_style) for c in cols]]
        for r in bundle.rows[:120]:
            tbl_rows.append([Paragraph(xml_escape(_format_cell(r.get(c))), cell_style) for c in cols])
        tbl = Table(tbl_rows, colWidths=[col_w] * len(cols), repeatRows=1)
        tbl.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0F172A")),
                    ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F1F5F9")]),
                    ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#CBD5E1")),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("PADDING", (0, 0), (-1, -1), 4),
                ]
            )
        )
        story.append(tbl)

    if bundle.citations or bundle.policy_notes:
        story.extend([Spacer(1, 10), Paragraph("Governance & Sources", sec_style)])
        for note in bundle.policy_notes:
            story.append(Paragraph(f"- {xml_escape(note)}", cell_style))
        for src in bundle.citations:
            story.append(Paragraph(f"- Source: {xml_escape(src)}", cell_style))

    def _draw_chrome(canvas: Any, current_doc: Any) -> None:
        canvas.saveState()
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(colors.HexColor("#64748B"))
        canvas.drawString(0.55 * inch, 7.98 * inch, "Intent-Based AI Chatbot with MCP  |  Synthetic Enterprise Report")
        canvas.drawRightString(10.45 * inch, 7.98 * inch, bundle.report_type.replace("_", " ").upper())
        canvas.line(0.55 * inch, 7.90 * inch, 10.45 * inch, 7.90 * inch)
        canvas.line(0.55 * inch, 0.45 * inch, 10.45 * inch, 0.45 * inch)
        canvas.drawString(0.55 * inch, 0.30 * inch, f"Generated {bundle.generated_at} (is_synthetic: true)")
        canvas.drawRightString(10.45 * inch, 0.30 * inch, f"Page {current_doc.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=_draw_chrome, onLaterPages=_draw_chrome)
    return buf.getvalue()


def _style_xlsx_sheet(ws: Any, headers: list[str], rows: list[dict[str, Any]]) -> None:
    header_fill = PatternFill(start_color="0F172A", end_color="0F172A", fill_type="solid")
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    body_font = Font(name="Calibri", size=10)

    ws.append([_human_col(h) for h in headers])
    for idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="left", vertical="center")

    for r in rows:
        ws.append([r.get(h) for h in headers])

    for row_idx in range(2, len(rows) + 2):
        for col_idx, col_name in enumerate(headers, start=1):
            c = ws.cell(row=row_idx, column=col_idx)
            c.font = body_font
            val = c.value
            low_col = col_name.lower()
            if isinstance(val, (int, float)) and "usd" in low_col or "budget" in low_col or "spent" in low_col or "variance" in low_col:
                if isinstance(val, (int, float)):
                    c.number_format = "$#,##0.00"
            elif isinstance(val, (int, float)) and ("pct" in low_col or "utilization" in low_col):
                c.number_format = "0.0"

    last_col = get_column_letter(max(1, len(headers)))
    ws.auto_filter.ref = f"A1:{last_col}{max(1, len(rows) + 1)}"
    ws.freeze_panes = "A2"

    for col_idx, col_name in enumerate(headers, start=1):
        max_len = len(_human_col(col_name))
        for r in rows[:200]:
            max_len = max(max_len, len(_format_cell(r.get(col_name))))
        ws.column_dimensions[get_column_letter(col_idx)].width = min(46, max(12, max_len + 4))


def _format_xlsx(bundle: ReportDataBundle) -> bytes:
    wb = openpyxl.Workbook()
    ws_summary = wb.active
    ws_summary.title = "Executive Summary"
    summary_rows = [{"metric": _human_col(k), "value": v} for k, v in bundle.summary_metrics.items()]
    if not summary_rows:
        summary_rows = [{"metric": "Report Title", "value": bundle.title}]
    ws_summary.append(["Report Title", bundle.title])
    ws_summary.append(["Subtitle", bundle.subtitle])
    ws_summary.append(["Generated At", bundle.generated_at])
    ws_summary.append(["Record Count", len(bundle.rows)])
    ws_summary.append([])
    start_row = ws_summary.max_row + 1
    ws_summary.append(["Metric", "Value"])
    for c_idx in (1, 2):
        cell = ws_summary.cell(row=start_row, column=c_idx)
        cell.fill = PatternFill(start_color="0F172A", end_color="0F172A", fill_type="solid")
        cell.font = Font(bold=True, color="FFFFFF")
    for item in summary_rows:
        ws_summary.append([item["metric"], item["value"]])
    ws_summary.column_dimensions["A"].width = 30
    ws_summary.column_dimensions["B"].width = 58

    ws_data = wb.create_sheet("Report Data")
    _style_xlsx_sheet(ws_data, bundle.columns, bundle.rows)

    if bundle.secondary_rows and bundle.secondary_columns:
        ws_sec = wb.create_sheet("Breakdown")
        _style_xlsx_sheet(ws_sec, bundle.secondary_columns, bundle.secondary_rows)

    if bundle.citations or bundle.policy_notes:
        ws_gov = wb.create_sheet("Governance & Sources")
        _style_xlsx_sheet(
            ws_gov,
            ["type", "detail"],
            [{"type": "Policy Note", "detail": n} for n in bundle.policy_notes]
            + [{"type": "Source Citation", "detail": s} for s in bundle.citations],
        )

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _format_docx(bundle: ReportDataBundle) -> bytes:
    doc = DocxDocument()
    for sec in doc.sections:
        sec.top_margin = Inches(0.75)
        sec.bottom_margin = Inches(0.75)
        sec.left_margin = Inches(0.75)
        sec.right_margin = Inches(0.75)

    doc.add_heading(bundle.title, level=0)
    sub = doc.add_paragraph(f"{bundle.subtitle} | Generated: {bundle.generated_at} | Synthetic Data")
    for run in sub.runs:
        run.font.size = Pt(10)

    if bundle.summary_metrics:
        doc.add_heading("Executive Summary", level=1)
        m_table = doc.add_table(rows=1, cols=2)
        m_table.style = "Table Grid"
        m_table.rows[0].cells[0].text = "Metric"
        m_table.rows[0].cells[1].text = "Value"
        for k, v in bundle.summary_metrics.items():
            row_cells = m_table.add_row().cells
            row_cells[0].text = _human_col(k)
            row_cells[1].text = _format_cell(v)

    doc.add_heading("Report Data", level=1)
    if not bundle.rows:
        doc.add_paragraph("No matching records found for the applied filters.")
    else:
        cols = bundle.columns[:7]
        tbl = doc.add_table(rows=1, cols=len(cols))
        tbl.style = "Table Grid"
        for idx, col in enumerate(cols):
            tbl.rows[0].cells[idx].text = _human_col(col)
        for record in bundle.rows[:100]:
            row_cells = tbl.add_row().cells
            for idx, col in enumerate(cols):
                row_cells[idx].text = _format_cell(record.get(col))

    if bundle.citations or bundle.policy_notes:
        doc.add_heading("Governance & Sources", level=1)
        for note in bundle.policy_notes:
            doc.add_paragraph(note, style="List Bullet")
        for src in bundle.citations:
            doc.add_paragraph(f"Source: {src}", style="List Bullet")

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _format_pptx(bundle: ReportDataBundle) -> bytes:
    prs = Presentation()
    prs.slide_width = PptInches(13.333)
    prs.slide_height = PptInches(7.5)
    blank = prs.slide_layouts[6]

    # Slide 1: Title Slide
    s1 = prs.slides.add_slide(blank)
    bg1 = s1.background.fill
    bg1.solid()
    bg1.fore_color.rgb = RGBColor(15, 23, 42)
    tb = s1.shapes.add_textbox(PptInches(0.9), PptInches(1.9), PptInches(11.5), PptInches(3.8))
    tf = tb.text_frame
    tf.word_wrap = True
    p = tf.paragraphs[0]
    p.text = bundle.title
    p.font.size = PptPt(38)
    p.font.bold = True
    p.font.color.rgb = RGBColor(248, 250, 252)

    p2 = tf.add_paragraph()
    p2.text = f"\n{bundle.subtitle}"
    p2.font.size = PptPt(20)
    p2.font.color.rgb = RGBColor(148, 163, 184)

    p3 = tf.add_paragraph()
    p3.text = f"\nGenerated: {bundle.generated_at}  |  Records: {len(bundle.rows)}  |  Synthetic Demonstration Data"
    p3.font.size = PptPt(14)
    p3.font.color.rgb = RGBColor(56, 189, 248)

    # Slide 2: Executive KPIs + Chart (when numeric group counts exist)
    s2 = prs.slides.add_slide(blank)
    hdr = s2.shapes.add_textbox(PptInches(0.6), PptInches(0.35), PptInches(12.0), PptInches(0.7))
    hdr.text_frame.paragraphs[0].text = f"Executive Summary — {bundle.title}"
    hdr.text_frame.paragraphs[0].font.size = PptPt(24)
    hdr.text_frame.paragraphs[0].font.bold = True

    summary_box = s2.shapes.add_textbox(PptInches(0.6), PptInches(1.15), PptInches(5.6), PptInches(5.6))
    stf = summary_box.text_frame
    stf.word_wrap = True
    for idx, (k, v) in enumerate(bundle.summary_metrics.items()):
        para = stf.paragraphs[0] if idx == 0 else stf.add_paragraph()
        para.text = f"• {_human_col(k)}: {_format_cell(v)}"
        para.font.size = PptPt(16)
        para.space_after = PptPt(8)

    # Render bar chart from secondary breakdown or first label+numeric column
    chart_labels: list[str] = []
    chart_vals: list[float] = []
    if bundle.secondary_rows and len(bundle.secondary_columns) >= 2:
        lcol, vcol = bundle.secondary_columns[0], bundle.secondary_columns[1]
        for row in bundle.secondary_rows[:8]:
            val = row.get(vcol)
            if isinstance(val, (int, float)):
                chart_labels.append(str(row.get(lcol, "-"))[:22])
                chart_vals.append(float(val))

    if chart_labels and chart_vals:
        cdata = CategoryChartData()
        cdata.categories = chart_labels
        cdata.add_series("Metric", chart_vals)
        s2.shapes.add_chart(
            XL_CHART_TYPE.COLUMN_CLUSTERED,
            PptInches(6.4),
            PptInches(1.25),
            PptInches(6.3),
            PptInches(5.4),
            cdata,
        )

    # Slide 3+: Paginated Data Table Slides
    cols = bundle.columns[:6]
    if not bundle.rows:
        s_empty = prs.slides.add_slide(blank)
        box = s_empty.shapes.add_textbox(PptInches(0.8), PptInches(1.5), PptInches(11.5), PptInches(2.0))
        box.text_frame.paragraphs[0].text = "No matching records found for the applied filters."
        box.text_frame.paragraphs[0].font.size = PptPt(22)
    else:
        chunk_size = 9
        for offset in range(0, min(len(bundle.rows), 36), chunk_size):
            batch = bundle.rows[offset : offset + chunk_size]
            slide = prs.slides.add_slide(blank)
            th = slide.shapes.add_textbox(PptInches(0.6), PptInches(0.3), PptInches(12.0), PptInches(0.6))
            th.text_frame.paragraphs[0].text = f"Detailed Records (Rows {offset + 1}–{offset + len(batch)})"
            th.text_frame.paragraphs[0].font.size = PptPt(22)
            th.text_frame.paragraphs[0].font.bold = True

            table_shape = slide.shapes.add_table(
                len(batch) + 1,
                len(cols),
                PptInches(0.55),
                PptInches(1.05),
                PptInches(12.2),
                PptInches(5.7),
            )
            tbl = table_shape.table
            for c_i, c_name in enumerate(cols):
                cell = tbl.cell(0, c_i)
                cell.text = _human_col(c_name)
                cell.fill.solid()
                cell.fill.fore_color.rgb = RGBColor(15, 23, 42)
                for p in cell.text_frame.paragraphs:
                    p.font.size = PptPt(12)
                    p.font.bold = True
                    p.font.color.rgb = RGBColor(255, 255, 255)
            for r_i, record in enumerate(batch, start=1):
                for c_i, c_name in enumerate(cols):
                    cell = tbl.cell(r_i, c_i)
                    cell.text = _format_cell(record.get(c_name))[:60]
                    for p in cell.text_frame.paragraphs:
                        p.font.size = PptPt(11)

    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


def _format_csv(bundle: ReportDataBundle) -> bytes:
    df = pd.DataFrame(bundle.rows, columns=bundle.columns)
    return df.to_csv(index=False).encode("utf-8")


def _format_json(bundle: ReportDataBundle) -> bytes:
    payload = {
        "title": bundle.title,
        "subtitle": bundle.subtitle,
        "report_type": bundle.report_type,
        "generated_at": bundle.generated_at,
        "filters_applied": bundle.filters_applied,
        "summary_metrics": bundle.summary_metrics,
        "record_count": len(bundle.rows),
        "columns": bundle.columns,
        "rows": bundle.rows,
        "secondary_title": bundle.secondary_title,
        "secondary_rows": bundle.secondary_rows,
        "policy_notes": bundle.policy_notes,
        "citations": bundle.citations,
        "is_synthetic": True,
    }
    return json.dumps(payload, indent=2).encode("utf-8")


def _md_escape(val: object) -> str:
    return _format_cell(val).replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def _format_markdown(bundle: ReportDataBundle) -> bytes:
    lines = [
        f"# {bundle.title}",
        "",
        f"> **{bundle.subtitle}**  ",
        f"> Generated: `{bundle.generated_at}` | Report Type: `{bundle.report_type}` | Records: `{len(bundle.rows)}` (`is_synthetic: true`)",
        "",
    ]
    if bundle.summary_metrics:
        lines.extend(["## Executive Summary", "", "| Metric | Value |", "|---|---|"])
        for k, v in bundle.summary_metrics.items():
            lines.append(f"| {_md_escape(_human_col(k))} | {_md_escape(v)} |")
        lines.append("")

    lines.extend(["## Detailed Records", ""])
    if not bundle.rows:
        lines.append("_No matching records found for the applied filters._")
    else:
        lines.append("| " + " | ".join(_md_escape(_human_col(c)) for c in bundle.columns) + " |")
        lines.append("|" + "|".join("---" for _ in bundle.columns) + "|")
        for r in bundle.rows:
            lines.append("| " + " | ".join(_md_escape(r.get(c)) for c in bundle.columns) + " |")
    lines.append("")

    if bundle.citations or bundle.policy_notes:
        lines.extend(["## Governance & Citations", ""])
        for n in bundle.policy_notes:
            lines.append(f"- {n}")
        for s in bundle.citations:
            lines.append(f"- `{s}`")
        lines.append("")

    return "\n".join(lines).encode("utf-8")


FORMATTERS = {
    "pdf": _format_pdf,
    "xlsx": _format_xlsx,
    "docx": _format_docx,
    "pptx": _format_pptx,
    "csv": _format_csv,
    "json": _format_json,
    "md": _format_markdown,
}


def format_report_bytes(bundle: ReportDataBundle, report_format: ReportFormat) -> bytes:
    """Format a validated ReportDataBundle into target binary or text artifact bytes."""
    formatter = FORMATTERS.get(report_format)
    if formatter is None:
        raise ReportFormatError(f"Unsupported report format '{report_format}'.")
    raw = formatter(bundle)
    validate_artifact_bytes(report_format, raw)
    return raw
