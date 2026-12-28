from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.config import get_settings
from app.services.email_templates import (
    render_clarification_email,
    render_generic_email,
    render_order_received_email,
    render_quotation_email,
)

PREVIEW_DIR = BACKEND_DIR / "data" / "email_previews"


def main() -> None:
    settings = get_settings()
    PREVIEW_DIR.mkdir(parents=True, exist_ok=True)

    _p1, html_received = render_order_received_email(
        settings=settings,
        customer_name="Nashik Pizza Co.",
        order_number="ORD-2026-1011",
        delivery_city="Nashik",
        delivery_city_source="extracted",
        requested_due_date="2027-01-07",
        items=[{"sku": "BOX-PZA-E", "name": "E-Flute Food-Grade Pizza Box", "quantity": 500}],
    )
    (PREVIEW_DIR / "order_received.html").write_text(html_received, encoding="utf-8")

    _p2, html_clarify = render_clarification_email(
        settings=settings,
        customer_name="UrbanLoom Apparel",
        order_number="ORD-2026-1012",
        understood_rows=[
            ("Items", "3-ply boxes × 400 (ambiguous)"),
            ("Delivery City", "Gurugram"),
        ],
        missing_prompts=[
            "Please confirm which 3-ply box you meant: BOX-RSC-3P, BOX-MLR-E, or BOX-PZA-E.",
            "What is your required delivery date?",
        ],
        example_reply="BOX-MLR-E, by 2027-01-10",
    )
    (PREVIEW_DIR / "clarification.html").write_text(html_clarify, encoding="utf-8")

    _p3, html_quote = render_quotation_email(
        settings=settings,
        customer_name="OrbitCart Logistics",
        quotation_number="QTN-2026-1001",
        order_number="ORD-2026-1007",
        hsn_code=settings.quotation_hsn_code,
        items=[
            {
                "product_sku": "BOX-DW-5P",
                "product_name": "5-Ply Double-Wall Export Carton",
                "quantity": 5000,
                "unit_price": "98.00",
                "line_total": "490000.00",
            }
        ],
        subtotal=Decimal("490000.00"),
        gst_rate=Decimal("5.00"),
        gst_amount=Decimal("24500.00"),
        total_amount=Decimal("514500.00"),
        quoted_delivery_date="2027-01-11",
        requested_due_date="2027-01-10",
        delivery_date_note=(
            "The requested delivery date (2027-01-10) cannot be met. "
            "The earliest possible delivery date we can offer is 2027-01-11."
        ),
        valid_until="2027-01-04",
        terms=settings.quotation_terms,
    )
    (PREVIEW_DIR / "quotation.html").write_text(html_quote, encoding="utf-8")

    html_generic = render_generic_email(
        settings=settings,
        subject="Order Status Update",
        plain_text="Hello,\nThis is a sample generic notification rendered with the shared HTML template.\nThank you.",
    )
    (PREVIEW_DIR / "generic.html").write_text(html_generic, encoding="utf-8")

    for name in ("order_received.html", "clarification.html", "quotation.html", "generic.html"):
        print(f"Saved preview: {PREVIEW_DIR / name}")


if __name__ == "__main__":
    main()
