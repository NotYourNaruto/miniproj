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

from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.config import Settings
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
    Supplier,
    SupplierMaterial,
)
from app.seed import seed_database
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
from app.services.supplier_selection import run_supplier_selection


def make_settings() -> Settings:
    return Settings(
        database_url="sqlite:///:memory:",
        cors_origins=["*"],
        demo_mode=False,
        email_poll_enabled=False,
        email_poll_interval_seconds=15,
        imap_host="imap.gmail.com",
        imap_port=993,
        imap_user="",
        imap_password="",
        imap_timeout_seconds=15,
        imap_batch_size=20,
        smtp_host="smtp.gmail.com",
        smtp_port=587,
        smtp_user="sender@boxfactory.example",
        smtp_password="secret",
        order_address="hjiscrazy22+orders@gmail.com",
        gemini_api_key="",
        gemini_model="gemini-2.5-flash",
        timezone="Asia/Kolkata",
        max_clarification_replies=2,
        max_replies_per_sender_per_hour=5,
        quotation_gst_rate=Decimal("5.00"),
        quotation_validity_days=7,
        quotation_hsn_code="4819",
    )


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
    def setUp(self) -> None:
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
            seed_database(db)
        self.settings = make_settings()
        self.sent: list[dict] = []

    def tearDown(self) -> None:
        self.engine.dispose()
        self._pdf_patch.stop()
        self._tmpdir.cleanup()

    def _fake_send(self, settings, to_email, subject, body, *args, **kwargs):
        self.sent.append(
            {
                "to": to_email,
                "subject": subject,
                "body": body,
                "html_body": kwargs.get("html_body"),
                "attachments": kwargs.get("attachments"),
            }
        )

    def _accept_order(self, db, order_number: str) -> Order:
        order = db.scalars(select(Order).where(Order.order_number == order_number)).one()
        qtn = create_or_refresh_draft_quotation(db, order.id, settings=self.settings)
        qtn.status = "accepted"
        order.status = OrderStatus.ACCEPTED.value
        db.commit()
        return order

    def test_duplicate_execution_and_reservations_and_bookings(self):
        today = get_today_ist()
        with self.Session() as db:
            order = self._accept_order(db, "ORD-2026-1010")
            pza_inv = db.scalars(
                select(Inventory)
                .join(Product, Inventory.product_id == Product.id)
                .where(Product.sku == "BOX-PZA-E")
            ).one()
            reserved_before = pza_inv.quantity_reserved

            s1 = execute_order_fulfillment(db, order.id, settings=self.settings, reference_date=today)
            s2 = execute_order_fulfillment(db, order.id, settings=self.settings, reference_date=today)

            # Exactly 1 PR, 1 proforma invoice, zero duplicates!
            self.assertEqual(s1["production_request"]["pr_number"], s2["production_request"]["pr_number"])
            self.assertEqual(len(s2["invoices"]), 1)
            self.assertEqual(s2["invoices"][0]["invoice_type"], "proforma")
            self.assertEqual(s1["machine_bookings_count"], s2["machine_bookings_count"])
            self.assertGreater(s2["machine_bookings_count"], 0)
            self.assertEqual(len(db.scalars(select(ProductionRequest).where(ProductionRequest.order_id == order.id)).all()), 1)

            # Finished stock reserved (100 of 500 pizza boxes)
            db.refresh(pza_inv)
            self.assertEqual(pza_inv.quantity_reserved, reserved_before + Decimal("100.0000"))

            # Rule 1: Re-running feasibility excludes THIS order's own reservations & bookings!
            recheck = run_feasibility_check(db, order.id, reference_date=today)
            self.assertEqual(recheck.result, "CAN_PRODUCE")
            self.assertEqual(recheck.details_json["total_stock_used"], 100)

    def test_po_grouping_same_supplier_single_po(self):
        today = get_today_ist()
        with self.Session() as db:
            order = self._accept_order(db, "ORD-2026-1007")
            # Override RM-KL230 and RM-FM120 to BOTH use Vapi Board & Reels!
            vapi = db.scalars(select(Supplier).where(Supplier.name == "Vapi Board & Reels")).one()
            run_supplier_selection(
                db, order.id, overrides={"RM-KL230": vapi.id, "RM-FM120": vapi.id},
                settings=self.settings, reference_date=today,
            )
            summary = execute_order_fulfillment(db, order.id, settings=self.settings, reference_date=today)
            vapi_pos = [po for po in summary["purchase_orders"] if po["supplier_id"] == vapi.id]
            self.assertEqual(len(vapi_pos), 1)
            self.assertEqual(len(vapi_pos[0]["items_json"]), 2)
            # Rule 5: late override caused booked completion to miss quoted date -> warning!
            self.assertIsNotNone(summary["production_request"]["delivery_warning"])

            # Fresh PO PDF check
            _po, pdf_bytes = render_po_pdf_bytes(db, vapi_pos[0]["id"], settings=self.settings)
            pdf_text = extract_pdf_text(pdf_bytes)
            self.assertIn("Vapi Board & Reels", pdf_text)
            self.assertIn("RM-KL230", pdf_text)
            self.assertIn("RM-FM120", pdf_text)

    def test_invoices_use_accepted_quotation_snapshot_advance_balance_and_dispatch_block(self):
        today = get_today_ist()
        with self.Session() as db:
            order = self._accept_order(db, "ORD-2026-1007")
            qtn = db.scalars(select(Quotation).where(Quotation.order_id == order.id)).one()
            orig_total = qtn.total_amount

            # Rule 2: Change current DB product price AFTER acceptance!
            prod = db.scalars(select(Product).where(Product.sku == "BOX-DW-5P")).one()
            prod.unit_price = Decimal("999.00")
            db.commit()

            summary = execute_order_fulfillment(db, order.id, settings=self.settings, reference_date=today)
            pi = db.scalars(
                select(Invoice).where(Invoice.order_id == order.id, Invoice.invoice_type == "proforma")
            ).one()
            self.assertEqual(pi.total_amount, orig_total)
            self.assertEqual(pi.advance_amount + pi.balance_amount, pi.total_amount)
            self.assertEqual(pi.amount_due_now, pi.advance_amount)
            self.assertEqual(pi.hsn_code, "4819")
            # Tax invoice MUST NOT exist before dispatch
            self.assertIsNone(
                db.scalars(select(Invoice).where(Invoice.order_id == order.id, Invoice.invoice_type == "tax")).first()
            )

            # Rule 3: Dispatch MUST be blocked while short materials are not yet received!
            with self.assertRaises(ValueError) as ctx:
                dispatch_order_and_create_tax_invoice(db, order.id, settings=self.settings, reference_date=today)
            self.assertIn("insufficient stock/received material", str(ctx.exception).lower())

            # Mark ALL POs as material received -> adds stock to on_hand!
            for po_info in summary["purchase_orders"]:
                mark_po_material_received(db, po_info["id"])

            # Now dispatch succeeds, reduces on_hand & reserved, closes reservations, issues tax invoice!
            tax_inv = dispatch_order_and_create_tax_invoice(db, order.id, settings=self.settings, reference_date=today)
            self.assertEqual(tax_inv.invoice_type, "tax")
            self.assertEqual(tax_inv.total_amount, orig_total)
            self.assertEqual(tax_inv.advance_amount + tax_inv.balance_amount, orig_total)
            self.assertEqual(tax_inv.amount_due_now, tax_inv.balance_amount)
            self.assertEqual(db.get(Order, order.id).status, OrderStatus.SHIPPED.value)
            active_left = db.scalars(
                select(InventoryReservation).where(
                    InventoryReservation.order_id == order.id,
                    InventoryReservation.status == "active",
                )
            ).all()
            self.assertEqual(len(active_left), 0)

            # Fresh tax invoice PDF check
            _inv, pdf_bytes = render_invoice_pdf_bytes(db, tax_inv.id, settings=self.settings)
            pdf_text = extract_pdf_text(pdf_bytes)
            self.assertIn("TAX INVOICE", pdf_text)
            self.assertIn("4819", pdf_text)
            self.assertIn(f"{orig_total:.2f}", pdf_text)

            # Rule 4: Shipped order CANNOT be cancelled!
            with self.assertRaises(FulfillmentConflictError):
                cancel_order_and_release(db, order.id)

    def test_cancel_releases_reservations_bookings_and_flags_sent_pos(self):
        today = get_today_ist()
        with self.Session() as db:
            order = self._accept_order(db, "ORD-2026-1007")
            p_inv = db.scalars(
                select(Inventory)
                .join(Product, Inventory.product_id == Product.id)
                .where(Product.sku == "BOX-DW-5P")
            ).one()
            reserved_before = p_inv.quantity_reserved

            summary = execute_order_fulfillment(db, order.id, settings=self.settings, reference_date=today)
            db.refresh(p_inv)
            self.assertGreater(p_inv.quantity_reserved, reserved_before)
            self.assertGreater(summary["machine_bookings_count"], 0)

            # Simulate sending first PO (.example -> simulated!)
            po_id = summary["purchase_orders"][0]["id"]
            sent_po = approve_and_send_po(db, po_id, settings=self.settings)
            self.assertEqual(sent_po.status, "simulated")

            # Also approve proforma (.example -> simulated!)
            pi_id = summary["invoices"][0]["id"]
            sent_pi = approve_and_send_proforma(db, pi_id, settings=self.settings)
            self.assertEqual(sent_pi.status, "simulated")

            # Cancel order: releases reservations, deletes bookings, flags sent/simulated PO as cancellation_needed!
            res = cancel_order_and_release(db, order.id)
            self.assertEqual(res["order_status"], OrderStatus.CANCELLED.value)
            self.assertEqual(res["machine_bookings_count"], 0)
            self.assertEqual(len(res["flagged_pos"]), 1)
            self.assertEqual(db.get(PurchaseOrder, po_id).status, "cancellation_needed")
            for other_po in res["purchase_orders"]:
                if other_po["id"] != po_id:
                    self.assertEqual(other_po["status"], "cancelled")

            db.refresh(p_inv)
            self.assertEqual(p_inv.quantity_reserved, reserved_before)

            # Calling cancel twice is safe & releases 0 additional stock
            res2 = cancel_order_and_release(db, order.id)
            self.assertEqual(res2["released_reservations"], 0)
            db.refresh(p_inv)
            self.assertEqual(p_inv.quantity_reserved, reserved_before)

    def test_po_and_proforma_double_click_and_send_failure_retry(self):
        today = get_today_ist()
        with self.Session() as db:
            order = self._accept_order(db, "ORD-2026-1007")
            summary = execute_order_fulfillment(db, order.id, settings=self.settings, reference_date=today)
            po_id = summary["purchase_orders"][0]["id"]

            def fail_smtp(*_a, **_kw):
                raise RuntimeError("SMTP error secret")

            failed = approve_and_send_po(db, po_id, settings=self.settings, reply_fn=fail_smtp)
            self.assertEqual(failed.status, "send_failed")
            self.assertNotIn("secret", failed.send_error)

            sent = approve_and_send_po(db, po_id, settings=self.settings, reply_fn=self._fake_send)
            self.assertEqual(sent.status, "sent")
            self.assertEqual(len(self.sent), 1)
            self.assertEqual(self.sent[0]["attachments"][0][3], "pdf")

            with self.assertRaises(FulfillmentConflictError):
                approve_and_send_po(db, po_id, settings=self.settings, reply_fn=self._fake_send)
            self.assertEqual(len(self.sent), 1)

    def test_tax_invoice_approve_and_send_and_double_send_lock(self):
        today = get_today_ist()
        with self.Session() as db:
            order = self._accept_order(db, "ORD-2026-1009")
            execute_order_fulfillment(db, order.id, settings=self.settings, reference_date=today)
            tax_inv = dispatch_order_and_create_tax_invoice(
                db, order.id, settings=self.settings, reference_date=today
            )
            self.assertEqual(tax_inv.status, "issued")

            # Failure -> send_failed -> retry succeeds
            def fail_smtp(*_a, **_kw):
                raise RuntimeError("SMTP down secret")

            failed = approve_and_send_invoice(db, tax_inv.id, settings=self.settings, reply_fn=fail_smtp)
            self.assertEqual(failed.status, "send_failed")
            self.assertNotIn("secret", failed.send_error)

            sent = approve_and_send_invoice(db, tax_inv.id, settings=self.settings, reply_fn=self._fake_send)
            self.assertEqual(sent.status, "sent")
            self.assertEqual(len(self.sent), 1)
            plain = self.sent[0]["body"].lower()
            html = self.sent[0]["html_body"].lower()
            self.assertIn("advance as per proforma", plain)
            self.assertIn("advance as per proforma", html)
            self.assertNotIn("paid", plain)
            self.assertNotIn("advance received", plain)
            self.assertNotIn("advance received", html)
            pdf_text = extract_pdf_text(self.sent[0]["attachments"][0][1]).lower()
            self.assertIn("advance as per proforma", pdf_text)
            self.assertNotIn("advance received", pdf_text)

            # Double-send lock
            with self.assertRaises(FulfillmentConflictError):
                approve_and_send_invoice(db, tax_inv.id, settings=self.settings, reply_fn=self._fake_send)
            self.assertEqual(len(self.sent), 1)

            # .example guard -> simulated when using real send_threaded_reply
            tax_inv.status = "issued"
            db.commit()
            sim = approve_and_send_invoice(db, tax_inv.id, settings=self.settings)
            self.assertEqual(sim.status, "simulated")

    def test_stock_race_recalculates_pr_for_all_800_boxes_and_warns(self):
        today = get_today_ist()
        with self.Session() as db:
            # Create a second 800-box pizza order BEFORE either reserves the 100 finished boxes
            o1 = db.scalars(select(Order).where(Order.order_number == "ORD-2026-1010")).one()
            prod = db.scalars(select(Product).where(Product.sku == "BOX-PZA-E")).one()
            from app.models import OrderItem
            o2 = Order(
                order_number="ORD-RACE-800",
                customer_id=o1.customer_id,
                order_date=today,
                due_date=today + timedelta(days=10),
                delivery_city="Nashik",
                delivery_city_source="extracted",
                status=OrderStatus.RECEIVED.value,
                priority="normal",
                total_amount=prod.unit_price * Decimal(800),
                items=[
                    OrderItem(
                        product_id=prod.id,
                        quantity=800,
                        unit_price=prod.unit_price,
                        line_total=prod.unit_price * Decimal(800),
                    )
                ],
            )
            db.add(o2)
            db.commit()

            # Both run feasibility before either accepts -> BOTH see 100 finished stock!
            f1 = run_feasibility_check(db, o1.id, reference_date=today)
            f2 = run_feasibility_check(db, o2.id, reference_date=today)
            self.assertEqual(f1.details_json["total_stock_used"], 100)
            self.assertEqual(f2.details_json["total_stock_used"], 100)
            self.assertEqual(f2.details_json["total_to_produce"], 700)

            q1 = create_or_refresh_draft_quotation(db, o1.id, settings=self.settings, reference_date=today)
            q2 = create_or_refresh_draft_quotation(db, o2.id, settings=self.settings, reference_date=today)
            q1.status = "accepted"
            q2.status = "accepted"
            o1.status = OrderStatus.ACCEPTED.value
            o2.status = OrderStatus.ACCEPTED.value
            db.commit()

            # Order 1 accepts first -> takes the 100 finished boxes (PR = 400)
            s1 = execute_order_fulfillment(db, o1.id, settings=self.settings, reference_date=today)
            self.assertEqual(s1["production_request"]["items_json"][0]["stock_used"], 100)
            self.assertEqual(s1["production_request"]["items_json"][0]["qty_to_produce"], 400)

            # Order 2 accepts second -> 0 finished boxes left! PR MUST cover ALL 800 boxes + warn!
            s2 = execute_order_fulfillment(db, o2.id, settings=self.settings, reference_date=today)
            fg_res_2 = [r for r in s2["reservations"] if r["item_type"] == "product"]
            self.assertEqual(len(fg_res_2), 0)
            self.assertEqual(s2["production_request"]["items_json"][0]["stock_used"], 0)
            self.assertEqual(s2["production_request"]["items_json"][0]["qty_to_produce"], 800)
            self.assertIsNotNone(s2["production_request"]["delivery_warning"])
            self.assertIn("changed since quotation", s2["production_request"]["delivery_warning"].lower())


if __name__ == "__main__":
    unittest.main(verbosity=2)
