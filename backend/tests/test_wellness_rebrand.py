from __future__ import annotations

import base64
import re
import sys
import tempfile
import unittest
import zlib
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.database import Base
from app.models import (
    Customer,
    Inventory,
    Order,
    OrderMessage,
    OrderStatus,
    Product,
    PurchaseOrder,
    RawMaterial,
)
from app.services import quotation_pdf as quotation_pdf_mod
from app.services.email_client import ParsedEmail
from app.services.email_templates import (
    render_order_received_email,
    render_purchase_order_email,
    render_quotation_email,
)
from app.services.extractor import ExtractedOrderItem, ExtractedOrderPayload
from app.services.feasibility import get_today_ist, run_feasibility_check
from app.services.fulfillment import (
    execute_order_fulfillment,
    render_invoice_pdf_bytes,
    render_po_pdf_bytes,
)
from app.services.intake_pipeline import process_incoming_email
from app.services.product_matcher import match_order_items
from app.services.quotations import (
    create_or_refresh_draft_quotation,
    render_current_quotation_pdf_bytes,
)

from tests.fixtures import make_wellness_settings, seed_test_fixtures


def extract_pdf_text(pdf_bytes: bytes) -> str:
    chunks: list[str] = []
    for match in re.finditer(rb"stream[\r\n]+(.*?)endstream", pdf_bytes, flags=re.S):
        raw = match.group(1).strip()
        if raw.endswith(b"~>"):
            try:
                raw = base64.a85decode(raw, adobe=True)
            except Exception:
                pass
        try:
            raw = zlib.decompress(raw)
        except Exception:
            pass
        chunks.append(raw.decode("latin-1", errors="ignore"))
    return "\n".join(chunks)


