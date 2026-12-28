from __future__ import annotations

import sys
import tempfile
import unittest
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
from app.models import (
    BillOfMaterial,
    Customer,
    Inventory,
    Machine,
    MachineBooking,
    Order,
    OrderItem,
    OrderStatus,
    Product,
    RawMaterial,
)
from app.seed import seed_database
from app.services import quotation_pdf as quotation_pdf_mod
from app.services.email_client import build_parsed_email_from_paste
from app.services.extractor import ExtractedOrderItem, ExtractedOrderPayload
from app.services.feasibility import get_today_ist, run_feasibility_check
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
        imap_user="orders@boxfactory.example",
        imap_password="secret",
        imap_timeout_seconds=15,
        imap_batch_size=20,
        smtp_host="smtp.gmail.com",
        smtp_port=587,
        smtp_user="orders@boxfactory.example",
        smtp_password="secret",
        order_address="orders+intake@boxfactory.example",
        gemini_api_key="test-key",
        gemini_model="gemini-2.5-flash",
        timezone="Asia/Kolkata",
        max_clarification_replies=2,
        max_replies_per_sender_per_hour=5,
    )


class FeasibilityTests(unittest.TestCase):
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

    def tearDown(self) -> None:
        self.engine.dispose()
        self._pdf_patch.stop()
        self._tmpdir.cleanup()

    def _create_order(
        self,
        db,
        sku: str,
        qty: int,
        due_date: date,
        city: str = "Nashik",
        order_number: str = "ORD-TEST-1",
        ref_today: date | None = None,
    ) -> Order:
        today = ref_today or get_today_ist()
        cust = db.scalars(select(Customer)).first()
        prod = db.scalars(select(Product).where(Product.sku == sku)).one()
        unit_price = prod.unit_price
        order = Order(
            order_number=order_number,
            customer_id=cust.id,
            order_date=today,
            due_date=due_date,
            delivery_city=city,
            delivery_city_source="extracted",
            status=OrderStatus.RECEIVED.value,
            priority="normal",
            total_amount=unit_price * Decimal(qty),
            items=[
                OrderItem(
                    product_id=prod.id,
                    quantity=qty,
                    unit_price=unit_price,
                    line_total=unit_price * Decimal(qty),
                )
            ],
        )
        db.add(order)
        db.commit()
        db.refresh(order)
        return order

    def test_from_stock_small_order_does_not_reserve_inventory(self):
        with self.Session() as db:
            order = db.scalars(select(Order).where(Order.order_number == "ORD-2026-1009")).one()
            prod = db.scalars(select(Product).where(Product.sku == "BOX-MLR-E")).one()
            inv_before = db.scalars(
                select(Inventory).where(Inventory.product_id == prod.id)
            ).one()
            reserved_before = inv_before.quantity_reserved
            on_hand_before = inv_before.quantity_on_hand

            check = run_feasibility_check(db, order.id)
            self.assertEqual(check.result, "FROM_STOCK")
            self.assertEqual(check.reasons, [])
            self.assertEqual(check.details_json["total_stock_used"], 200)
            self.assertEqual(check.details_json["total_to_produce"], 0)
            self.assertIsNone(check.details_json["dates_note"])

            db.refresh(inv_before)
            self.assertEqual(inv_before.quantity_on_hand, on_hand_before)
            self.assertEqual(inv_before.quantity_reserved, reserved_before)

    def test_500_pizza_boxes_can_produce_on_every_weekday(self):
        # Test all 7 weekdays starting from Monday 2026-12-28 through Sunday 2027-01-03
        monday = date(2026, 12, 28)
        with self.Session() as db:
            for offset in range(7):
                sim_today = monday + timedelta(days=offset)
                # "10 din mein" = sim_today + 10 days, Nashik delivery
                order = self._create_order(
                    db,
                    sku="BOX-PZA-E",
                    qty=500,
                    due_date=sim_today + timedelta(days=10),
                    city="Nashik",
                    order_number=f"ORD-WD-{offset}",
                    ref_today=sim_today,
                )
                check = run_feasibility_check(db, order.id, reference_date=sim_today)
                self.assertEqual(
                    check.result,
                    "CAN_PRODUCE",
                    f"Failed on {sim_today.strftime('%A')} ({sim_today}): {check.summary}",
                )
                self.assertEqual(check.details_json["total_stock_used"], 100)
                self.assertEqual(check.details_json["total_to_produce"], 400)
                self.assertEqual(check.details_json["transit_days"], 2)
                self.assertIsNone(check.details_json["dates_note"])
                # Verify strict sequential routing (Step 2 starts after Step 1 ends)
                tl = check.details_json["timeline"]
                self.assertEqual(len(tl), 2)
                s1_end = date.fromisoformat(tl[0]["end_date"])
                s2_start = date.fromisoformat(tl[1]["start_date"])
                self.assertGreater(s2_start, s1_end)

    def test_material_shortage_exact_waste_and_assuming_label(self):
        with self.Session() as db:
            order = db.scalars(select(Order).where(Order.order_number == "ORD-2026-1007")).one()
            check = run_feasibility_check(db, order.id)
            self.assertEqual(check.result, "MATERIAL_SHORTAGE")
            self.assertIn("MATERIAL_SHORTAGE", check.reasons)
            self.assertEqual(check.details_json["dates_note"], "assuming material is available")
            self.assertIn("assuming material is available", check.summary.lower())
            self.assertIn("RM-KL230", check.summary)

            # Verify exact waste calculation for RM-KL230 on 4850 produced BOX-DW-5P
            prod = db.scalars(select(Product).where(Product.sku == "BOX-DW-5P")).one()
            rm = db.scalars(select(RawMaterial).where(RawMaterial.code == "RM-KL230")).one()
            bom = db.scalars(
                select(BillOfMaterial).where(
                    BillOfMaterial.product_id == prod.id,
                    BillOfMaterial.raw_material_id == rm.id,
                )
            ).one()
            expected_net = (Decimal(4850) * bom.quantity_per_unit).quantize(Decimal("0.0001"))
            expected_gross = (
                expected_net * (Decimal("1") + bom.waste_factor_pct / Decimal("100"))
            ).quantize(Decimal("0.0001"))
            inv = db.scalars(select(Inventory).where(Inventory.raw_material_id == rm.id)).one()
            expected_avail = (inv.quantity_on_hand - inv.quantity_reserved).quantize(Decimal("0.0001"))
            expected_short = (expected_gross - expected_avail).quantize(Decimal("0.0001"))

            mat_row = next(m for m in check.details_json["materials"] if m["code"] == "RM-KL230")
            self.assertEqual(Decimal(mat_row["needed"]), expected_gross)
            self.assertEqual(Decimal(mat_row["available"]), expected_avail)
            self.assertEqual(Decimal(mat_row["short"]), expected_short)

    def test_capacity_shortage_busy_machine_and_no_booking_mutation(self):
        today = get_today_ist()
        with self.Session() as db:
            # Book out Rotary Die-Cutter completely for the next 5 days
            rdc = db.scalars(select(Machine).where(Machine.code == "MCH-RDC-01")).one()
            existing_order = db.scalars(select(Order)).first()
            for d in range(5):
                db.add(
                    MachineBooking(
                        machine_id=rdc.id,
                        order_id=existing_order.id,
                        date=today + timedelta(days=d),
                        booked_units=rdc.daily_capacity_units,
                    )
                )
            db.commit()
            bookings_before = len(db.scalars(select(MachineBooking)).all())

            order = self._create_order(
                db, sku="BOX-PZA-E", qty=500, due_date=today + timedelta(days=4), city="Nashik",
                order_number="ORD-BUSY-1", ref_today=today,
            )
            check = run_feasibility_check(db, order.id, reference_date=today)
            self.assertEqual(check.result, "CAPACITY_SHORTAGE")
            self.assertIn("schedule_exceeds_due_date", check.reasons)
            self.assertIn("capacity", check.summary.lower())
            self.assertEqual(len(db.scalars(select(MachineBooking)).all()), bookings_before)

    def test_transit_time_exceeds_due_date_named_in_summary(self):
        today = get_today_ist()
        with self.Session() as db:
            # 500 pizza boxes finish production on today + 1, but Nashik transit (+2 days) pushes delivery to today + 3
            order = self._create_order(
                db, sku="BOX-PZA-E", qty=500, due_date=today + timedelta(days=2), city="Nashik",
                order_number="ORD-TRANSIT-1", ref_today=today,
            )
            check = run_feasibility_check(db, order.id, reference_date=today)
            self.assertEqual(check.result, "CAPACITY_SHORTAGE")
            self.assertIn("transit_time_exceeds_due_date", check.reasons)
            self.assertIn("transit time", check.summary.lower())

    def test_offline_machine_named_in_summary(self):
        today = get_today_ist()
        with self.Session() as db:
            rdc = db.scalars(select(Machine).where(Machine.code == "MCH-RDC-01")).one()
            rdc.status = "offline"
            db.commit()

            order = self._create_order(
                db, sku="BOX-PZA-E", qty=500, due_date=today + timedelta(days=10), city="Nashik",
                order_number="ORD-OFF-1", ref_today=today,
            )
            check = run_feasibility_check(db, order.id, reference_date=today)
            self.assertEqual(check.result, "CAPACITY_SHORTAGE")
            self.assertIn("machine_offline", check.reasons)
            self.assertIn("offline", check.summary.lower())
            self.assertIn("MCH-RDC-01", check.summary)

    def test_past_due_date_even_if_from_stock(self):
        today = get_today_ist()
        with self.Session() as db:
            order = self._create_order(
                db, sku="BOX-MLR-E", qty=50, due_date=today - timedelta(days=2), city="Pune",
                order_number="ORD-PAST-1", ref_today=today,
            )
            check = run_feasibility_check(db, order.id, reference_date=today)
            self.assertEqual(check.result, "CAPACITY_SHORTAGE")
            self.assertIn("due_date_in_past", check.reasons)
            self.assertIn("past", check.summary.lower())

    def test_combined_material_and_capacity_shortage_lists_all_reasons(self):
        today = get_today_ist()
        with self.Session() as db:
            stitcher = db.scalars(select(Machine).where(Machine.code == "MCH-STH-01")).one()
            stitcher.status = "maintenance"
            db.commit()

            order = db.scalars(select(Order).where(Order.order_number == "ORD-2026-1007")).one()
            check = run_feasibility_check(db, order.id, reference_date=today)
            self.assertEqual(check.result, "MATERIAL_SHORTAGE")
            self.assertIn("MATERIAL_SHORTAGE", check.reasons)
            self.assertIn("CAPACITY_SHORTAGE", check.reasons)
            self.assertIn("machine_offline", check.reasons)
            self.assertIn("maintenance", check.summary.lower())

    def test_reserved_stock_respected_for_finished_goods(self):
        today = get_today_ist()
        with self.Session() as db:
            # BOX-PZA-E has 300 on_hand and 200 reserved -> only 100 available
            order = self._create_order(
                db, sku="BOX-PZA-E", qty=150, due_date=today + timedelta(days=10), city="Pune",
                order_number="ORD-RES-1", ref_today=today,
            )
            check = run_feasibility_check(db, order.id, reference_date=today)
            self.assertEqual(check.result, "CAN_PRODUCE")
            self.assertEqual(check.details_json["total_stock_used"], 100)
            self.assertEqual(check.details_json["total_to_produce"], 50)

    def test_intake_not_broken_if_feasibility_raises(self):
        settings = make_settings()
        replies = []
        mail = build_parsed_email_from_paste(
            sender_email="guest@nashik.example",
            subject="Pizza boxes",
            body="500 pizza box, 10 din mein, Nashik delivery",
            own_addresses={"orders@boxfactory.example"},
            received_at=datetime(2026, 12, 28, 4, 30, tzinfo=timezone.utc),
            message_id="<feas-fail-1@test>",
        )
        payload = ExtractedOrderPayload(
            intent="new_order",
            items=[ExtractedOrderItem(product_description="pizza box", quantity=500)],
            due_date=date(2027, 1, 7),
            delivery_city="Nashik",
        )
        with self.Session() as db:
            with patch(
                "app.services.intake_pipeline.run_feasibility_check",
                side_effect=RuntimeError("boom"),
            ):
                msg, _ = process_incoming_email(
                    db, mail, settings,
                    extractor_fn=lambda *_: payload,
                    reply_fn=lambda *args: replies.append(args),
                )
            self.assertEqual(msg.status, "processed_order")
            self.assertIsNotNone(msg.order_id)
            order = db.get(Order, msg.order_id)
            # Task 5: auto-draft quotation moves finalized order to awaiting_approval
            self.assertEqual(order.status, OrderStatus.AWAITING_APPROVAL.value)
            self.assertEqual(len(replies), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
