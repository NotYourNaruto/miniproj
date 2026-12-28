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

from app.database import Base
from app.models import Order, OrderStatus, Product, Quotation, Supplier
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
from app.services.supplier_selection import run_supplier_selection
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
            seed_test_fixtures(db)
        self.settings = make_wellness_settings(demo_mode=True)
        self.sent_emails: list[dict] = []

    def tearDown(self) -> None:
        self.engine.dispose()
        self._pdf_patch.stop()
        self._tmpdir.cleanup()

    def _fake_reply(self, settings, to_email, subject, body, in_reply_to=None, references=None, **kwargs):
        self.sent_emails.append({"to": to_email, "subject": subject, "body": body, "attachments": kwargs.get("attachments")})

    def test_gst_5_percent_decimal_totals_and_pdf_has_hsn_no_supplier_leak(self):
        with self.Session() as db:
            order = db.scalars(select(Order).where(Order.order_number == "ORD-TEST-MED")).one()
            run_feasibility_check(db, order.id)
            qtn = create_or_refresh_draft_quotation(db, order.id, settings=self.settings)

            expected_sub = (Decimal("160.00") * 200) + (Decimal("48.00") * 100)
            expected_gst = (expected_sub * Decimal("5.00") / Decimal("100")).quantize(Decimal("0.01"))
            expected_tot = expected_sub + expected_gst
            self.assertEqual(qtn.subtotal, expected_sub)
            self.assertEqual(qtn.gst_amount, expected_gst)
            self.assertEqual(qtn.total_amount, expected_tot)
            self.assertEqual(qtn.hsn_code, "Multiple")
            self.assertEqual(db.get(Order, order.id).status, OrderStatus.AWAITING_APPROVAL.value)

            pdf_bytes = Path(qtn.pdf_path).read_bytes()
            pdf_text = extract_pdf_text(pdf_bytes)
            self.assertIn("3305", pdf_text)
            self.assertIn("3401", pdf_text)
            self.assertIn("GreenLeaf Wellness", pdf_text)
            self.assertNotIn("GL-HS-200", pdf_text)
            self.assertNotIn("Economy Herbs", pdf_text)
            self.assertNotIn("Kerala Agro", pdf_text)

    def test_late_delivery_date_quoted_with_earliest_possible_date(self):
        today = get_today_ist()
        with self.Session() as db:
            order = db.scalars(select(Order).where(Order.order_number == "ORD-TEST-BIG")).one()
            order.due_date = today + timedelta(days=3)
            db.commit()
            run_feasibility_check(db, order.id, reference_date=today)
            qtn = create_or_refresh_draft_quotation(db, order.id, settings=self.settings, reference_date=today)
            self.assertIsNotNone(qtn.quoted_delivery_date)
            self.assertGreater(qtn.quoted_delivery_date, order.due_date)
            self.assertIsNotNone(qtn.delivery_date_note)

    def test_approve_twice_sends_once_and_double_click_rejected(self):
        with self.Session() as db:
            order = db.scalars(select(Order).where(Order.order_number == "ORD-TEST-SMALL")).one()
            qtn = create_or_refresh_draft_quotation(db, order.id, settings=self.settings)
            sent = approve_and_send_quotation(db, qtn.id, settings=self.settings, reply_fn=self._fake_reply)
            self.assertEqual(sent.status, "sent")
            self.assertEqual(len(self.sent_emails), 1)
            with self.assertRaises(QuotationConflictError):
                approve_and_send_quotation(db, qtn.id, settings=self.settings, reply_fn=self._fake_reply)
            self.assertEqual(len(self.sent_emails), 1)

    def test_send_failure_and_retry_succeeds(self):
        with self.Session() as db:
            order = db.scalars(select(Order).where(Order.order_number == "ORD-TEST-SMALL")).one()
            qtn = create_or_refresh_draft_quotation(db, order.id, settings=self.settings)

            def boom(*_args, **_kwargs):
                raise RuntimeError("SMTP down")

            failed = approve_and_send_quotation(db, qtn.id, settings=self.settings, reply_fn=boom)
            self.assertEqual(failed.status, "send_failed")
            retried = approve_and_send_quotation(db, qtn.id, settings=self.settings, reply_fn=self._fake_reply)
            self.assertEqual(retried.status, "sent")

    def test_owner_reject_draft_never_emails(self):
        with self.Session() as db:
            order = db.scalars(select(Order).where(Order.order_number == "ORD-TEST-SMALL")).one()
            qtn = create_or_refresh_draft_quotation(db, order.id, settings=self.settings)
            rej = reject_quotation(db, qtn.id)
            self.assertEqual(rej.status, "rejected")
            self.assertEqual(db.get(Order, order.id).status, OrderStatus.REJECTED.value)
            self.assertEqual(len(self.sent_emails), 0)

    def test_draft_regenerated_when_supplier_override_changes(self):
        today = get_today_ist()
        with self.Session() as db:
            order = db.scalars(select(Order).where(Order.order_number == "ORD-TEST-BIG")).one()
            run_feasibility_check(db, order.id, reference_date=today)
            q1 = create_or_refresh_draft_quotation(db, order.id, settings=self.settings, reference_date=today)
            econ = db.scalars(select(Supplier).where(Supplier.name == "Economy Herbs Supply")).one()
            run_supplier_selection(db, order.id, overrides={"RM-COCO": econ.id}, reference_date=today)
            db.refresh(q1)
            self.assertGreater(q1.quoted_delivery_date, order.due_date)

    def test_preview_and_send_ignore_corrupted_disk_file(self):
        with self.Session() as db:
            order = db.scalars(select(Order).where(Order.order_number == "ORD-TEST-SMALL")).one()
            qtn = create_or_refresh_draft_quotation(db, order.id, settings=self.settings)
            Path(qtn.pdf_path).write_bytes(b"CORRUPTED WRONG FILE")
            _q, preview_bytes = render_current_quotation_pdf_bytes(db, qtn.id, settings=self.settings)
            text = extract_pdf_text(preview_bytes)
            self.assertIn(order.customer.name, text)
            self.assertIn("Neem Soap 100g", text)
            self.assertIn(f"{qtn.total_amount:.2f}", text)

    def test_customer_reply_accept_reject_unclear_wrong_sender_and_expired(self):
        with self.Session() as db:
            o1 = db.scalars(select(Order).where(Order.order_number == "ORD-TEST-SMALL")).one()
            q1 = create_or_refresh_draft_quotation(db, o1.id, settings=self.settings)
            approve_and_send_quotation(db, q1.id, settings=self.settings, reply_fn=self._fake_reply)

            # Wrong sender -> needs_human_review
            m_wrong, _ = process_incoming_email(
                db,
                build_parsed_email_from_paste(
                    sender_email="intruder@evil.example",
                    subject=f"Re: Quotation {q1.quotation_number}",
                    body="confirm",
                    own_addresses=self.settings.own_addresses,
                    in_reply_to=q1.sent_message_id,
                    message_id="<q-wrong@test>",
                ),
                self.settings,
                reply_fn=self._fake_reply,
            )
            self.assertEqual(m_wrong.status, "needs_human_review")

            # Unclear -> needs_human_review
            m_unclear, _ = process_incoming_email(
                db,
                build_parsed_email_from_paste(
                    sender_email=o1.customer.email,
                    subject=f"Re: Quotation {q1.quotation_number}",
                    body="ok but please give discount",
                    own_addresses=self.settings.own_addresses,
                    in_reply_to=q1.sent_message_id,
                    message_id="<q-unclear@test>",
                ),
                self.settings,
                reply_fn=self._fake_reply,
            )
            self.assertEqual(m_unclear.status, "needs_human_review")

            # Valid accept on fresh sent quotation
            o_acc = db.scalars(select(Order).where(Order.order_number == "ORD-TEST-BIG")).one()
            q_acc = create_or_refresh_draft_quotation(db, o_acc.id, settings=self.settings)
            approve_and_send_quotation(db, q_acc.id, settings=self.settings, reply_fn=self._fake_reply)
            m_ok, _ = process_incoming_email(
                db,
                build_parsed_email_from_paste(
                    sender_email=o_acc.customer.email,
                    subject=f"Re: Quotation {q_acc.quotation_number}",
                    body="haan bhej do",
                    own_addresses=self.settings.own_addresses,
                    in_reply_to=q_acc.sent_message_id,
                    message_id="<q-ok@test>",
                ),
                self.settings,
                reply_fn=self._fake_reply,
            )
            self.assertEqual(m_ok.status, "quotation_accepted")
            self.assertEqual(db.get(Quotation, q_acc.id).status, "accepted")

            # Expired reply -> needs_human_review
            o2 = db.scalars(select(Order).where(Order.order_number == "ORD-TEST-MED")).one()
            q2 = create_or_refresh_draft_quotation(db, o2.id, settings=self.settings)
            approve_and_send_quotation(db, q2.id, settings=self.settings, reply_fn=self._fake_reply)
            q2.valid_until = get_today_ist() - timedelta(days=1)
            db.commit()
            m_exp, _ = process_incoming_email(
                db,
                build_parsed_email_from_paste(
                    sender_email=o2.customer.email,
                    subject=f"Re: Quotation {q2.quotation_number}",
                    body="confirm",
                    own_addresses=self.settings.own_addresses,
                    in_reply_to=q2.sent_message_id,
                    message_id="<q-exp@test>",
                ),
                self.settings,
                reply_fn=self._fake_reply,
            )
            self.assertEqual(m_exp.status, "needs_human_review")

    def test_example_domain_blocked_in_real_smtp(self):
        with self.assertRaises(RuntimeError):
            send_threaded_reply(self.settings, "buyer@test.example", "Hi", "Body")

    def test_strict_whole_reply_classifier(self):
        self.assertEqual(classify_quotation_reply("ok"), "accepted")
        self.assertEqual(classify_quotation_reply("confirm"), "accepted")
        self.assertEqual(classify_quotation_reply("haan bhej do"), "accepted")
        self.assertEqual(classify_quotation_reply("no"), "rejected")
        self.assertEqual(classify_quotation_reply("cancel"), "rejected")
        self.assertEqual(classify_quotation_reply("no problem, confirm"), "unclear")
        self.assertEqual(classify_quotation_reply("ok but wait"), "unclear")


if __name__ == "__main__":
    unittest.main(verbosity=2)
