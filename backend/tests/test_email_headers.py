from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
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
    Customer,
    Order,
    OrderItem,
    OrderMessage,
    OrderStatus,
    Product,
    PurchaseOrder,
    RawMaterial,
    Inventory,
)
from tests.fixtures import seed_test_fixtures
from app.services import quotation_pdf as quotation_pdf_mod
from app.services.disruption import (
    apply_simulation,
    approve_and_send_delay_notification,
    simulate_po_delay,
)
from app.services.email_client import (
    build_reply_message,
    parse_raw_email_bytes,
    unfold_header_value,
)
from app.services.extractor import ExtractedOrderItem, ExtractedOrderPayload
from app.services.feasibility import get_today_ist, run_feasibility_check
from app.services.fulfillment import (
    approve_and_send_invoice,
    approve_and_send_po,
    dispatch_order_and_create_tax_invoice,
    execute_order_fulfillment,
)
from app.services.intake_pipeline import process_incoming_email
from app.services.quotations import approve_and_send_quotation, create_or_refresh_draft_quotation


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


FOLDED_REFS = (
    "<CAL-TAh_WJr4AzdccDi3VdhBOERoGEzSj+8zKeO=wxyfohnLfRw@mail.gmail.com>\r\n "
    "<6b325a90.f432370f.2b7fd8.d1ea@mx.google.com>"
)


