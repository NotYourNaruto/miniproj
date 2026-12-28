from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import date, timedelta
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
    Customer,
    Inventory,
    MachineBooking,
    Order,
    OrderItem,
    OrderStatus,
    Product,
    RawMaterial,
    Supplier,
    SupplierMaterial,
)
from app.services import quotation_pdf as quotation_pdf_mod
from app.services.feasibility import get_today_ist, run_feasibility_check
from app.services.supplier_selection import run_supplier_selection
from tests.fixtures import make_wellness_settings, seed_test_fixtures


class SupplierSelectionTests(unittest.TestCase):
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

    def test_cheapest_supplier_rejected_on_big_order_and_multiple_shortages_sync(self):
        today = get_today_ist()
        with self.Session() as db:
            order = db.scalars(select(Order).where(Order.order_number == "ORD-TEST-BIG")).one()
            check = run_feasibility_check(db, order.id, reference_date=today)
            self.assertEqual(check.result, "MATERIAL_SHORTAGE")

            rec = run_supplier_selection(db, order.id, feasibility_check_id=check.id, reference_date=today)
            self.assertEqual(rec.status, "RECOMMENDED")
            self.assertTrue(rec.meets_due_date)
            self.assertIsInstance(rec.total_purchase_cost, Decimal)

            self.assertGreaterEqual(len(rec.details_json["materials"]), 2)
            selected_arrivals = [
                date.fromisoformat(opt["arrival_date"])
                for mat in rec.details_json["materials"]
                for opt in mat["options"]
                if opt["is_selected"]
            ]
            self.assertEqual(rec.all_materials_arrival_date, max(selected_arrivals))

            coco = next(m for m in rec.details_json["materials"] if m["code"] == "RM-COCO")
            econ = next(o for o in coco["options"] if o["supplier_name"] == "Economy Herbs Supply")
            self.assertTrue(econ["is_rejected"])
            self.assertIn("missing due date", econ["reject_reason"])
            self.assertIn("Economy Herbs Supply", coco["explanation"])
            self.assertFalse(next(o for o in coco["options"] if o["is_selected"])["is_rejected"])

    def test_moq_enforced_with_decimal_total_cost(self):
        today = get_today_ist()
        with self.Session() as db:
            inv = db.scalars(
                select(Inventory)
                .join(RawMaterial, Inventory.raw_material_id == RawMaterial.id)
                .where(RawMaterial.code == "RM-NEEM")
            ).one()
            inv.quantity_on_hand = Decimal("31.0000")
            inv.quantity_reserved = Decimal("30.0000")
            db.commit()

            cust = db.scalars(select(Customer)).first()
            prod = db.scalars(select(Product).where(Product.sku == "GL-HS-200")).one()
            order = Order(
                order_number="ORD-MOQ-1",
                customer_id=cust.id,
                order_date=today,
                due_date=today + timedelta(days=12),
                delivery_city="Pune",
                delivery_city_source="extracted",
                status=OrderStatus.RECEIVED.value,
                priority="normal",
                total_amount=prod.unit_price * Decimal(500),
                items=[OrderItem(product_id=prod.id, quantity=500, unit_price=prod.unit_price, line_total=prod.unit_price * Decimal(500))],
            )
            db.add(order)
            db.commit()

            check = run_feasibility_check(db, order.id, reference_date=today, trigger_supplier_selection=False)
            rec = run_supplier_selection(db, order.id, feasibility_check_id=check.id, reference_date=today)
            neem = next(m for m in rec.details_json["materials"] if m["code"] == "RM-NEEM")
            for opt in neem["options"]:
                expected_qty = max(Decimal(neem["shortage"]), Decimal(opt["moq"]))
                self.assertEqual(Decimal(opt["purchase_qty"]), expected_qty)
                self.assertEqual(
                    Decimal(opt["total_cost"]),
                    (expected_qty * Decimal(opt["unit_cost"])).quantize(Decimal("0.01")),
                )

    def test_no_supplier_in_time_suggests_earliest_delivery(self):
        today = get_today_ist()
        with self.Session() as db:
            order = db.scalars(select(Order).where(Order.order_number == "ORD-TEST-BIG")).one()
            order.due_date = today + timedelta(days=3)
            db.commit()

            check = run_feasibility_check(db, order.id, reference_date=today, trigger_supplier_selection=False)
            rec = run_supplier_selection(db, order.id, feasibility_check_id=check.id, reference_date=today)
            self.assertEqual(rec.status, "NO_SUPPLIER_IN_TIME")
            self.assertFalse(rec.meets_due_date)
            self.assertIsNotNone(rec.earliest_possible_delivery_date)
            self.assertEqual(rec.suggested_due_date, rec.earliest_possible_delivery_date)
            self.assertIn("earliest possible delivery", rec.details_json["suggestion"].lower())

    def test_single_supplier_and_exact_tie_no_divide_by_zero(self):
        today = get_today_ist()
        with self.Session() as db:
            rm = db.scalars(select(RawMaterial).where(RawMaterial.code == "RM-COCO")).one()
            sms = db.scalars(select(SupplierMaterial).where(SupplierMaterial.raw_material_id == rm.id)).all()
            s1, s2 = sms[0], sms[1]
            db.delete(sms[2])
            for s in (s1, s2):
                s.unit_cost = Decimal("50.00")
                s.lead_time_days = 4
                s.min_order_qty = Decimal("100.0000")
                s.supplier.reliability_score = Decimal("4.50")
            db.commit()

            order = db.scalars(select(Order).where(Order.order_number == "ORD-TEST-BIG")).one()
            check = run_feasibility_check(db, order.id, reference_date=today, trigger_supplier_selection=False)
            rec = run_supplier_selection(
                db, order.id, feasibility_check_id=check.id, settings=make_wellness_settings(), reference_date=today
            )
            coco = next(m for m in rec.details_json["materials"] if m["code"] == "RM-COCO")
            self.assertEqual(coco["recommended_supplier_id"], min(s1.supplier_id, s2.supplier_id))
            self.assertEqual(coco["options"][0]["score"], coco["options"][1]["score"])

            db.delete(s2)
            db.commit()
            rec_single = run_supplier_selection(
                db, order.id, feasibility_check_id=check.id, settings=make_wellness_settings(), reference_date=today
            )
            coco_single = next(m for m in rec_single.details_json["materials"] if m["code"] == "RM-COCO")
            self.assertEqual(len(coco_single["options"]), 1)
            self.assertEqual(coco_single["options"][0]["score"], "0.9800")

    def test_manual_override_to_late_supplier_warns_and_survives_recheck_until_reset(self):
        today = get_today_ist()
        with self.Session() as db:
            order = db.scalars(select(Order).where(Order.order_number == "ORD-TEST-BIG")).one()
            check = run_feasibility_check(db, order.id, reference_date=today)
            initial_rec = run_supplier_selection(db, order.id, feasibility_check_id=check.id, reference_date=today)

            econ = db.scalars(select(Supplier).where(Supplier.name == "Economy Herbs Supply")).one()
            ov_rec = run_supplier_selection(
                db, order.id, feasibility_check_id=check.id,
                overrides={"RM-COCO": econ.id}, reference_date=today,
            )
            self.assertEqual(ov_rec.status, "OVERRIDDEN")
            self.assertFalse(ov_rec.meets_due_date)
            self.assertIsNone(ov_rec.suggested_due_date)
            self.assertEqual(ov_rec.details_json["suggestion"], "Reset to Recommended to meet the due date.")
            self.assertGreater(len(ov_rec.details_json["warnings"]), 0)
            self.assertNotEqual(ov_rec.total_purchase_cost, initial_rec.total_purchase_cost)

            check2 = run_feasibility_check(db, order.id, reference_date=today)
            preserved = db.scalars(select(Order).where(Order.id == order.id)).one().supplier_recommendations[0]
            self.assertEqual(preserved.status, "OVERRIDDEN")
            self.assertEqual(preserved.overrides_json, {"RM-COCO": econ.id})

            reset_rec = run_supplier_selection(
                db, order.id, feasibility_check_id=check2.id,
                overrides={}, reference_date=today,
            )
            self.assertEqual(reset_rec.status, "RECOMMENDED")
            self.assertTrue(reset_rec.meets_due_date)

    def test_supplier_failure_does_not_break_feasibility_or_mutate_bookings(self):
        today = get_today_ist()
        with self.Session() as db:
            bookings_before = len(db.scalars(select(MachineBooking)).all())
            order = db.scalars(select(Order).where(Order.order_number == "ORD-TEST-BIG")).one()
            with patch(
                "app.services.supplier_selection.run_supplier_selection",
                side_effect=RuntimeError("supplier boom"),
            ):
                check = run_feasibility_check(db, order.id, reference_date=today)
            self.assertEqual(check.result, "MATERIAL_SHORTAGE")
            self.assertEqual(len(db.scalars(select(MachineBooking)).all()), bookings_before)


if __name__ == "__main__":
    unittest.main(verbosity=2)
