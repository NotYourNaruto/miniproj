from __future__ import annotations

import io
from datetime import date
from decimal import Decimal
from typing import Any

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from app.config import Settings


def _header(doc_title: str, settings: Settings, accent_hex: str = "#d97706") -> Table:
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "DocTitle", parent=styles["Heading1"], fontSize=17, textColor=colors.HexColor("#0f172a"), spaceAfter=2
    )
    sub_style = ParagraphStyle(
        "DocSub", parent=styles["Normal"], fontSize=8.5, textColor=colors.HexColor("#475569"), leading=12
    )
    company_lines = f"<b>{settings.company_name}</b><br/>{settings.company_address}"
    if settings.company_gstin:
        company_lines += f"<br/>GSTIN: {settings.company_gstin}"
    if settings.order_address:
        company_lines += f"<br/>Email: {settings.order_address}"

    tbl = Table(
        [[Paragraph(doc_title, title_style), Paragraph(company_lines, sub_style)]],
        colWidths=[84 * mm, 90 * mm],
    )
    tbl.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("ALIGN", (1, 0), (1, 0), "RIGHT"),
                ("LINEBELOW", (0, 0), (-1, 0), 1.5, colors.HexColor(accent_hex)),
                ("BOTTOMPADDING", (0, 0), (-1, 0), 8),
            ]
        )
    )
    return tbl


