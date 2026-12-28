from __future__ import annotations

import io
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from app.config import BACKEND_DIR, Settings

QUOTATIONS_DIR = BACKEND_DIR / "data" / "quotations"


def _build_pdf_document(
    target: io.BytesIO | str,
    *,
    quotation_number: str,
    order_number: str,
    quotation_date: date,
    valid_until: date,
    customer_name: str,
    customer_email: str,
    delivery_city: str | None,
    hsn_code: str,
    items: list[dict[str, Any]],
    subtotal: Decimal,
    gst_rate: Decimal,
    gst_amount: Decimal,
    total_amount: Decimal,
    requested_due_date: date | None,
    quoted_delivery_date: date | None,
    delivery_date_note: str | None,
    terms: str,
    settings: Settings,
) -> None:
    doc = SimpleDocTemplate(
        target,
        pagesize=A4,
        leftMargin=18 * mm,
        rightMargin=18 * mm,
        topMargin=16 * mm,
        bottomMargin=16 * mm,
        title=f"Quotation {quotation_number}",
    )

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "QTNTitle",
        parent=styles["Heading1"],
        fontSize=18,
        textColor=colors.HexColor("#1B4332"),
        spaceAfter=2,
    )
    sub_style = ParagraphStyle(
        "QTNSub",
        parent=styles["Normal"],
        fontSize=9,
        textColor=colors.HexColor("#475569"),
        leading=13,
    )
    label_style = ParagraphStyle(
        "QTNLabel",
        parent=styles["Normal"],
        fontSize=9,
        textColor=colors.HexColor("#1e293b"),
        leading=13,
    )
    note_style = ParagraphStyle(
        "QTNNote",
        parent=styles["Normal"],
        fontSize=9,
        textColor=colors.HexColor("#92400e"),
        backColor=colors.HexColor("#fef3c7"),
        borderPadding=6,
        leading=13,
    )

    story: list[Any] = []

    company_lines = f"<b>{settings.company_name}</b><br/>{settings.company_address}"
    if settings.company_gstin:
        company_lines += f"<br/>GSTIN: {settings.company_gstin}"
    if settings.order_address:
        company_lines += f"<br/>Email: {settings.order_address}"

    header_table = Table(
        [
            [
                Paragraph("QUOTATION", title_style),
                Paragraph(company_lines, sub_style),
            ]
        ],
        colWidths=[80 * mm, 94 * mm],
    )
    header_table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("ALIGN", (1, 0), (1, 0), "RIGHT"),
                ("LINEBELOW", (0, 0), (-1, 0), 1.5, colors.HexColor("#B45309")),
                ("BOTTOMPADDING", (0, 0), (-1, 0), 8),
            ]
        )
    )
    story.append(header_table)
    story.append(Spacer(1, 8 * mm))

    cust_block = (
        f"<b>Bill / Deliver To:</b><br/>"
        f"{customer_name}<br/>"
        f"{customer_email}<br/>"
        f"Delivery City: {delivery_city or 'TBD'}"
    )
    meta_block = (
        f"<b>Quotation #:</b> {quotation_number}<br/>"
        f"<b>Order Ref:</b> {order_number}<br/>"
        f"<b>Quotation Date:</b> {quotation_date.isoformat()}<br/>"
        f"<b>Valid Until:</b> {valid_until.isoformat()}<br/>"
        f"<b>HSN Code:</b> {'Per item' if hsn_code == 'Multiple' else hsn_code}"
    )
    info_table = Table(
        [[Paragraph(cust_block, label_style), Paragraph(meta_block, label_style)]],
        colWidths=[87 * mm, 87 * mm],
    )
    info_table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F7F5F0")),
                ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#E5E0D5")),
                ("LEFTPADDING", (0, 0), (-1, -1), 8),
                ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                ("TOPPADDING", (0, 0), (-1, -1), 8),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
            ]
        )
    )
    story.append(info_table)
    story.append(Spacer(1, 6 * mm))

    del_text = f"<b>Quoted Delivery Date:</b> {quoted_delivery_date.isoformat() if quoted_delivery_date else 'To be confirmed'}"
    if requested_due_date:
        del_text += f" &nbsp;&nbsp;|&nbsp;&nbsp; <b>Requested Date:</b> {requested_due_date.isoformat()}"
    story.append(Paragraph(del_text, label_style))
    if delivery_date_note:
        story.append(Spacer(1, 2.5 * mm))
        story.append(Paragraph(f"<b>Delivery Note:</b> {delivery_date_note}", note_style))
    story.append(Spacer(1, 6 * mm))

    rows: list[list[Any]] = [
        ["Product", "HSN", "Qty", "Unit Price (INR)", "Amount (INR)"]
    ]
    for item in items:
        item_hsn = str(item.get("hsn_code") or hsn_code or "")
        rows.append(
            [
                str(item["product_name"]),
                item_hsn,
                str(item["quantity"]),
                f"{Decimal(str(item['unit_price'])):.2f}",
                f"{Decimal(str(item['line_total'])):.2f}",
            ]
        )

    item_table = Table(
        rows,
        colWidths=[88 * mm, 20 * mm, 16 * mm, 25 * mm, 25 * mm],
        repeatRows=1,
    )
    item_table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1B4332")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, -1), 8.5),
                ("ALIGN", (1, 0), (-1, -1), "RIGHT"),
                ("ALIGN", (1, 0), (1, -1), "CENTER"),
                ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#E5E0D5")),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F7F5F0")]),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                ("LEFTPADDING", (0, 0), (-1, -1), 5),
                ("RIGHTPADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )
    story.append(item_table)
    story.append(Spacer(1, 5 * mm))

    gst_label = f"GST @ {gst_rate:.2f}%"
    totals_table = Table(
        [
            ["Subtotal", f"INR {subtotal:.2f}"],
            [gst_label, f"INR {gst_amount:.2f}"],
            ["Grand Total", f"INR {total_amount:.2f}"],
        ],
        colWidths=[60 * mm, 35 * mm],
        hAlign="RIGHT",
    )
    totals_table.setStyle(
        TableStyle(
            [
                ("FONTSIZE", (0, 0), (-1, -1), 9.5),
                ("ALIGN", (0, 0), (0, -1), "LEFT"),
                ("ALIGN", (1, 0), (1, -1), "RIGHT"),
                ("LINEABOVE", (0, 2), (-1, 2), 1.0, colors.HexColor("#1B4332")),
                ("BACKGROUND", (0, 2), (-1, 2), colors.HexColor("#E8F0EB")),
                ("FONTNAME", (0, 2), (-1, 2), "Helvetica-Bold"),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    story.append(totals_table)
    story.append(Spacer(1, 8 * mm))

    story.append(Paragraph("<b>Terms &amp; Conditions</b>", label_style))
    story.append(Spacer(1, 1.5 * mm))
    story.append(Paragraph(terms, sub_style))
    story.append(Spacer(1, 5 * mm))
    story.append(
        Paragraph(
            f"To confirm this quotation before <b>{valid_until.isoformat()}</b>, reply to this email with "
            "<b>confirm</b> (or <b>ok</b> / <b>haan bhej do</b>). To decline, reply with <b>cancel</b> (or <b>no</b>).",
            sub_style,
        )
    )

    doc.build(story)


def generate_quotation_pdf_bytes(
    *,
    quotation_number: str,
    order_number: str,
    quotation_date: date,
    valid_until: date,
    customer_name: str,
    customer_email: str,
    delivery_city: str | None,
    hsn_code: str,
    items: list[dict[str, Any]],
    subtotal: Decimal,
    gst_rate: Decimal,
    gst_amount: Decimal,
    total_amount: Decimal,
    requested_due_date: date | None,
    quoted_delivery_date: date | None,
    delivery_date_note: str | None,
    terms: str,
    settings: Settings,
) -> bytes:
    """Render a fresh customer-facing quotation PDF directly in memory.

    SECURITY: Never includes supplier names, supplier costs, shortages, scores, or margins.
    """
    buf = io.BytesIO()
    _build_pdf_document(
        buf,
        quotation_number=quotation_number,
        order_number=order_number,
        quotation_date=quotation_date,
        valid_until=valid_until,
        customer_name=customer_name,
        customer_email=customer_email,
        delivery_city=delivery_city,
        hsn_code=hsn_code,
        items=items,
        subtotal=subtotal,
        gst_rate=gst_rate,
        gst_amount=gst_amount,
        total_amount=total_amount,
        requested_due_date=requested_due_date,
        quoted_delivery_date=quoted_delivery_date,
        delivery_date_note=delivery_date_note,
        terms=terms,
        settings=settings,
    )
    return buf.getvalue()


def generate_quotation_pdf(
    quotation_number: str,
    order_number: str,
    quotation_date: date,
    valid_until: date,
    customer_name: str,
    customer_email: str,
    delivery_city: str | None,
    hsn_code: str,
    items: list[dict[str, Any]],
    subtotal: Decimal,
    gst_rate: Decimal,
    gst_amount: Decimal,
    total_amount: Decimal,
    requested_due_date: date | None,
    quoted_delivery_date: date | None,
    delivery_date_note: str | None,
    terms: str,
    settings: Settings,
    output_path: Path | None = None,
) -> Path:
    """Write a freshly rendered customer-facing quotation PDF to disk."""
    base_dir = QUOTATIONS_DIR
    pdf_path = output_path or (base_dir / f"{quotation_number}.pdf")
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    pdf_bytes = generate_quotation_pdf_bytes(
        quotation_number=quotation_number,
        order_number=order_number,
        quotation_date=quotation_date,
        valid_until=valid_until,
        customer_name=customer_name,
        customer_email=customer_email,
        delivery_city=delivery_city,
        hsn_code=hsn_code,
        items=items,
        subtotal=subtotal,
        gst_rate=gst_rate,
        gst_amount=gst_amount,
        total_amount=total_amount,
        requested_due_date=requested_due_date,
        quoted_delivery_date=quoted_delivery_date,
        delivery_date_note=delivery_date_note,
        terms=terms,
        settings=settings,
    )
    pdf_path.write_bytes(pdf_bytes)
    return pdf_path
