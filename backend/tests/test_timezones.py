from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import unittest
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.database import Base
from app.models import Customer, Order, OrderFeasibilityCheck, OrderMessage, OrderStatus
from app.schemas import FeasibilityCheckRead, OrderMessageRead, OrderRead, PollerStatusRead


class TimezoneTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite:///:memory:", future=True)

        @event.listens_for(self.engine, "connect")
        def _fk(dbapi_conn, _rec):
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

        Base.metadata.create_all(bind=self.engine)
        self.Session = sessionmaker(bind=self.engine, future=True)

    def tearDown(self) -> None:
        self.engine.dispose()

    def test_sqlite_roundtrip_and_api_json_preserve_utc_for_ist_display(self):
        # 2026-12-27 20:06:00 UTC MUST equal 2026-12-28 01:36:00 IST (+05:30)
        utc_ts = datetime(2026, 12, 27, 20, 6, 0, tzinfo=timezone.utc)

        with self.Session() as db:
            cust = Customer(
                name="Test Customer",
                company_type="Retail",
                email="tz@example.com",
                city="Pune",
                created_at=utc_ts,
            )
            db.add(cust)
            db.flush()

            order = Order(
                order_number="ORD-TZ-1",
                customer_id=cust.id,
                order_date=date(2026, 12, 28),
                due_date=date(2027, 1, 5),
                status=OrderStatus.RECEIVED.value,
                priority="normal",
                total_amount=Decimal("0.00"),
                created_at=utc_ts,
            )
            db.add(order)
            db.flush()

            msg = OrderMessage(
                message_id="<tz-1@test>",
                sender_email="tz@example.com",
                subject="TZ check",
                raw_text="500 pizza box",
                channel="email",
                status="processed_order",
                stage="order_created",
                received_at=utc_ts,
                reply_sent_at=utc_ts,
                created_at=utc_ts,
                customer_id=cust.id,
                order_id=order.id,
            )
            check = OrderFeasibilityCheck(
                order_id=order.id,
                result="CAN_PRODUCE",
                reasons=[],
                summary="OK",
                details_json={},
                checked_at=utc_ts,
            )
            db.add_all([msg, check])
            db.commit()

            # Read back from SQLite: SQLAlchemy UTCDateTime MUST restore tzinfo=UTC
            reloaded_msg = db.get(OrderMessage, msg.id)
            reloaded_order = db.get(Order, order.id)
            reloaded_check = db.get(OrderFeasibilityCheck, check.id)

            for dt in (
                reloaded_msg.received_at,
                reloaded_msg.reply_sent_at,
                reloaded_msg.created_at,
                reloaded_order.created_at,
                reloaded_check.checked_at,
            ):
                self.assertIsNotNone(dt.tzinfo)
                self.assertEqual(dt.utcoffset().total_seconds(), 0)
                ist_dt = dt.astimezone(ZoneInfo("Asia/Kolkata"))
                self.assertEqual((ist_dt.year, ist_dt.month, ist_dt.day, ist_dt.hour, ist_dt.minute), (2026, 12, 28, 1, 36))

            # API schema JSON serialization MUST emit explicit 'Z' UTC marker
            msg_json = json.loads(
                OrderMessageRead(
                    id=reloaded_msg.id,
                    message_id=reloaded_msg.message_id,
                    in_reply_to=None,
                    sender_email=reloaded_msg.sender_email,
                    sender_name=None,
                    subject=reloaded_msg.subject,
                    received_at=reloaded_msg.received_at,
                    raw_text=reloaded_msg.raw_text,
                    channel=reloaded_msg.channel,
                    status=reloaded_msg.status,
                    stage=reloaded_msg.stage,
                    extracted_json=None,
                    missing_fields=None,
                    flags=None,
                    error_message=None,
                    reply_subject=None,
                    reply_body=None,
                    reply_sent_at=reloaded_msg.reply_sent_at,
                    is_auto_generated=False,
                    order_id=reloaded_order.id,
                    created_at=reloaded_msg.created_at,
                ).model_dump_json()
            )
            self.assertEqual(msg_json["received_at"], "2026-12-27T20:06:00Z")
            self.assertEqual(msg_json["reply_sent_at"], "2026-12-27T20:06:00Z")
            self.assertEqual(msg_json["created_at"], "2026-12-27T20:06:00Z")

            check_json = json.loads(FeasibilityCheckRead.model_validate(reloaded_check).model_dump_json())
            self.assertEqual(check_json["checked_at"], "2026-12-27T20:06:00Z")

            order_json = json.loads(
                OrderRead(
                    id=reloaded_order.id,
                    order_number=reloaded_order.order_number,
                    customer={"id": cust.id, "name": cust.name, "email": cust.email},
                    order_date=reloaded_order.order_date,
                    due_date=reloaded_order.due_date,
                    status=OrderStatus.RECEIVED,
                    priority="normal",
                    total_amount=Decimal("0.00"),
                    notes=None,
                    created_at=reloaded_order.created_at,
                    items=[],
                    feasibility=FeasibilityCheckRead.model_validate(reloaded_check),
                ).model_dump_json()
            )
            self.assertEqual(order_json["created_at"], "2026-12-27T20:06:00Z")

            # PollerStatusRead naive UTC datetime also serializes with Z
            status_json = json.loads(
                PollerStatusRead(
                    poll_enabled=False,
                    imap_configured=False,
                    smtp_configured=False,
                    gemini_configured=False,
                    gemini_model="gemini-2.5-flash",
                    demo_mode=False,
                    order_email_address=None,
                    timezone="Asia/Kolkata",
                    poll_interval_seconds=15,
                    max_clarification_replies=2,
                    max_replies_per_sender_per_hour=5,
                    last_poll_at=datetime(2026, 12, 27, 20, 6, 0),
                    last_poll_error=None,
                    is_polling_loop_running=False,
                ).model_dump_json()
            )
            self.assertEqual(status_json["last_poll_at"], "2026-12-27T20:06:00Z")

    def test_frontend_format_ist_converts_utc_and_naive_to_next_day_ist(self):
        time_js = BACKEND_DIR.parent / "frontend" / "src" / "utils" / "time.js"
        script = (
            f"import {{ formatIST }} from '{time_js.as_uri()}';\n"
            "console.log(JSON.stringify({\n"
            "  aware: formatIST('2026-12-27T20:06:00Z'),\n"
            "  naive: formatIST('2026-12-27T20:06:00'),\n"
            "  space: formatIST('2026-12-27 20:06:00'),\n"
            "}));\n"
        )
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", script],
            capture_output=True,
            text=True,
            check=True,
        )
        out = json.loads(proc.stdout.strip())
        for key, formatted in out.items():
            lower = formatted.lower()
            self.assertIn("28", lower, f"{key}: expected day 28 IST, got {formatted!r}")
            self.assertIn("1:36", lower, f"{key}: expected 1:36 am IST, got {formatted!r}")
            self.assertIn("am", lower, f"{key}: expected am IST, got {formatted!r}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