def generate_purchase_order_pdf_bytes(
    *,
    po_number: str,
    order_number: str,
    po_date: date,
    expected_arrival_date: date | None,
    payment_terms: str | None,
    supplier_name: str,
    supplier_email: str,
    supplier_city: str,
    items: list[dict[str, Any]],
    total_amount: Decimal,
    settings: Settings,
) -> bytes:
    """Render a fresh Purchase Order PDF in memory from the current DB record."""
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=18 * mm,
        rightMargin=18 * mm,
        topMargin=16 * mm,
        bottomMargin=16 * mm,
        title=f"Purchase Order {po_number}",
    )
    styles = getSampleStyleSheet()
    label_style = ParagraphStyle(
        "POLabel", parent=styles["Normal"], fontSize=9, textColor=colors.HexColor("#1e293b"), leading=13
    )
    story: list[Any] = [_header("PURCHASE ORDER", settings, accent_hex="#1d4ed8"), Spacer(1, 8 * mm)]

    sup_block = (
        f"<b>Supplier:</b><br/>{supplier_name}<br/>{supplier_email}<br/>City: {supplier_city}"
    )
    meta_block = (
        f"<b>PO #:</b> {po_number}<br/>"
        f"<b>Order Ref:</b> {order_number}<br/>"
        f"<b>PO Date:</b> {po_date.isoformat()}<br/>"
        f"<b>Expected Arrival:</b> {expected_arrival_date.isoformat() if expected_arrival_date else 'TBD'}<br/>"
        f"<b>Payment Terms:</b> {payment_terms or 'Standard'}"
    )
    info = Table([[Paragraph(sup_block, label_style), Paragraph(meta_block, label_style)]], colWidths=[87 * mm, 87 * mm])
    info.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#f8fafc")),
                ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#cbd5e1")),
                ("LEFTPADDING", (0, 0), (-1, -1), 8),
                ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                ("TOPPADDING", (0, 0), (-1, -1), 8),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
            ]
        )
    )
    story.append(info)
    story.append(Spacer(1, 7 * mm))

    rows: list[list[Any]] = [["Code", "Material", "Unit", "Order Qty", "Unit Cost (INR)", "Amount (INR)"]]
    for it in items:
        rows.append(
            [
                str(it["code"]),
                str(it["name"]),
                str(it["unit"]),
                str(it["purchase_qty"]),
                f"{Decimal(str(it['unit_cost'])):.2f}",
                f"{Decimal(str(it['line_total'])):.2f}",
            ]
        )

    tbl = Table(rows, colWidths=[26 * mm, 64 * mm, 14 * mm, 22 * mm, 24 * mm, 24 * mm], repeatRows=1)
    tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0f172a")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, -1), 8.5),
                ("ALIGN", (2, 0), (-1, -1), "RIGHT"),
                ("ALIGN", (2, 0), (2, -1), "CENTER"),
                ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#cbd5e1")),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f8fafc")]),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    story.append(tbl)
    story.append(Spacer(1, 5 * mm))

    totals = Table([["Total Purchase Value", f"INR {total_amount:.2f}"]], colWidths=[60 * mm, 38 * mm], hAlign="RIGHT")
    totals.setStyle(
        TableStyle(
            [
                ("FONTSIZE", (0, 0), (-1, -1), 10),
                ("FONTNAME", (0, 0), (-1, -1), "Helvetica-Bold"),
                ("ALIGN", (1, 0), (1, 0), "RIGHT"),
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#eff6ff")),
                ("LINEABOVE", (0, 0), (-1, 0), 1.0, colors.HexColor("#1d4ed8")),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    story.append(totals)
    doc.build(story)
    return buf.getvalue()


def generate_invoice_pdf_bytes(
    *,
    invoice_number: str,
    invoice_type: str,
    order_number: str,
    invoice_date: date,
    customer_name: str,
    customer_email: str,
    delivery_city: str | None,
    hsn_code: str,
    items: list[dict[str, Any]],
    subtotal: Decimal,
    gst_rate: Decimal,
    gst_amount: Decimal,
    total_amount: Decimal,
    advance_percent: Decimal,
    advance_amount: Decimal,
    balance_amount: Decimal,
    amount_due_now: Decimal,
    dispatched_date: date | None,
    settings: Settings,
) -> bytes:
    """Render a fresh Proforma Invoice or Tax Invoice PDF in memory from DB."""
    is_tax = invoice_type == "tax"
    title = "TAX INVOICE" if is_tax else "PROFORMA INVOICE"
    accent = "#047857" if is_tax else "#d97706"

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=18 * mm,
        rightMargin=18 * mm,
        topMargin=16 * mm,
        bottomMargin=16 * mm,
        title=f"{title} {invoice_number}",
    )
    styles = getSampleStyleSheet()
    label_style = ParagraphStyle(
        "InvLabel", parent=styles["Normal"], fontSize=9, textColor=colors.HexColor("#1e293b"), leading=13
    )
    note_style = ParagraphStyle(
        "InvNote", parent=styles["Normal"], fontSize=8.5, textColor=colors.HexColor("#475569"), leading=12
    )
    story: list[Any] = [_header(title, settings, accent_hex=accent), Spacer(1, 8 * mm)]

    cust_block = (
        f"<b>Bill To:</b><br/>{customer_name}<br/>{customer_email}<br/>"
        f"Delivery City: {delivery_city or 'TBD'}"
    )
    meta_lines = (
        f"<b>Invoice #:</b> {invoice_number}<br/>"
        f"<b>Order Ref:</b> {order_number}<br/>"
        f"<b>Date:</b> {invoice_date.isoformat()}<br/>"
        f"<b>HSN Code:</b> {hsn_code}"
    )
    if dispatched_date:
        meta_lines += f"<br/><b>Dispatched:</b> {dispatched_date.isoformat()}"

    info = Table([[Paragraph(cust_block, label_style), Paragraph(meta_lines, label_style)]], colWidths=[87 * mm, 87 * mm])
    info.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#f8fafc")),
                ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#cbd5e1")),
                ("LEFTPADDING", (0, 0), (-1, -1), 8),
                ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                ("TOPPADDING", (0, 0), (-1, -1), 8),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
            ]
        )
    )
    story.append(info)
    story.append(Spacer(1, 7 * mm))

    rows: list[list[Any]] = [["SKU", "Description", "HSN", "Qty", "Unit Price (INR)", "Amount (INR)"]]
    for it in items:
        rows.append(
            [
                str(it["product_sku"]),
                str(it["product_name"]),
                hsn_code,
                str(it["quantity"]),
                f"{Decimal(str(it['unit_price'])):.2f}",
                f"{Decimal(str(it['line_total'])):.2f}",
            ]
        )
    tbl = Table(rows, colWidths=[28 * mm, 64 * mm, 16 * mm, 16 * mm, 25 * mm, 25 * mm], repeatRows=1)
    tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0f172a")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, -1), 8.5),
                ("ALIGN", (2, 0), (-1, -1), "RIGHT"),
                ("ALIGN", (2, 0), (2, -1), "CENTER"),
                ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#cbd5e1")),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f8fafc")]),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    story.append(tbl)
    story.append(Spacer(1, 5 * mm))

    total_rows = [
        ["Subtotal", f"INR {subtotal:.2f}"],
        [f"GST @ {gst_rate:.2f}% (HSN {hsn_code})", f"INR {gst_amount:.2f}"],
        ["Grand Total", f"INR {total_amount:.2f}"],
        [f"Advance as per proforma ({advance_percent:.0f}%)", f"INR {advance_amount:.2f}"],
        ["Balance", f"INR {balance_amount:.2f}"],
        [
            "Balance Due" if is_tax else f"Advance Due Now ({advance_percent:.0f}%)",
            f"INR {amount_due_now:.2f}",
        ],
    ]
    totals = Table(total_rows, colWidths=[64 * mm, 36 * mm], hAlign="RIGHT")
    totals.setStyle(
        TableStyle(
            [
                ("FONTSIZE", (0, 0), (-1, -1), 9),
                ("ALIGN", (1, 0), (1, -1), "RIGHT"),
                ("LINEABOVE", (0, 2), (-1, 2), 0.8, colors.HexColor("#0f172a")),
                ("FONTNAME", (0, 2), (-1, 2), "Helvetica-Bold"),
                ("LINEABOVE", (0, 5), (-1, 5), 1.0, colors.HexColor(accent)),
                ("BACKGROUND", (0, 5), (-1, 5), colors.HexColor("#f0fdf4" if is_tax else "#fffbeb")),
                ("FONTNAME", (0, 5), (-1, 5), "Helvetica-Bold"),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    story.append(totals)
    story.append(Spacer(1, 7 * mm))

    footer_msg = (
        f"Tax Invoice issued on dispatch. Advance as per proforma: INR {advance_amount:.2f}. "
        f"Balance payable: INR {balance_amount:.2f}."
        if is_tax
        else f"Proforma invoice for {advance_percent:.0f}% advance (INR {advance_amount:.2f}) to confirm material allocation. "
        f"Remaining balance (INR {balance_amount:.2f}) payable on dispatch."
    )
    story.append(Paragraph(footer_msg, note_style))
    doc.build(story)
    return buf.getvalue()
