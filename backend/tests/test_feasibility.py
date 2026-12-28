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
from app.services import quotation_pdf as quotation_pdf_mod
from app.services.email_client import build_parsed_email_from_paste
from app.services.extractor import ExtractedOrderItem, ExtractedOrderPayload
from app.services.feasibility import get_today_ist, run_feasibility_check
from app.services.intake_pipeline import process_incoming_email
from tests.fixtures import make_wellness_settings, seed_test_fixtures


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
            seed_test_fixtures(db)

    def tearDown(self) -> None:
        self.engine.dispose()
        self._pdf_patch.stop()
        self._tmpdir.cleanup()

    def _create_order(self, db, sku: str, qty: int, due_date: date, city: str = "Nashik", order_number: str = "ORD-TEST-1", ref_today: date | None = None) -> Order:
        today = ref_today or get_today_ist()
        cust = db.scalars(select(Customer)).first()
        prod = db.scalars(select(Product).where(Product.sku == sku)).one()
        order = Order(
            order_number=order_number,
            customer_id=cust.id,
            order_date=today,
            due_date=due_date,
            delivery_city=city,
            delivery_city_source="extracted",
            status=OrderStatus.RECEIVED.value,
            priority="normal",
            total_amount=prod.unit_price * Decimal(qty),
            items=[OrderItem(product_id=prod.id, quantity=qty, unit_price=prod.unit_price, line_total=prod.unit_price * Decimal(qty))],
        )
        db.add(order)
        db.commit()
        db.refresh(order)
        return order

    def test_from_stock_small_order_does_not_reserve_inventory(self):
        with self.Session() as db:
            order = db.scalars(select(Order).where(Order.order_number == "ORD-TEST-SMALL")).one()
            prod = db.scalars(select(Product).where(Product.sku == "GL-NS-100")).one()
            inv_before = db.scalars(select(Inventory).where(Inventory.product_id == prod.id)).one()
            res_before = inv_before.quantity_reserved
            oh_before = inv_before.quantity_on_hand

            check = run_feasibility_check(db, order.id)
            self.assertEqual(check.result, "FROM_STOCK")
            self.assertEqual(check.details_json["total_stock_used"], 50)
            self.assertEqual(check.details_json["total_to_produce"], 0)
            db.refresh(inv_before)
            self.assertEqual(inv_before.quantity_on_hand, oh_before)
            self.assertEqual(inv_before.quantity_reserved, res_before)

    def test_medium_order_can_produce_on_every_weekday(self):
        monday = date(2026, 12, 28)
        with self.Session() as db:
            for offset in range(7):
                sim_today = monday + timedelta(days=offset)
                order = self._create_order(db, sku="GL-HS-200", qty=200, due_date=sim_today + timedelta(days=10), city="Nashik", order_number=f"ORD-WD-{offset}", ref_today=sim_today)
                check = run_feasibility_check(db, order.id, reference_date=sim_today)
                self.assertEqual(check.result, "CAN_PRODUCE", f"Failed on {sim_today}: {check.summary}")
                self.assertEqual(check.details_json["total_stock_used"], 80)
                self.assertEqual(check.details_json["total_to_produce"], 120)
                tl = check.details_json["timeline"]
                self.assertEqual(len(tl), 3)
                self.assertGreater(date.fromisoformat(tl[1]["start_date"]), date.fromisoformat(tl[0]["end_date"]))
                self.assertGreater(date.fromisoformat(tl[2]["start_date"]), date.fromisoformat(tl[1]["end_date"]))

    def test_material_shortage_exact_waste_and_assuming_label(self):
        with self.Session() as db:
            order = db.scalars(select(Order).where(Order.order_number == "ORD-TEST-BIG")).one()
            check = run_feasibility_check(db, order.id)
            self.assertEqual(check.result, "MATERIAL_SHORTAGE")
            self.assertEqual(check.details_json["dates_note"], "assuming material is available")
            self.assertIn("assuming material is available", check.summary.lower())
            # Summary shows plain material name (NOT RM- code)
            self.assertNotIn("RM-", check.summary)

            prod = db.scalars(select(Product).where(Product.sku == "GL-HO-200")).one()
            rm = db.scalars(select(RawMaterial).where(RawMaterial.code == "RM-COCO")).one()
            bom = db.scalars(select(BillOfMaterial).where(BillOfMaterial.product_id == prod.id, BillOfMaterial.raw_material_id == rm.id)).one()
            expected_gross = (Decimal(1920) * bom.quantity_per_unit * (Decimal("1") + bom.waste_factor_pct / Decimal("100"))).quantize(Decimal("0.0001"))
            mat_row = next(m for m in check.details_json["materials"] if m["code"] == "RM-COCO")
            self.assertEqual(Decimal(mat_row["needed"]), expected_gross)

    def test_capacity_shortage_busy_machine_and_no_booking_mutation(self):
        today = get_today_ist()
        with self.Session() as db:
            fill = db.scalars(select(Machine).where(Machine.code == "MCH-FILL-01")).one()
            existing_order = db.scalars(select(Order)).first()
            for d in range(5):
                db.add(MachineBooking(machine_id=fill.id, order_id=existing_order.id, date=today + timedelta(days=d), booked_units=fill.daily_capacity_units))
            db.commit()
            bookings_before = len(db.scalars(select(MachineBooking)).all())

            order = self._create_order(db, sku="GL-HS-200", qty=200, due_date=today + timedelta(days=4), city="Nashik", order_number="ORD-BUSY-1", ref_today=today)
            check = run_feasibility_check(db, order.id, reference_date=today)
            self.assertEqual(check.result, "CAPACITY_SHORTAGE")
            self.assertIn("capacity", check.summary.lower())
            self.assertEqual(len(db.scalars(select(MachineBooking)).all()), bookings_before)

    def test_transit_time_exceeds_due_date_named_in_summary(self):
        today = get_today_ist()
        with self.Session() as db:
            order = self._create_order(db, sku="GL-HS-200", qty=200, due_date=today + timedelta(days=3), city="Nashik", order_number="ORD-TRANSIT-1", ref_today=today)
            check = run_feasibility_check(db, order.id, reference_date=today)
            self.assertEqual(check.result, "CAPACITY_SHORTAGE")
            self.assertIn("transit_time_exceeds_due_date", check.reasons)

    def test_offline_machine_named_in_summary(self):
        today = get_today_ist()
        with self.Session() as db:
            fill = db.scalars(select(Machine).where(Machine.code == "MCH-FILL-01")).one()
            fill.status = "offline"
            db.commit()

            order = self._create_order(db, sku="GL-HS-200", qty=200, due_date=today + timedelta(days=10), city="Nashik", order_number="ORD-OFF-1", ref_today=today)
            check = run_feasibility_check(db, order.id, reference_date=today)
            self.assertEqual(check.result, "CAPACITY_SHORTAGE")
            self.assertIn("Filling & Moulding Line", check.summary)
            self.assertNotIn("MCH-FILL-01", check.summary)

    def test_past_due_date_even_if_from_stock(self):
        today = get_today_ist()
        with self.Session() as db:
            order = self._create_order(db, sku="GL-NS-100", qty=50, due_date=today - timedelta(days=2), city="Pune", order_number="ORD-PAST-1", ref_today=today)
            check = run_feasibility_check(db, order.id, reference_date=today)
            self.assertEqual(check.result, "CAPACITY_SHORTAGE")
            self.assertIn("due_date_in_past", check.reasons)

    def test_combined_material_and_capacity_shortage_lists_all_reasons(self):
        today = get_today_ist()
        with self.Session() as db:
            pack = db.scalars(select(Machine).where(Machine.code == "MCH-PACK-01")).one()
            pack.status = "maintenance"
            db.commit()

            order = db.scalars(select(Order).where(Order.order_number == "ORD-TEST-BIG")).one()
            check = run_feasibility_check(db, order.id, reference_date=today)
            self.assertEqual(check.result, "MATERIAL_SHORTAGE")
            self.assertIn("MATERIAL_SHORTAGE", check.reasons)
            self.assertIn("CAPACITY_SHORTAGE", check.reasons)

    def test_reserved_stock_respected_for_finished_goods(self):
        today = get_today_ist()
        with self.Session() as db:
            prod = db.scalars(select(Product).where(Product.sku == "GL-HS-200")).one()
            inv = db.scalars(select(Inventory).where(Inventory.product_id == prod.id)).one()
            inv.quantity_on_hand = Decimal("100.0000")
            inv.quantity_reserved = Decimal("60.0000")
            db.commit()

            order = self._create_order(db, sku="GL-HS-200", qty=120, due_date=today + timedelta(days=10), city="Pune", order_number="ORD-RES-1", ref_today=today)
            check = run_feasibility_check(db, order.id, reference_date=today)
            self.assertEqual(check.result, "CAN_PRODUCE")
            self.assertEqual(check.details_json["total_stock_used"], 40)
            self.assertEqual(check.details_json["total_to_produce"], 80)

    def test_intake_not_broken_if_feasibility_raises(self):
        settings = make_wellness_settings(demo_mode=True)
        replies = []
        mail = build_parsed_email_from_paste(
            sender_email="guest@nashik.example",
            subject="Wellness order",
            body="200 shampoo aur 100 neem soap, 10 din mein, Nashik delivery",
            own_addresses=settings.own_addresses,
            received_at=datetime(2026, 12, 28, 4, 30, tzinfo=timezone.utc),
            message_id="<feas-fail-1@test>",
        )
        payload = ExtractedOrderPayload(
            intent="new_order",
            items=[
                ExtractedOrderItem(product_description="shampoo", quantity=200),
                ExtractedOrderItem(product_description="neem soap", quantity=100),
            ],
            due_date=date(2027, 1, 7),
            delivery_city="Nashik",
        )
        with self.Session() as db:
            with patch("app.services.intake_pipeline.run_feasibility_check", side_effect=RuntimeError("boom")):
                msg, _ = process_incoming_email(
                    db, mail, settings,
                    extractor_fn=lambda *_: payload,
                    reply_fn=lambda *args: replies.append(args),
                )
            self.assertEqual(msg.status, "processed_order")
            self.assertEqual(db.get(Order, msg.order_id).status, OrderStatus.AWAITING_APPROVAL.value)
            self.assertEqual(len(replies), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
