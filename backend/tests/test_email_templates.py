from __future__ import annotations

import sys
import tempfile
import unittest
from decimal import Decimal
from email.utils import parseaddr
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.config import Settings
from app.database import Base
from app.models import Order, OrderStatus, Quotation
from app.seed import seed_database
from app.services import quotation_pdf as quotation_pdf_mod
from app.services.email_client import build_parsed_email_from_paste, build_reply_message
from app.services.email_templates import (
    render_clarification_email,
    render_generic_email,
    render_order_received_email,
    render_quotation_email,
)
from app.services.intake_pipeline import process_incoming_email
from app.services.quotations import (
    approve_and_send_quotation,
    classify_quotation_reply,
    create_or_refresh_draft_quotation,
    strip_email_signature,
)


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
        smtp_user="sender@boxfactory.example",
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
        company_name="BoxCraft Packaging Pvt. Ltd.",
    )


class EmailTemplateTests(unittest.TestCase):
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

    def _fake_reply(self, settings, to_email, subject, body, *args, **kwargs):
        self.sent.append(
            {
                "to": to_email,
                "subject": subject,
                "body": body,
                "html_body": kwargs.get("html_body"),
                "attachments": kwargs.get("attachments"),
                "reply_to": settings.order_address,
            }
        )

    def test_escaping_and_no_external_images_or_scripts(self):
        xss = '<script>alert("x")</script><img src="https://evil.test/p.png" onerror=alert(1)> & Co.'
        plain1, html1 = render_order_received_email(
            settings=self.settings,
            customer_name=xss,
            order_number="ORD-2026-9999",
            delivery_city=xss,
            delivery_city_source="extracted",
            requested_due_date="2027-01-10",
            items=[{"sku": "BOX-X", "name": xss, "quantity": 100}],
        )
        plain2, html2 = render_clarification_email(
            settings=self.settings,
            customer_name=xss,
            order_number="ORD-2026-9999",
            understood_rows=[("City", xss)],
            missing_prompts=[xss],
            example_reply=xss,
        )
        plain3, html3 = render_quotation_email(
            settings=self.settings,
            customer_name=xss,
            quotation_number="QTN-2026-9999",
            order_number="ORD-2026-9999",
            hsn_code="4819",
            items=[
                {
                    "product_sku": "BOX-X",
                    "product_name": xss,
                    "quantity": 100,
                    "unit_price": "18.40",
                    "line_total": "1840.00",
                }
            ],
            subtotal=Decimal("1840.00"),
            gst_rate=Decimal("5.00"),
            gst_amount=Decimal("92.00"),
            total_amount=Decimal("1932.00"),
            quoted_delivery_date="2027-01-10",
            requested_due_date="2027-01-10",
            delivery_date_note=None,
            valid_until="2027-01-04",
            terms=xss,
        )
        html4 = render_generic_email(settings=self.settings, subject=xss, plain_text=xss)

        for body_html in (html1, html2, html3, html4):
            lower = body_html.lower()
            self.assertNotIn("<script", lower)
            self.assertNotIn("<img", lower)
            self.assertIn("&lt;script&gt;", body_html)
            self.assertIn("&amp; Co.", body_html)
            self.assertIn("max-width:600px", body_html)

        # First "order received" mail MUST NOT promise price, total, or confirmed delivery date
        self.assertNotIn("INR", plain1)
        self.assertNotIn("INR", html1)
        self.assertIn("subject to confirmation", plain1.lower())
        self.assertIn("subject to confirmation", html1.lower())

        # Clarification mail includes understood section, missing section, and example reply
        self.assertIn("What We Understood", html2)
        self.assertIn("Missing Details", html2)
        self.assertIn("Example Reply", html2)

        # Quotation mail has big total + mailto buttons to ORDER_ADDRESS
        self.assertIn("INR 1932.00", html3)
        self.assertIn("Confirm order", html3)
        self.assertIn("Cancel", html3)
        self.assertIn(
            "mailto:hjiscrazy22+orders@gmail.com?subject=Re%3A%20Quotation%20QTN-2026-9999&amp;body=confirm",
            html3,
        )
        self.assertIn(
            "mailto:hjiscrazy22+orders@gmail.com?subject=Re%3A%20Quotation%20QTN-2026-9999&amp;body=cancel",
            html3,
        )
        self.assertIn("QTN-2026-9999", plain3)

    def test_multipart_plain_fallback_from_display_name_and_reply_to(self):
        msg = build_reply_message(
            settings=self.settings,
            to_email="buyer@example.com",
            subject="Order Update",
            body="Plain text fallback line.",
            attachments=[("QTN-2026-1001.pdf", b"%PDF-1.4 test", "application", "pdf")],
        )
        display_name, addr = parseaddr(msg["From"])
        self.assertEqual(display_name, "BoxCraft Packaging Pvt. Ltd.")
        self.assertEqual(addr, "sender@boxfactory.example")
        self.assertEqual(msg["Reply-To"], "hjiscrazy22+orders@gmail.com")

        content_types = [part.get_content_type() for part in msg.walk()]
        self.assertIn("multipart/alternative", content_types)
        self.assertIn("text/plain", content_types)
        self.assertIn("text/html", content_types)
        self.assertIn("application/pdf", content_types)

        plain_part = next(p for p in msg.walk() if p.get_content_type() == "text/plain")
        html_part = next(p for p in msg.walk() if p.get_content_type() == "text/html")
        self.assertIn("Plain text fallback line.", plain_part.get_content())
        self.assertIn("BoxCraft Packaging Pvt. Ltd.", html_part.get_content())

    def test_signature_stripping_keeps_strict_rule(self):
        self.assertEqual(strip_email_signature("confirm\n-- \nRajesh\nManager"), "confirm")
        self.assertEqual(classify_quotation_reply("confirm\n\nSent from my iPhone"), "accepted")
        self.assertEqual(classify_quotation_reply("ok\n\nGet Outlook for Android"), "accepted")
        self.assertEqual(classify_quotation_reply("cancel\n-- \nBest regards,\nBuyer"), "rejected")
        self.assertEqual(classify_quotation_reply("no\nSent from Mail for Windows"), "rejected")
        self.assertEqual(classify_quotation_reply("haan bhej do\nSent via Gmail"), "accepted")
        # Non-signature extra text MUST still be unclear -> needs_human_review
        self.assertEqual(classify_quotation_reply("no problem, confirm\nSent from my iPhone"), "unclear")
        self.assertEqual(classify_quotation_reply("ok but reduce price\n-- \nBuyer"), "unclear")
        self.assertEqual(classify_quotation_reply("confirm if delivered tomorrow"), "unclear")

    def test_mailto_button_replies_without_thread_headers_and_wrong_sender(self):
        with self.Session() as db:
            # ORD-2026-1009 -> accept via mailto button (NO In-Reply-To / References)
            o1 = db.scalars(select(Order).where(Order.order_number == "ORD-2026-1009")).one()
            q1 = create_or_refresh_draft_quotation(db, o1.id, settings=self.settings)
            approve_and_send_quotation(db, q1.id, settings=self.settings, reply_fn=self._fake_reply)
            self.assertIn("Confirm order", self.sent[0]["html_body"])

            accept_mail = build_parsed_email_from_paste(
                sender_email=o1.customer.email,
                subject=f"Re: Quotation {q1.quotation_number}",
                body="confirm\n\nSent from my iPhone",
                own_addresses=self.settings.own_addresses,
                in_reply_to=None,
                message_id="<btn-acc-1@test>",
            )
            m_acc, _ = process_incoming_email(db, accept_mail, self.settings, reply_fn=self._fake_reply)
            self.assertEqual(m_acc.status, "quotation_accepted")
            self.assertEqual(db.get(Quotation, q1.id).status, "accepted")
            self.assertEqual(db.get(Order, o1.id).status, OrderStatus.ACCEPTED.value)

            # ORD-2026-1010 -> wrong sender tries to cancel via mailto button
            o2 = db.scalars(select(Order).where(Order.order_number == "ORD-2026-1010")).one()
            q2 = create_or_refresh_draft_quotation(db, o2.id, settings=self.settings)
            approve_and_send_quotation(db, q2.id, settings=self.settings, reply_fn=self._fake_reply)

            wrong_mail = build_parsed_email_from_paste(
                sender_email="someoneelse@evilcorp.example",
                subject=f"Re: Quotation {q2.quotation_number}",
                body="cancel",
                own_addresses=self.settings.own_addresses,
                in_reply_to=None,
                message_id="<btn-wrong-1@test>",
            )
            m_wrong, _ = process_incoming_email(db, wrong_mail, self.settings, reply_fn=self._fake_reply)
            self.assertEqual(m_wrong.status, "needs_human_review")
            self.assertIn("wrong_sender_quotation_reply", m_wrong.flags)
            self.assertEqual(db.get(Quotation, q2.id).status, "sent")
            self.assertEqual(db.get(Order, o2.id).status, OrderStatus.QUOTED.value)

            # Real customer cancels via mailto button (NO In-Reply-To / References)
            cancel_mail = build_parsed_email_from_paste(
                sender_email=o2.customer.email,
                subject=f"Re: Quotation {q2.quotation_number}",
                body="cancel\n-- \nFreshBite Team",
                own_addresses=self.settings.own_addresses,
                in_reply_to=None,
                message_id="<btn-rej-1@test>",
            )
            m_rej, _ = process_incoming_email(db, cancel_mail, self.settings, reply_fn=self._fake_reply)
            self.assertEqual(m_rej.status, "quotation_rejected")
            self.assertEqual(db.get(Quotation, q2.id).status, "rejected")
            self.assertEqual(db.get(Order, o2.id).status, OrderStatus.REJECTED.value)


if __name__ == "__main__":
    unittest.main(verbosity=2)
