from __future__ import annotations

import base64
import re
import sys
import tempfile
import unittest
import zlib
from datetime import date, datetime, timedelta, timezone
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
from app.models import Customer, Order, OrderMessage, OrderStatus, Product, Quotation, Supplier
from app.seed import seed_database
from app.services import quotation_pdf as quotation_pdf_mod
from app.services.email_client import build_parsed_email_from_paste, send_threaded_reply
from app.services.feasibility import get_today_ist, run_feasibility_check
from app.services.intake_pipeline import process_incoming_email
from app.services.quotations import (
    QuotationConflictError,
    approve_and_send_quotation,
    classify_quotation_reply,
    create_or_refresh_draft_quotation,
    reject_quotation,
    render_current_quotation_pdf_bytes,
)


def extract_pdf_text(pdf_bytes: bytes) -> str:
    """Decode ReportLab ASCII85Decode+FlateDecode content streams using stdlib only."""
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
from app.services.supplier_selection import run_supplier_selection


def make_settings() -> Settings:
    return Settings(
        database_url="sqlite:///:memory:",
        cors_origins=["*"],
        demo_mode=True,
        email_poll_enabled=False,
        email_poll_interval_seconds=15,
        imap_host="imap.gmail.com",
        imap_port=993,
        imap_user="orders@boxfactory.example",
        imap_password="secret",
        imap_timeout_seconds=15,
        imap_batch_size=20,
        smtp_host="smtp.gmail.com",
        smtp_port=587,
        smtp_user="orders@boxfactory.example",
        smtp_password="secret",
        order_address="hjiscrazy22+orders@gmail.com",
        gemini_api_key="test-key",
        gemini_model="gemini-2.5-flash",
        timezone="Asia/Kolkata",
        max_clarification_replies=2,
        max_replies_per_sender_per_hour=5,
        quotation_gst_rate=Decimal("5.00"),
        quotation_validity_days=7,
        quotation_hsn_code="4819",
    )