class TestEmailHeaderSanitization(unittest.TestCase):
    def setUp(self) -> None:
        self.settings = make_settings()

    def _assert_no_crlf(self, msg) -> None:
        for k, v in msg.items():
            self.assertNotIn("\r", v, f"CR found in header {k}: {v!r}")
            self.assertNotIn("\n", v, f"LF found in header {k}: {v!r}")

    def test_unfold_helper_and_parse_raw_email_with_folded_references(self) -> None:
        raw_mail = (
            b"From: Buyer <buyer@example.org>\r\n"
            b"To: hjiscrazy22+orders@gmail.com\r\n"
            b"Subject: Re: test\r\n order 5\r\n"
            b"Message-ID: <msg-2@mail.gmail.com>\r\n"
            b"In-Reply-To: <msg-1@mx.google.com>\r\n"
            b"References: <CAL-TAh_WJr4AzdccDi3VdhBOERoGEzSj+8zKeO=wxyfohnLfRw@mail.gmail.com>\r\n"
            b" <6b325a90.f432370f.2b7fd8.d1ea@mx.google.com>\r\n"
            b"\r\n"
            b"20 din mein\r\n"
        )
        parsed = parse_raw_email_bytes(raw_mail, own_addresses=set())
        self.assertNotIn("\r", parsed.references_header)
        self.assertNotIn("\n", parsed.references_header)
        self.assertNotIn("\r", parsed.subject)
        self.assertNotIn("\n", parsed.subject)
        self.assertEqual(
            parsed.references_header,
            "<CAL-TAh_WJr4AzdccDi3VdhBOERoGEzSj+8zKeO=wxyfohnLfRw@mail.gmail.com> "
            "<6b325a90.f432370f.2b7fd8.d1ea@mx.google.com>",
        )
        self.assertEqual(parsed.subject, "Re: test order 5")

    def test_build_reply_message_unfolds_all_headers_and_deduplicates_references(self) -> None:
        dirty_settings = Settings(
            **{
                **self.settings.__dict__,
                "company_name": "BoxCraft\r\nPackaging",
                "order_address": "hjiscrazy22+orders@gmail.com\r\n",
            }
        )
        msg = build_reply_message(
            settings=dirty_settings,
            to_email="buyer@example.org\r\n",
            subject="Re: test\r\norder 5",
            body="Quotation attached.",
            in_reply_to="<6b325a90.f432370f.2b7fd8.d1ea@mx.google.com>\r\n",
            references=FOLDED_REFS,
            message_id_override="<out-1@local>\r\n",
        )
        self._assert_no_crlf(msg)
        # Deduplicated: in_reply_to appears only once in References
        refs = msg["References"].split()
        self.assertEqual(len(refs), 2)
        self.assertEqual(refs[0], "<CAL-TAh_WJr4AzdccDi3VdhBOERoGEzSj+8zKeO=wxyfohnLfRw@mail.gmail.com>")
        self.assertEqual(refs[1], "<6b325a90.f432370f.2b7fd8.d1ea@mx.google.com>")

    def test_all_six_outgoing_mail_types_succeed_with_folded_db_headers(self) -> None:
        """No real mail sent: captures reply_fn args and builds EmailMessage for every mail type."""
        built_messages = []

        def fake_reply(cfg, to_email, subject, body, in_reply_to, references, **kwargs):
            em = build_reply_message(
                settings=cfg,
                to_email=to_email,
                subject=subject,
                body=body,
                in_reply_to=in_reply_to,
                references=references,
                attachments=kwargs.get("attachments"),
                message_id_override=kwargs.get("message_id_override"),
                html_body=kwargs.get("html_body"),
            )
            self._assert_no_crlf(em)
            built_messages.append(em)

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(quotation_pdf_mod, "QUOTATIONS_DIR", Path(tmpdir)):
                db_path = Path(tmpdir) / "test_hdr.db"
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
                    seed_test_fixtures(db)
                    today = get_today_ist("Asia/Kolkata")
                    for o in db.scalars(select(Order)).all():
                        o.status = OrderStatus.DELIVERED.value
                    # Force Coconut Oil shortage so PO is created
                    rm = db.scalars(select(RawMaterial).where(RawMaterial.code == "RM-COCO")).one()
                    inv_kl = db.scalars(select(Inventory).where(Inventory.raw_material_id == rm.id)).one()
                    inv_kl.quantity_on_hand = Decimal("0.0000")
                    inv_kl.quantity_reserved = Decimal("0.0000")
                    prod = db.scalars(select(Product).where(Product.sku == "GL-HO-200")).one()
                    fg = db.scalars(select(Inventory).where(Inventory.product_id == prod.id)).one()
                    fg.quantity_on_hand = Decimal("0.0000")
                    fg.quantity_reserved = Decimal("0.0000")
                    db.commit()

                    # 1. Clarification mail with folded References header
                    raw_clar = (
                        b"From: Buyer <buyer@example.org>\r\n"
                        b"To: hjiscrazy22+orders@gmail.com\r\n"
                        b"Subject: test\r\n order 5\r\n"
                        b"Message-ID: <clar-1@mail.gmail.com>\r\n"
                        b"References: <CAL-TAh_WJr4AzdccDi3VdhBOERoGEzSj+8zKeO=wxyfohnLfRw@mail.gmail.com>\r\n"
                        b" <6b325a90.f432370f.2b7fd8.d1ea@mx.google.com>\r\n"
                        b"\r\n"
                        b"100 herbal hair oil, Nashik\r\n"
                    )
                    parsed_clar = parse_raw_email_bytes(raw_clar, own_addresses=set())
                    msg, _ = process_incoming_email(
                        db,
                        parsed_clar,
                        self.settings,
                        extractor_fn=lambda *_: ExtractedOrderPayload(
                            intent="new_order",
                            items=[ExtractedOrderItem(product_description="herbal hair oil", pack_size="200ml", quantity=100)],
                            due_date=None,
                            delivery_city="Nashik",
                        ),
                        reply_fn=fake_reply,
                    )
                    self.assertEqual(msg.status, "needs_clarification")
                    order = db.get(Order, msg.order_id)
                    # Simulate a clarification reply completing the order, then inject raw \r\n into the stored DB row!
                    raw_reply = (
                        b"From: Buyer <buyer@example.org>\r\n"
                        b"To: hjiscrazy22+orders@gmail.com\r\n"
                        b"Subject: Re: test\r\n order 5\r\n"
                        b"Message-ID: <clar-2@mail.gmail.com>\r\n"
                        b"In-Reply-To: <clar-1@mail.gmail.com>\r\n"
                        b"References: <CAL-TAh_WJr4AzdccDi3VdhBOERoGEzSj+8zKeO=wxyfohnLfRw@mail.gmail.com>\r\n"
                        b" <6b325a90.f432370f.2b7fd8.d1ea@mx.google.com>\r\n"
                        b"\r\n"
                        b"10 din mein\r\n"
                    )
                    parsed_reply = parse_raw_email_bytes(raw_reply, own_addresses=set())
                    msg2, _ = process_incoming_email(
                        db,
                        parsed_reply,
                        self.settings,
                        extractor_fn=lambda *_: ExtractedOrderPayload(
                            intent="clarification_reply",
                            items=[],
                            due_date=today + timedelta(days=10),
                            delivery_city="Nashik",
                        ),
                        reply_fn=fake_reply,
                    )
                    self.assertEqual(msg2.status, "processed_order")
                    # Force legacy raw \r\n onto the stored OrderMessage row (testing no DB edits needed!)
                    msg2.references_header = FOLDED_REFS
                    msg2.subject = "Re: test\r\n order 5"
                    db.commit()

                    # 2. Quotation mail (reading legacy dirty DB row directly!)
                    run_feasibility_check(db, order.id, reference_date=today)
                    qtn = create_or_refresh_draft_quotation(db, order.id, settings=self.settings, reference_date=today)
                    sent_qtn = approve_and_send_quotation(db, qtn.id, settings=self.settings, reply_fn=fake_reply, reference_date=today)
                    self.assertEqual(sent_qtn.status, "sent")

                    # Accept & fulfill -> creates PO + proforma invoice
                    sent_qtn.status = "accepted"
                    order.status = OrderStatus.ACCEPTED.value
                    db.commit()
                    execute_order_fulfillment(db, order.id, settings=self.settings, reference_date=today)

                    # 3. PO mail
                    po = db.scalars(select(PurchaseOrder).where(PurchaseOrder.order_id == order.id)).first()
                    self.assertIsNotNone(po)
                    sent_po = approve_and_send_po(db, po.id, settings=self.settings, reply_fn=fake_reply)
                    self.assertEqual(sent_po.status, "sent")

                    # 4. Proforma invoice mail
                    pi = next(i for i in order.invoices if i.invoice_type == "proforma")
                    sent_pi = approve_and_send_invoice(db, pi.id, settings=self.settings, reply_fn=fake_reply)
                    self.assertEqual(sent_pi.status, "sent")

                    # 5. Customer delay mail
                    sim = simulate_po_delay(db, po.id, extra_delay_days=60, settings=self.settings, reference_date=today)
                    applied = apply_simulation(db, sim["id"], settings=self.settings, reference_date=today)
                    dn = applied["delay_notification"]
                    self.assertIsNotNone(dn)
                    sent_dn = approve_and_send_delay_notification(db, dn["id"], settings=self.settings, reply_fn=fake_reply)
                    self.assertEqual(sent_dn["status"], "sent")

                    # 6. Tax invoice mail (add enough KL230 to allow dispatch)
                    inv_kl.quantity_on_hand = Decimal("50000.0000")
                    db.commit()
                    tax = dispatch_order_and_create_tax_invoice(db, order.id, settings=self.settings, reference_date=today)
                    sent_tax = approve_and_send_invoice(db, tax.id, settings=self.settings, reply_fn=fake_reply)
                    self.assertEqual(sent_tax.status, "sent")

                    # Confirm clarification + order_received + quotation + PO + proforma + delay + tax all built cleanly
                    self.assertGreaterEqual(len(built_messages), 6)
                    self.assertEqual(len(unfold_header_value(FOLDED_REFS).splitlines()), 1)
                finally:
                    db.close()
                    engine.dispose()


if __name__ == "__main__":
    unittest.main()
