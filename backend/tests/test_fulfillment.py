from __future__ import annotations

import base64
import re
import sys
import tempfile
import unittest
import zlib
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.database import Base
from app.models import (
    Inventory,
    InventoryReservation,
    Invoice,
    MachineBooking,
    Order,
    OrderStatus,
    Product,
    ProductionRequest,
    PurchaseOrder,
    Quotation,
    RawMaterial,
)
from app.services import quotation_pdf as quotation_pdf_mod
from app.services.feasibility import get_today_ist, run_feasibility_check
from app.services.fulfillment import (
    FulfillmentConflictError,
    approve_and_send_invoice,
    approve_and_send_po,
    approve_and_send_proforma,
    cancel_order_and_release,
    dispatch_order_and_create_tax_invoice,
    execute_order_fulfillment,
    mark_po_material_received,
    render_invoice_pdf_bytes,
    render_po_pdf_bytes,
)
from app.services.quotations import create_or_refresh_draft_quotation
from tests.fixtures import make_wellness_settings, seed_test_fixtures


def extract_pdf_text(pdf_bytes: bytes) -> str:
    chunks: list[str] = []
    for match in re.finditer(rb"stream[\r\n]+(.*?)endstream", pdf_bytes, flags=re.S):
        raw = match.group(1)
        data = raw
        if b"~>" in data:
            try:
                data = base64.a85decode(data, adobe=True)
            except ValueError:
                pass
        try:
            decoded = zlib.decompress(data)
        except zlib.error:
            decoded = raw
        chunks.append(decoded.decode("latin-1", errors="ignore"))
    return "\n".join(chunks)


class FulfillmentTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._pdf_patch = patch.object(quotation_pdf_mod, "QUOTATIONS_DIR", Path(self._tmpdir.name))
        self._pdf_patch.start()
        self.engine = create_engine("sqlite:///:memory:", future=True)

        @event.listens_for(self.engine, "connect")
        def _fk(dbapi_conn, _rec):
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

        Base.metadata.create_all(bind=self.engine)
        self.Session = sessionmaker(bind=self.engine, future=True)
        with self.Session() as db:
            seed_test_fixtures(db)
        self.settings = make_wellness_settings()
        self.sent: list[dict] = []

    def tearDown(self):
        self.engine.dispose()
        self._pdf_patch.stop()
        self._tmpdir.cleanup()

    def _fake_reply(self, settings, to_email, subject, body, *args, **kwargs):
        self.sent.append({"to": to_email, "subject": subject, "body": body, "html_body": kwargs.get("html_body"), "attachments": kwargs.get("attachments")})

    def test_duplicate_execution_and_reservations_and_bookings(self):
        today = get_today_ist()
        with self.Session() as db:
            order = db.scalars(select(Order).where(Order.order_number == "ORD-TEST-MED")).one()
            run_feasibility_check(db, order.id, reference_date=today)
            qtn = create_or_refresh_draft_quotation(db, order.id, settings=self.settings, reference_date=today)
            qtn.status = "accepted"
            order.status = OrderStatus.ACCEPTED.value
            db.commit()

            execute_order_fulfillment(db, order.id, settings=self.settings, reference_date=today)
            res_cnt = len(db.scalars(select(InventoryReservation).where(InventoryReservation.order_id == order.id)).all())
            bk_cnt = len(db.scalars(select(MachineBooking).where(MachineBooking.order_id == order.id)).all())
            inv_cnt = len(db.scalars(select(Invoice).where(Invoice.order_id == order.id)).all())
            pr_cnt = len(db.scalars(select(ProductionRequest).where(ProductionRequest.order_id == order.id)).all())

            # Run twice -> zero duplicates!
            execute_order_fulfillment(db, order.id, settings=self.settings, reference_date=today)
            self.assertEqual(len(db.scalars(select(InventoryReservation).where(InventoryReservation.order_id == order.id)).all()), res_cnt)
            self.assertEqual(len(db.scalars(select(MachineBooking).where(MachineBooking.order_id == order.id)).all()), bk_cnt)
            self.assertEqual(len(db.scalars(select(Invoice).where(Invoice.order_id == order.id)).all()), inv_cnt)
            self.assertEqual(len(db.scalars(select(ProductionRequest).where(ProductionRequest.order_id == order.id)).all()), pr_cnt)

    def test_po_grouping_same_supplier_single_po(self):
        today = get_today_ist()
        with self.Session() as db:
            order = db.scalars(select(Order).where(Order.order_number == "ORD-TEST-BIG")).one()
            run_feasibility_check(db, order.id, reference_date=today)
            order.status = OrderStatus.ACCEPTED.value
            db.commit()
            execute_order_fulfillment(db, order.id, settings=self.settings, reference_date=today)
            pos = db.scalars(select(PurchaseOrder).where(PurchaseOrder.order_id == order.id)).all()
            self.assertGreaterEqual(len(pos), 1)
            supplier_ids = [po.supplier_id for po in pos]
            self.assertEqual(len(supplier_ids), len(set(supplier_ids)))

    def test_invoices_use_accepted_quotation_snapshot_advance_balance_and_dispatch_block(self):
        today = get_today_ist()
        with self.Session() as db:
            order = db.scalars(select(Order).where(Order.order_number == "ORD-TEST-BIG")).one()
            run_feasibility_check(db, order.id, reference_date=today)
            qtn = create_or_refresh_draft_quotation(db, order.id, settings=self.settings, reference_date=today)
            orig_total = qtn.total_amount
            qtn.status = "accepted"
            order.status = OrderStatus.ACCEPTED.value
            # Change catalog price AFTER acceptance -> invoice MUST still use snapshot!
            prod = db.scalars(select(Product).where(Product.sku == "GL-HO-200")).one()
            prod.unit_price = Decimal("999.00")
            db.commit()

            execute_order_fulfillment(db, order.id, settings=self.settings, reference_date=today)
            pi = db.scalars(select(Invoice).where(Invoice.order_id == order.id, Invoice.invoice_type == "proforma")).one()
            self.assertEqual(pi.total_amount, orig_total)
            self.assertEqual(pi.advance_amount + pi.balance_amount, pi.total_amount)

            # Dispatch blocked while material short
            with self.assertRaises(ValueError):
                dispatch_order_and_create_tax_invoice(db, order.id, settings=self.settings, reference_date=today)

            # Mark POs received -> dispatch succeeds!
            for po in db.scalars(select(PurchaseOrder).where(PurchaseOrder.order_id == order.id)).all():
                mark_po_material_received(db, po.id)
            tax = dispatch_order_and_create_tax_invoice(db, order.id, settings=self.settings, reference_date=today)
            self.assertEqual(tax.total_amount, orig_total)
            self.assertEqual(tax.amount_due_now, tax.balance_amount)
            _inv, pdf_bytes = render_invoice_pdf_bytes(db, tax.id, settings=self.settings)
            pdf_text = extract_pdf_text(pdf_bytes)
            self.assertIn("3305", pdf_text)
            self.assertNotIn("GL-HO-200", pdf_text)
            self.assertIn("Advance as per proforma", pdf_text)

    def test_po_and_proforma_double_click_and_send_failure_retry(self):
        today = get_today_ist()
        with self.Session() as db:
            order = db.scalars(select(Order).where(Order.order_number == "ORD-TEST-BIG")).one()
            run_feasibility_check(db, order.id, reference_date=today)
            order.status = OrderStatus.ACCEPTED.value
            db.commit()
            execute_order_fulfillment(db, order.id, settings=self.settings, reference_date=today)
            po = db.scalars(select(PurchaseOrder).where(PurchaseOrder.order_id == order.id)).first()
            pi = db.scalars(select(Invoice).where(Invoice.order_id == order.id, Invoice.invoice_type == "proforma")).one()

            def boom(*_a, **_k):
                raise RuntimeError("SMTP down")

            self.assertEqual(approve_and_send_po(db, po.id, settings=self.settings, reply_fn=boom).status, "send_failed")
            self.assertEqual(approve_and_send_po(db, po.id, settings=self.settings, reply_fn=self._fake_reply).status, "sent")
            with self.assertRaises(FulfillmentConflictError):
                approve_and_send_po(db, po.id, settings=self.settings, reply_fn=self._fake_reply)

            self.assertEqual(approve_and_send_proforma(db, pi.id, settings=self.settings, reply_fn=self._fake_reply).status, "sent")
            with self.assertRaises(FulfillmentConflictError):
                approve_and_send_proforma(db, pi.id, settings=self.settings, reply_fn=self._fake_reply)

    def test_cancel_releases_reservations_bookings_and_flags_sent_pos(self):
        today = get_today_ist()
        with self.Session() as db:
            order = db.scalars(select(Order).where(Order.order_number == "ORD-TEST-BIG")).one()
            run_feasibility_check(db, order.id, reference_date=today)
            order.status = OrderStatus.ACCEPTED.value
            db.commit()
            execute_order_fulfillment(db, order.id, settings=self.settings, reference_date=today)
            po = db.scalars(select(PurchaseOrder).where(PurchaseOrder.order_id == order.id)).first()
            approve_and_send_po(db, po.id, settings=self.settings, reply_fn=self._fake_reply)

            res = cancel_order_and_release(db, order.id)
            self.assertIn(po.po_number, res["flagged_pos"])
            self.assertEqual(db.get(PurchaseOrder, po.id).status, "cancellation_needed")
            self.assertEqual(len(db.scalars(select(MachineBooking).where(MachineBooking.order_id == order.id)).all()), 0)

    def test_tax_invoice_approve_and_send_and_double_send_lock(self):
        today = get_today_ist()
        with self.Session() as db:
            order = db.scalars(select(Order).where(Order.order_number == "ORD-TEST-SMALL")).one()
            run_feasibility_check(db, order.id, reference_date=today)
            qtn = create_or_refresh_draft_quotation(db, order.id, settings=self.settings, reference_date=today)
            qtn.status = "accepted"
            order.status = OrderStatus.ACCEPTED.value
            db.commit()
            execute_order_fulfillment(db, order.id, settings=self.settings, reference_date=today)
            tax = dispatch_order_and_create_tax_invoice(db, order.id, settings=self.settings, reference_date=today)
            self.assertEqual(tax.status, "issued")
            sent_tax = approve_and_send_invoice(db, tax.id, settings=self.settings, reply_fn=self._fake_reply)
            self.assertEqual(sent_tax.status, "sent")
            self.assertIn("advance as per proforma", self.sent[0]["body"].lower())
            with self.assertRaises(FulfillmentConflictError):
                approve_and_send_invoice(db, tax.id, settings=self.settings, reply_fn=self._fake_reply)

    def test_stock_race_recalculates_pr_for_full_qty(self):
        today = get_today_ist()
        with self.Session() as db:
            order = db.scalars(select(Order).where(Order.order_number == "ORD-TEST-MED")).one()
            run_feasibility_check(db, order.id, reference_date=today)
            qtn = create_or_refresh_draft_quotation(db, order.id, settings=self.settings, reference_date=today)
            qtn.status = "accepted"
            order.status = OrderStatus.ACCEPTED.value
            # Another order took all finished Herbal Shampoo 200ml stock BEFORE fulfillment ran!
            hs = db.scalars(select(Product).where(Product.sku == "GL-HS-200")).one()
            inv = db.scalars(select(Inventory).where(Inventory.product_id == hs.id)).one()
            inv.quantity_on_hand = Decimal("0.0000")
            db.commit()

            execute_order_fulfillment(db, order.id, settings=self.settings, reference_date=today)
            pr = db.scalars(select(ProductionRequest).where(ProductionRequest.order_id == order.id)).one()
            hs_line = next(it for it in pr.items_json if it["product_sku"] == "GL-HS-200")
            self.assertEqual(hs_line["qty_to_produce"], 200)
            self.assertIsNotNone(pr.delivery_warning)


if __name__ == "__main__":
    unittest.main(verbosity=2)
