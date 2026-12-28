from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.config import Settings
from app.database import Base
from app.models import Order
from app.seed import seed_database
from app.services import quotation_pdf as quotation_pdf_mod
from app.services.email_client import ParsedEmail
from app.services.extractor import (
    ExtractedOrderItem,
    ExtractedOrderPayload,
    build_system_instruction,
    extract_relative_due_date,
)
from app.services.intake_pipeline import process_incoming_email


def make_settings() -> Settings:
    return Settings(
        database_url="sqlite:///:memory:",
        cors_origins=["*"],
        demo_mode=True,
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


class TestRelativeDateFallback(unittest.TestCase):
    def setUp(self) -> None:
        # 2026-12-28 20:00 UTC == 2026-12-29 01:30 IST (tests Asia/Kolkata day boundary!)
        self.received_utc_rollover = datetime(2026, 12, 28, 20, 0, tzinfo=timezone.utc)
        self.received_utc_same_day = datetime(2026, 12, 28, 12, 47, 49, tzinfo=timezone.utc)

    def test_requested_phrases_and_ist_rollover(self) -> None:
        cases = [
            ("5000 5 ply export carton, 20 din mein, Nashik delivery", date(2027, 1, 17)),
            ("500 pizza box, 20 din me, Pune", date(2027, 1, 17)),
            ("Need 300 mailer boxes in 20 days, Mumbai", date(2027, 1, 17)),
            ("Please ship 1000 boxes, 2 hafte mein, Nashik", date(2027, 1, 11)),
            ("500 boxes, 20 days, Nashik", date(2027, 1, 17)),
            ("Need 500 boxes within 10 days", date(2027, 1, 7)),
            ("Order 200 cartons, in 3 weeks", date(2027, 1, 18)),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(
                    extract_relative_due_date(text, self.received_utc_same_day, "Asia/Kolkata"),
                    expected,
                )

        # Verify IST midnight rollover: 2026-12-28 20:00 UTC is 2026-12-29 IST -> +20 days = 2027-01-18
        self.assertEqual(
            extract_relative_due_date("20 din mein", self.received_utc_rollover, "Asia/Kolkata"),
            date(2027, 1, 18),
        )

    def test_ignores_payment_validity_and_past_time_periods(self) -> None:
        non_delivery_cases = [
            "Payment in 30 days. Need 500 pizza boxes, Pune",
            "Terms: net 30 days credit",
            "Quotation valid for 7 days. Please send price.",
            "500 boxes, 20 days credit period, Nashik",
            "Order placed 20 days ago, please update status",
            "Validity 14 days, reply within 2 days",
            "500 boxes, 10 din mein, or maybe 20 din mein",  # conflicting durations -> None
        ]
        for text in non_delivery_cases:
            with self.subTest(text=text):
                self.assertIsNone(
                    extract_relative_due_date(text, self.received_utc_same_day, "Asia/Kolkata")
                )

    def test_payment_clause_does_not_mask_delivery_duration(self) -> None:
        text = "Payment in 30 days. 5000 5 ply export carton, 20 din mein, Nashik delivery"
        self.assertEqual(
            extract_relative_due_date(text, self.received_utc_same_day, "Asia/Kolkata"),
            date(2027, 1, 17),
        )
        # Comma-separated payment clause + delivery clause
        text2 = "5000 export carton, 20 din mein, Nashik, payment in 30 days"
        self.assertEqual(
            extract_relative_due_date(text2, self.received_utc_same_day, "Asia/Kolkata"),
            date(2027, 1, 17),
        )

    def test_system_instruction_mentions_relative_durations_and_exclusions(self) -> None:
        instr = build_system_instruction(self.received_utc_same_day, "Asia/Kolkata")
        self.assertIn("20 din mein", instr)
        self.assertIn("2 hafte mein", instr)
        self.assertIn("payment", instr.lower())
        self.assertIn("validity", instr.lower())

    def test_pipeline_fallback_resolves_ord_1013_payload(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(quotation_pdf_mod, "QUOTATIONS_DIR", Path(tmpdir)):
                db_path = Path(tmpdir) / "test_rel.db"
                engine = create_engine(
                    f"sqlite:///{db_path.as_posix()}",
                    connect_args={"check_same_thread": False},
                    future=True,
                )

                @event.listens_for(engine, "connect")
                def _fk(conn, _rec):
                    cur = conn.cursor()
                    cur.execute("PRAGMA foreign_keys=ON")
                    cur.close()

                Base.metadata.create_all(bind=engine)
                Session = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)
                db = Session()
                try:
                    seed_database(db)

                    def fake_extractor(_body, _subj, _recv, _cfg):
                        # Reproduce Gemini returning due_date=None and putting "20 din mein" in notes
                        return ExtractedOrderPayload(
                            intent="new_order",
                            items=[
                                ExtractedOrderItem(
                                    product_description="herbal shampoo",
                                    pack_size="200ml",
                                    quantity=200,
                                )
                            ],
                            due_date=None,
                            delivery_city="Nashik",
                            notes="20 din mein",
                        )

                    parsed_mail = ParsedEmail(
                        message_id="<rel-1013@test.example>",
                        sender_email="buyer@test.example",
                        sender_name="Test Buyer",
                        subject="test order 5",
                        raw_text="200 herbal shampoo 200ml, 20 din mein, Nashik delivery",
                        cleaned_text="200 herbal shampoo 200ml, 20 din mein, Nashik delivery",
                        received_at=self.received_utc_same_day,
                    )
                    sent_replies = []
                    msg, _is_dup = process_incoming_email(
                        db,
                        parsed_mail,
                        make_settings(),
                        extractor_fn=fake_extractor,
                        reply_fn=lambda *args, **kwargs: sent_replies.append((args, kwargs)),
                    )
                    self.assertEqual(msg.status, "processed_order")
                    self.assertEqual(msg.missing_fields, [])
                    self.assertEqual(msg.extracted_json.get("due_date_source"), "relative_fallback")
                    order = db.get(Order, msg.order_id)
                    self.assertEqual(order.due_date, date(2027, 1, 17))
                finally:
                    db.close()
                    engine.dispose()


if __name__ == "__main__":
    unittest.main()