class TestGreenLeafWellnessRebrand(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.pdf_patch = patch.object(quotation_pdf_mod, "QUOTATIONS_DIR", Path(self.tmpdir.name))
        self.pdf_patch.start()
        db_path = Path(self.tmpdir.name) / "test_gl.db"
        self.engine = create_engine(
            f"sqlite:///{db_path.as_posix()}",
            connect_args={"check_same_thread": False},
            future=True,
        )

        @event.listens_for(self.engine, "connect")
        def _fk(conn, _rec):
            cur = conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

        Base.metadata.create_all(bind=self.engine)
        self.Session = sessionmaker(bind=self.engine, autoflush=False, autocommit=False, future=True)
        self.db = self.Session()
        self.orders = seed_test_fixtures(self.db)
        self.settings = make_wellness_settings()
        self.today = get_today_ist("Asia/Kolkata")

    def tearDown(self) -> None:
        self.db.close()
        self.engine.dispose()
        self.pdf_patch.stop()
        self.tmpdir.cleanup()

    def test_hinglish_compound_matching_and_no_box_logic(self) -> None:
        matched = match_order_items(
            self.db,
            [
                {"product_description": "shampoo", "quantity": 200},
                {"product_description": "neem soap", "quantity": 100},
            ],
        )
        self.assertEqual(len(matched), 2)
        self.assertEqual(matched[0].product_sku, "GL-HS-200")
        self.assertEqual(matched[0].product_name, "Herbal Shampoo 200ml")
        self.assertEqual(matched[0].quantity, 200)
        self.assertEqual(matched[1].product_sku, "GL-NS-100")
        self.assertEqual(matched[1].product_name, "Neem Soap 100g")
        self.assertEqual(matched[1].quantity, 100)

        # Ambiguous term asks for clarification
        amb = match_order_items(self.db, [{"product_description": "herbal products", "quantity": 50}])
        self.assertEqual(amb[0].match_status, "ambiguous")

    def test_demo_stock_tiers_small_medium_big(self) -> None:
        # Small order -> FROM_STOCK
        small_chk = run_feasibility_check(self.db, self.orders["small"].id, reference_date=self.today)
        self.assertEqual(small_chk.result, "FROM_STOCK")

        # Medium order (200 shampoo + 100 neem soap, 10 din mein) -> CAN_PRODUCE on every weekday!
        for offset in range(7):
            ref_day = self.today + timedelta(days=offset)
            self.orders["medium"].due_date = ref_day + timedelta(days=10)
            self.db.commit()
            med_chk = run_feasibility_check(self.db, self.orders["medium"].id, reference_date=ref_day)
            self.assertEqual(med_chk.result, "CAN_PRODUCE", f"Failed on {ref_day.strftime('%A')}")

        # Big order (2000 Herbal Hair Oil) -> MATERIAL_SHORTAGE -> triggers POs!
        big_chk = run_feasibility_check(self.db, self.orders["big"].id, reference_date=self.today)
        self.assertEqual(big_chk.result, "MATERIAL_SHORTAGE")

    def test_per_product_hsn_plain_names_on_pdfs_and_emails(self) -> None:
        # Medium order has BOTH HSN 3305 (Shampoo) and HSN 3401 (Neem Soap)
        med = self.orders["medium"]
        run_feasibility_check(self.db, med.id, reference_date=self.today)
        qtn = create_or_refresh_draft_quotation(self.db, med.id, settings=self.settings, reference_date=self.today)
        self.assertEqual(qtn.hsn_code, "Multiple")

        _q, qtn_pdf = render_current_quotation_pdf_bytes(self.db, qtn.id, settings=self.settings)
        qtn_text = extract_pdf_text(qtn_pdf)
        self.assertIn("GreenLeaf Wellness", qtn_text)
        self.assertIn("Herbal Shampoo 200ml", qtn_text)
        self.assertIn("Neem Soap 100g", qtn_text)
        self.assertIn("3305", qtn_text)
        self.assertIn("3401", qtn_text)
        self.assertNotIn("GL-HS-200", qtn_text)
        self.assertNotIn("GL-NS-100", qtn_text)
        self.assertNotIn("4819", qtn_text)
        self.assertNotIn("Corrugated", qtn_text)

        # Big order -> PO PDF has plain material names (NO RM-COCO, NO HSN)
        big = self.orders["big"]
        run_feasibility_check(self.db, big.id, reference_date=self.today)
        execute_order_fulfillment(self.db, big.id, settings=self.settings, reference_date=self.today)
        po = self.db.scalars(select(PurchaseOrder).where(PurchaseOrder.order_id == big.id)).first()
        self.assertIsNotNone(po)
        _po, po_pdf = render_po_pdf_bytes(self.db, po.id, settings=self.settings)
        po_text = extract_pdf_text(po_pdf)
        self.assertNotIn("RM-", po_text)
        self.assertNotIn("HSN", po_text)

        # Emails use plain names (no SKU/code, no 4819, no box words)
        plain_rec, html_rec = render_order_received_email(
            settings=self.settings,
            customer_name="Buyer",
            order_number=med.order_number,
            delivery_city="Nashik",
            delivery_city_source="extracted",
            requested_due_date=med.due_date.isoformat(),
            items=[{"sku": "GL-HS-200", "name": "Herbal Shampoo 200ml", "quantity": 200}],
        )
        self.assertIn("Herbal Shampoo 200ml", plain_rec)
        self.assertNotIn("GL-HS-200", plain_rec)
        self.assertNotIn("GL-HS-200", html_rec)

        plain_po, html_po = render_purchase_order_email(
            settings=self.settings,
            supplier_name="Kerala Agro Oils",
            po_number=po.po_number,
            order_number=big.order_number,
            expected_arrival_date=None,
            payment_terms="Net 30",
            items=po.items_json,
            total_amount=po.total_amount,
        )
        self.assertNotIn("RM-", plain_po)
        self.assertNotIn("RM-", html_po)

        plain_qtn, html_qtn = render_quotation_email(
            settings=self.settings,
            customer_name="Buyer",
            quotation_number=qtn.quotation_number,
            order_number=med.order_number,
            hsn_code=qtn.hsn_code,
            items=qtn.items_json,
            subtotal=qtn.subtotal,
            gst_rate=qtn.gst_rate,
            gst_amount=qtn.gst_amount,
            total_amount=qtn.total_amount,
            quoted_delivery_date="2027-01-07",
            requested_due_date="2027-01-07",
            delivery_date_note=None,
            valid_until="2027-01-04",
            terms=self.settings.quotation_terms,
        )
        self.assertNotIn("GL-HS-200", plain_qtn)
        self.assertNotIn("GL-HS-200", html_qtn)
        self.assertNotIn("Corrugated", html_qtn)


if __name__ == "__main__":
    unittest.main()