class QuotationTests(unittest.TestCase):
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
        self.sent_emails: list[dict] = []

    def tearDown(self) -> None:
        self.engine.dispose()
        self._pdf_patch.stop()
        self._tmpdir.cleanup()

    def _fake_reply(
        self,
        settings,
        to_email,
        subject,
        body,
        in_reply_to=None,
        references=None,
        attachments=None,
        message_id_override=None,
        html_body=None,
    ):
        self.sent_emails.append(
            {
                "to": to_email,
                "subject": subject,
                "body": body,
                "html_body": html_body,
                "in_reply_to": in_reply_to,
                "references": references,
                "attachments": attachments,
                "message_id": message_id_override,
                "reply_to": settings.order_address,
            }
        )

    def test_gst_5_percent_decimal_totals_and_pdf_has_hsn_no_supplier_leak(self):
        with self.Session() as db:
            order = db.scalars(select(Order).where(Order.order_number == "ORD-2026-1010")).one()
            qtn = create_or_refresh_draft_quotation(db, order.id, settings=self.settings)

            # 500 BOX-PZA-E * 18.40 = 9200.00; GST 5% = 460.00; Total = 9660.00
            self.assertEqual(qtn.subtotal, Decimal("9200.00"))
            self.assertEqual(qtn.gst_rate, Decimal("5.00"))
            self.assertEqual(qtn.gst_amount, Decimal("460.00"))
            self.assertEqual(qtn.total_amount, Decimal("9660.00"))
            self.assertEqual(qtn.hsn_code, "4819")
            self.assertEqual(qtn.status, "draft")
            self.assertEqual(order.status, OrderStatus.AWAITING_APPROVAL.value)

            pdf_bytes = Path(qtn.pdf_path).read_bytes()
            self.assertTrue(pdf_bytes.startswith(b"%PDF"))
            # Confirm PDF was written inside temp dir, NEVER real backend/data/quotations
            self.assertTrue(str(qtn.pdf_path).startswith(self._tmpdir.name))
            pdf_text = extract_pdf_text(pdf_bytes)
            # Compare PDF customer, email, city, quantity, HSN, and total with database
            self.assertIn(order.customer.name, pdf_text)
            self.assertIn(order.customer.email, pdf_text)
            self.assertIn("Nashik", pdf_text)
            self.assertIn("500", pdf_text)
            self.assertIn("4819", pdf_text)
            self.assertIn("9660.00", pdf_text)
            # Never leak supplier names/costs/margins
            self.assertNotIn("Deccan Paper", pdf_text)
            self.assertNotIn("Vapi Board", pdf_text)
            self.assertNotIn("margin", pdf_text.lower())

    def test_preview_and_send_ignore_corrupted_disk_file(self):
        with self.Session() as db:
            order = db.scalars(select(Order).where(Order.order_number == "ORD-2026-1010")).one()
            qtn = create_or_refresh_draft_quotation(db, order.id, settings=self.settings)

            # Corrupt/replace the file on disk with a bogus wrong order's PDF bytes
            Path(qtn.pdf_path).write_bytes(b"%PDF-1.4 WRONG ORDER 100 boxes procurement@freshbite.example 1932.00")

            # Preview MUST render fresh PDF from DB, NOT the stale/wrong file on disk
            _q, preview_bytes = render_current_quotation_pdf_bytes(db, qtn.id, settings=self.settings)
            preview_text = extract_pdf_text(preview_bytes)
            self.assertIn("9660.00", preview_text)
            self.assertIn("500", preview_text)
            self.assertIn("Nashik", preview_text)
            self.assertNotIn("1932.00", preview_text)

            # Approve & Send MUST also attach fresh PDF from DB, NOT the wrong disk file
            approve_and_send_quotation(db, qtn.id, settings=self.settings, reply_fn=self._fake_reply)
            attached_bytes = self.sent_emails[0]["attachments"][0][1]
            attached_text = extract_pdf_text(attached_bytes)
            self.assertIn("9660.00", attached_text)
            self.assertIn("500", attached_text)
            self.assertIn("Nashik", attached_text)
            self.assertNotIn("1932.00", attached_text)

    def test_late_delivery_date_quoted_with_earliest_possible_date(self):
        today = get_today_ist()
        with self.Session() as db:
            order = db.scalars(select(Order).where(Order.order_number == "ORD-2026-1007")).one()
            order.due_date = today + timedelta(days=5)  # impossible even with fastest suppliers
            db.commit()
            check = run_feasibility_check(db, order.id, reference_date=today)
            rec = order.supplier_recommendations[0]
            self.assertFalse(rec.meets_due_date)

            qtn = create_or_refresh_draft_quotation(db, order.id, settings=self.settings, reference_date=today)
            self.assertEqual(qtn.quoted_delivery_date, rec.earliest_possible_delivery_date)
            self.assertIsNotNone(qtn.delivery_date_note)
            self.assertIn("cannot be met", qtn.delivery_date_note.lower())
            self.assertIn(rec.earliest_possible_delivery_date.isoformat(), qtn.delivery_date_note)

    def test_approve_twice_sends_once_and_double_click_rejected(self):
        with self.Session() as db:
            order = db.scalars(select(Order).where(Order.order_number == "ORD-2026-1009")).one()
            qtn = create_or_refresh_draft_quotation(db, order.id, settings=self.settings)

            sent = approve_and_send_quotation(
                db, qtn.id, settings=self.settings, reply_fn=self._fake_reply
            )
            self.assertEqual(sent.status, "sent")
            self.assertEqual(db.get(Order, order.id).status, OrderStatus.QUOTED.value)
            self.assertEqual(len(self.sent_emails), 1)
            self.assertEqual(self.sent_emails[0]["reply_to"], "hjiscrazy22+orders@gmail.com")
            self.assertEqual(self.sent_emails[0]["attachments"][0][0], f"{qtn.quotation_number}.pdf")
            self.assertEqual(self.sent_emails[0]["attachments"][0][3], "pdf")

            # Second approve MUST fail with QuotationConflictError and NOT send again
            with self.assertRaises(QuotationConflictError):
                approve_and_send_quotation(
                    db, qtn.id, settings=self.settings, reply_fn=self._fake_reply
                )
            self.assertEqual(len(self.sent_emails), 1)

    def test_send_failure_and_retry_succeeds(self):
        with self.Session() as db:
            order = db.scalars(select(Order).where(Order.order_number == "ORD-2026-1009")).one()
            qtn = create_or_refresh_draft_quotation(db, order.id, settings=self.settings)

            def fail_smtp(*_args, **_kwargs):
                raise RuntimeError("SMTP down secret")

            failed = approve_and_send_quotation(
                db, qtn.id, settings=self.settings, reply_fn=fail_smtp
            )
            self.assertEqual(failed.status, "send_failed")
            self.assertNotIn("secret", failed.send_error)
            self.assertEqual(db.get(Order, order.id).status, OrderStatus.AWAITING_APPROVAL.value)

            retried = approve_and_send_quotation(
                db, qtn.id, settings=self.settings, reply_fn=self._fake_reply
            )
            self.assertEqual(retried.status, "sent")
            self.assertEqual(db.get(Order, order.id).status, OrderStatus.QUOTED.value)
            self.assertEqual(len(self.sent_emails), 1)

    def test_owner_reject_draft_never_emails(self):
        with self.Session() as db:
            order = db.scalars(select(Order).where(Order.order_number == "ORD-2026-1009")).one()
            qtn = create_or_refresh_draft_quotation(db, order.id, settings=self.settings)
            rej = reject_quotation(db, qtn.id)
            self.assertEqual(rej.status, "rejected")
            self.assertEqual(db.get(Order, order.id).status, OrderStatus.REJECTED.value)
            self.assertEqual(len(self.sent_emails), 0)

    def test_draft_regenerated_when_supplier_override_changes(self):
        today = get_today_ist()
        with self.Session() as db:
            order = db.scalars(select(Order).where(Order.order_number == "ORD-2026-1007")).one()
            qtn = create_or_refresh_draft_quotation(db, order.id, settings=self.settings, reference_date=today)
            old_rec_id = qtn.supplier_recommendation_id
            old_delivery = qtn.quoted_delivery_date

            vapi = db.scalars(select(Supplier).where(Supplier.name == "Vapi Board & Reels")).one()
            new_rec = run_supplier_selection(
                db, order.id, overrides={"RM-KL230": vapi.id}, settings=self.settings, reference_date=today
            )
            db.refresh(qtn)
            self.assertEqual(qtn.supplier_recommendation_id, new_rec.id)
            self.assertNotEqual(qtn.supplier_recommendation_id, old_rec_id)
            self.assertNotEqual(qtn.quoted_delivery_date, old_delivery)
            self.assertIsNotNone(qtn.delivery_date_note)

    def test_strict_whole_reply_classifier(self):
        self.assertEqual(classify_quotation_reply("ok"), "accepted")
        self.assertEqual(classify_quotation_reply("confirm!"), "accepted")
        self.assertEqual(classify_quotation_reply("Haan bhej do"), "accepted")
        self.assertEqual(classify_quotation_reply("no"), "rejected")
        self.assertEqual(classify_quotation_reply("cancel"), "rejected")
        # Mixed / longer replies MUST be unclear -> needs_human_review
        self.assertEqual(classify_quotation_reply("no problem, confirm"), "unclear")
        self.assertEqual(classify_quotation_reply("ok but can you reduce price?"), "unclear")
        self.assertEqual(classify_quotation_reply("maybe next week"), "unclear")
        self.assertEqual(classify_quotation_reply("yes please confirm this order for tomorrow"), "unclear")

    def test_customer_reply_accept_reject_unclear_wrong_sender_and_expired(self):
        with self.Session() as db:
            def send_order_quote(order_num: str):
                o = db.scalars(select(Order).where(Order.order_number == order_num)).one()
                q = create_or_refresh_draft_quotation(db, o.id, settings=self.settings)
                return approve_and_send_quotation(db, q.id, settings=self.settings, reply_fn=self._fake_reply)

            # 1. Accept ("haan bhej do")
            q1 = send_order_quote("ORD-2026-1009")
            r1 = build_parsed_email_from_paste(
                sender_email=q1.order.customer.email,
                subject=f"Re: {q1.quotation_number}",
                body="Haan bhej do\n\nOn Mon, Box AI wrote:\n> old text",
                own_addresses=self.settings.own_addresses,
                in_reply_to=q1.sent_message_id,
                message_id="<acc-1@test>",
            )
            m1, _ = process_incoming_email(db, r1, self.settings, reply_fn=self._fake_reply)
            self.assertEqual(m1.status, "quotation_accepted")
            self.assertEqual(db.get(Quotation, q1.id).status, "accepted")
            self.assertEqual(db.get(Order, q1.order_id).status, OrderStatus.ACCEPTED.value)

            # 2. Reject ("cancel")
            q2 = send_order_quote("ORD-2026-1010")
            r2 = build_parsed_email_from_paste(
                sender_email=q2.order.customer.email,
                subject=f"Re: {q2.quotation_number}",
                body="cancel",
                own_addresses=self.settings.own_addresses,
                in_reply_to=q2.sent_message_id,
                message_id="<rej-1@test>",
            )
            m2, _ = process_incoming_email(db, r2, self.settings, reply_fn=self._fake_reply)
            self.assertEqual(m2.status, "quotation_rejected")
            self.assertEqual(db.get(Quotation, q2.id).status, "rejected")
            self.assertEqual(db.get(Order, q2.order_id).status, OrderStatus.REJECTED.value)

            # 3. Wrong sender + unclear + expired on ORD-2026-1007
            q3 = send_order_quote("ORD-2026-1007")
            r_wrong = build_parsed_email_from_paste(
                sender_email="attacker@othercorp.example",
                subject=f"Re: {q3.quotation_number}",
                body="confirm",
                own_addresses=self.settings.own_addresses,
                in_reply_to=q3.sent_message_id,
                message_id="<wrong-1@test>",
            )
            m_wrong, _ = process_incoming_email(db, r_wrong, self.settings, reply_fn=self._fake_reply)
            self.assertEqual(m_wrong.status, "needs_human_review")
            self.assertIn("wrong_sender_quotation_reply", m_wrong.flags)
            self.assertEqual(db.get(Quotation, q3.id).status, "sent")
            self.assertEqual(db.get(Order, q3.order_id).status, OrderStatus.QUOTED.value)

            # Unclear ("no problem, confirm")
            r_unclear = build_parsed_email_from_paste(
                sender_email=q3.order.customer.email,
                subject=f"Re: {q3.quotation_number}",
                body="no problem, confirm",
                own_addresses=self.settings.own_addresses,
                in_reply_to=q3.sent_message_id,
                message_id="<unc-1@test>",
            )
            m_unclear, _ = process_incoming_email(db, r_unclear, self.settings, reply_fn=self._fake_reply)
            self.assertEqual(m_unclear.status, "needs_human_review")
            self.assertIn("unclear_quotation_reply", m_unclear.flags)
            self.assertEqual(db.get(Quotation, q3.id).status, "needs_human_review")
            self.assertEqual(db.get(Order, q3.order_id).status, OrderStatus.QUOTED.value)

            # Expired reply (received after valid_until)
            q3.status = "sent"
            db.commit()
            late_dt = datetime.combine(
                q3.valid_until + timedelta(days=2),
                datetime.min.time(),
                tzinfo=timezone.utc,
            )
            r_exp = build_parsed_email_from_paste(
                sender_email=q3.order.customer.email,
                subject=f"Re: {q3.quotation_number}",
                body="confirm",
                own_addresses=self.settings.own_addresses,
                in_reply_to=q3.sent_message_id,
                received_at=late_dt,
                message_id="<exp-1@test>",
            )
            m_exp, _ = process_incoming_email(db, r_exp, self.settings, reply_fn=self._fake_reply)
            self.assertEqual(m_exp.status, "needs_human_review")
            self.assertIn("quotation_expired", m_exp.flags)
            self.assertEqual(db.get(Quotation, q3.id).status, "needs_human_review")
            self.assertEqual(db.get(Order, q3.order_id).status, OrderStatus.QUOTED.value)

    def test_example_domain_blocked_in_real_smtp(self):
        with self.assertRaises(RuntimeError) as ctx:
            send_threaded_reply(
                self.settings,
                to_email="buyer@company.example",
                subject="Test",
                body="Should never send",
            )
        self.assertIn(".example", str(ctx.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)
