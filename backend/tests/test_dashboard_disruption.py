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

from app.config import Settings
from app.database import Base
from app.models import (
    Customer,
    CustomerDelayNotification,
    DisruptionSimulation,
    Inventory,
    Order,
    OrderItem,
    OrderStatus,
    OrderSupplierRecommendation,
    Product,
    PurchaseOrder,
    RawMaterial,
    Supplier,
    SupplierMaterial,
)
from app.routers.dashboard import _serialize_payload
from tests.fixtures import seed_test_fixtures
from app.services import quotation_pdf as quotation_pdf_mod
from app.services.dashboard import compute_order_risk, get_dashboard_data
from app.services.disruption import (
    DisruptionConflictError,
    apply_simulation,
    approve_and_send_delay_notification,
    reset_simulation,
    simulate_po_delay,
)
from app.services.email_templates import render_customer_delay_email
from app.services.feasibility import get_today_ist, run_feasibility_check
from app.services.fulfillment import execute_order_fulfillment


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


class TestDashboardAndDisruption(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.pdf_patch = patch.object(quotation_pdf_mod, "QUOTATIONS_DIR", Path(self.tmpdir.name))
        self.pdf_patch.start()
        db_path = Path(self.tmpdir.name) / "test_dash.db"
        self.engine = create_engine(
            f"sqlite:///{db_path.as_posix()}",
            connect_args={"check_same_thread": False},
            future=True,
        )

        @event.listens_for(self.engine, "connect")
        def _fk(conn, _rec):
            cur = conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

        Base.metadata.create_all(bind=self.engine)
        self.Session = sessionmaker(bind=self.engine, autoflush=False, autocommit=False, future=True)
        self.db = self.Session()
        seed_test_fixtures(self.db)
        self.settings = make_settings()
        self.today = get_today_ist("Asia/Kolkata")
        for o in self.db.scalars(select(Order)).all():
            o.status = OrderStatus.DELIVERED.value
        self.db.commit()

    def tearDown(self) -> None:
        self.db.close()
        self.engine.dispose()
        self.pdf_patch.stop()
        self.tmpdir.cleanup()

    def _prep_short_kl230_order(self, order_number: str, due_days: int = 12) -> tuple[Order, PurchaseOrder]:
        kl230 = self.db.scalars(
            select(RawMaterial).where(RawMaterial.code == "RM-COCO")
        ).one()
        inv_kl = self.db.scalars(
            select(Inventory).where(
                Inventory.item_type == "raw_material",
                Inventory.raw_material_id == kl230.id,
            )
        ).one()
        inv_kl.quantity_on_hand = Decimal("0.0000")
        inv_kl.quantity_reserved = Decimal("0.0000")

        prod = self.db.scalars(select(Product).where(Product.sku == "GL-HO-200")).one()
        fg = self.db.scalars(
            select(Inventory).where(Inventory.item_type == "product", Inventory.product_id == prod.id)
        ).one()
        fg.quantity_on_hand = Decimal("0.0000")
        fg.quantity_reserved = Decimal("0.0000")

        for code in ("RM-ALOE", "RM-NEEM", "RM-FRAG", "RM-BTL", "RM-CTN", "RM-LBL"):
            rm = self.db.scalars(select(RawMaterial).where(RawMaterial.code == code)).one()
            r_inv = self.db.scalars(
                select(Inventory).where(
                    Inventory.item_type == "raw_material",
                    Inventory.raw_material_id == rm.id,
                )
            ).one()
            r_inv.quantity_on_hand = Decimal("50000.0000")
            r_inv.quantity_reserved = Decimal("0.0000")

        cust = self.db.scalars(select(Customer)).first()
        order = Order(
            order_number=order_number,
            customer_id=cust.id,
            order_date=self.today,
            due_date=self.today + timedelta(days=due_days),
            delivery_city="Pune",
            delivery_city_source="extracted",
            status=OrderStatus.ACCEPTED.value,
            priority="normal",
            total_amount=prod.unit_price * Decimal(100),
            items=[
                OrderItem(
                    product_id=prod.id,
                    quantity=100,
                    unit_price=prod.unit_price,
                    line_total=prod.unit_price * Decimal(100),
                )
            ],
        )
        self.db.add(order)
        self.db.commit()
        run_feasibility_check(self.db, order.id, reference_date=self.today)
        execute_order_fulfillment(self.db, order.id, settings=self.settings, reference_date=self.today)
        po = self.db.scalars(select(PurchaseOrder).where(PurchaseOrder.order_id == order.id)).one()
        return order, po

    def test_risk_levels_low_medium_high(self) -> None:
        cust = self.db.scalars(select(Customer)).first()
        prod = self.db.scalars(select(Product).where(Product.sku == "GL-NS-100")).one()

        # Low risk: plenty of buffer, no shortage
        low_ord = Order(
            order_number="ORD-RISK-LOW",
            customer_id=cust.id,
            order_date=self.today,
            due_date=self.today + timedelta(days=15),
            delivery_city="Pune",
            status=OrderStatus.RECEIVED.value,
            total_amount=prod.unit_price * 50,
            items=[OrderItem(product_id=prod.id, quantity=50, unit_price=prod.unit_price, line_total=prod.unit_price * 50)],
        )
        # Medium risk: tight 1-day buffer
        med_ord = Order(
            order_number="ORD-RISK-MED",
            customer_id=cust.id,
            order_date=self.today,
            due_date=self.today + timedelta(days=1),
            delivery_city="Pune",
            status=OrderStatus.RECEIVED.value,
            total_amount=prod.unit_price * 50,
            items=[OrderItem(product_id=prod.id, quantity=50, unit_price=prod.unit_price, line_total=prod.unit_price * 50)],
        )
        # High risk: past due date
        high_ord = Order(
            order_number="ORD-RISK-HIGH",
            customer_id=cust.id,
            order_date=self.today,
            due_date=self.today - timedelta(days=2),
            delivery_city="Pune",
            status=OrderStatus.RECEIVED.value,
            total_amount=prod.unit_price * 50,
            items=[OrderItem(product_id=prod.id, quantity=50, unit_price=prod.unit_price, line_total=prod.unit_price * 50)],
        )
        self.db.add_all([low_ord, med_ord, high_ord])
        self.db.commit()

        r_low = compute_order_risk(self.db, low_ord, today=self.today, settings=self.settings)
        r_med = compute_order_risk(self.db, med_ord, today=self.today, settings=self.settings)
        r_high = compute_order_risk(self.db, high_ord, today=self.today, settings=self.settings)

        self.assertEqual(r_low["level"], "Low")
        self.assertEqual(r_med["level"], "Medium")
        self.assertEqual(r_high["level"], "High")
        self.assertIn("Past target", r_high["summary"])

    def test_keep_delayed_supplier_when_still_meets_quoted_date_even_if_alt_cheaper(self) -> None:
        order, po = self._prep_short_kl230_order("ORD-KEEP-MEETS", due_days=30)
        # Make an alternative supplier super cheap & fast
        kl230 = self.db.scalars(select(RawMaterial).where(RawMaterial.code == "RM-COCO")).one()
        alt_sm = self.db.scalars(
            select(SupplierMaterial).where(
                SupplierMaterial.raw_material_id == kl230.id,
                SupplierMaterial.supplier_id != po.supplier_id,
            )
        ).first()
        alt_sm.unit_cost = Decimal("1.00")
        alt_sm.lead_time_days = 1
        self.db.commit()

        # Delay by 1 day — still well before due_days=30!
        sim = simulate_po_delay(self.db, po.id, extra_delay_days=1, settings=self.settings, reference_date=self.today)
        self.assertEqual(sim["new_plan"]["strategy"], "keep_delayed")
        self.assertTrue(sim["new_plan"]["keep_delayed_meets_quoted_date"])
        self.assertIn("Keep", sim["recommendation_text"])

    def test_delay_with_better_supplier_dashboard_alert_apply_override_and_reset(self) -> None:
        order, po = self._prep_short_kl230_order("ORD-SWITCH-ALT", due_days=12)
        orig_po_num = po.po_number
        orig_sup_id = po.supplier_id
        # Mark original PO as simulated to verify cancellation_needed path
        po.status = "simulated"
        self.db.commit()

        # Make another supplier clearly faster so it meets due_days=12 when original PO is delayed +10d
        kl230 = self.db.scalars(select(RawMaterial).where(RawMaterial.code == "RM-COCO")).one()
        alt_sm = self.db.scalars(
            select(SupplierMaterial).where(
                SupplierMaterial.raw_material_id == kl230.id,
                SupplierMaterial.supplier_id != orig_sup_id,
            )
        ).first()
        alt_sm.lead_time_days = 1
        alt_sm.unit_cost = Decimal("95.00")
        self.db.commit()

        # 1. Simulate (strictly read-only on live PO)
        sim = simulate_po_delay(self.db, po.id, extra_delay_days=10, settings=self.settings, reference_date=self.today)
        self.assertEqual(sim["status"], "preview")
        self.assertEqual(sim["new_plan"]["strategy"], "switch")
        self.db.refresh(po)
        self.assertEqual(po.status, "simulated")

        # 2. Dashboard shows pending simulation alert & marks order at risk with "Review plan"
        dash = _serialize_payload(get_dashboard_data(self.db, settings=self.settings, reference_date=self.today))
        self.assertEqual(len(dash["active_simulations"]), 1)
        self.assertTrue(dash["active_simulations"][0]["link"].endswith(f"order={order.id}"))
        action_labels = [a["action_label"] for a in dash["needs_action"]]
        self.assertIn("Review plan", action_labels)
        risk_row = next(r for r in dash["orders_at_risk"] if r["order_id"] == order.id)
        self.assertTrue(risk_row["has_pending_simulation"])
        self.assertIn(risk_row["risk_level"], {"Medium", "High"})

        # 3. Apply new plan -> marks simulated PO cancellation_needed, creates replacement draft PO, saves override
        applied = apply_simulation(self.db, sim["id"], settings=self.settings, reference_date=self.today)
        self.assertEqual(applied["simulation"]["status"], "applied")
        self.db.refresh(po)
        self.assertEqual(po.status, "cancellation_needed")

        all_pos = self.db.scalars(select(PurchaseOrder).where(PurchaseOrder.order_id == order.id)).all()
        self.assertEqual(len(all_pos), 2)
        repl_po = next(p for p in all_pos if p.id != po.id)
        self.assertEqual(repl_po.status, "draft")
        self.assertEqual(repl_po.supplier_id, alt_sm.supplier_id)

        # Double-click Apply -> 409 conflict
        with self.assertRaises(DisruptionConflictError):
            apply_simulation(self.db, sim["id"], settings=self.settings, reference_date=self.today)

        # Re-check keeps the saved override (never reverts!) and fulfillment creates NO duplicate POs
        run_feasibility_check(self.db, order.id, reference_date=self.today)
        latest_rec = self.db.scalars(
            select(OrderSupplierRecommendation)
            .where(OrderSupplierRecommendation.order_id == order.id)
            .order_by(OrderSupplierRecommendation.id.desc())
        ).first()
        self.assertEqual(latest_rec.overrides_json.get("RM-COCO"), alt_sm.supplier_id)

        execute_order_fulfillment(self.db, order.id, settings=self.settings, reference_date=self.today)
        all_pos_after = self.db.scalars(select(PurchaseOrder).where(PurchaseOrder.order_id == order.id)).all()
        self.assertEqual(len(all_pos_after), 2)

        # 4. Reset restores simulated PO, removes replacement draft PO, and removes override
        reset_res = reset_simulation(self.db, sim["id"], settings=self.settings, reference_date=self.today)
        self.assertEqual(reset_res["simulation"]["status"], "reset")
        self.db.refresh(po)
        self.assertEqual(po.status, "simulated")
        self.assertEqual(po.po_number, orig_po_num)
        remaining_pos = self.db.scalars(select(PurchaseOrder).where(PurchaseOrder.order_id == order.id)).all()
        self.assertEqual(len(remaining_pos), 1)
        latest_rec_after = self.db.scalars(
            select(OrderSupplierRecommendation)
            .where(OrderSupplierRecommendation.order_id == order.id)
            .order_by(OrderSupplierRecommendation.id.desc())
        ).first()
        self.assertNotIn("RM-COCO", latest_rec_after.overrides_json or {})

        # Double-click Reset -> 409 conflict
        with self.assertRaises(DisruptionConflictError):
            reset_simulation(self.db, sim["id"], settings=self.settings, reference_date=self.today)

    def test_delay_no_better_supplier_creates_delay_mail_and_reset_warns_after_send(self) -> None:
        order, po = self._prep_short_kl230_order("ORD-NO-ALT", due_days=8)
        # Make all alternative suppliers super slow so none beats delayed supplier
        kl230 = self.db.scalars(select(RawMaterial).where(RawMaterial.code == "RM-COCO")).one()
        for sm in self.db.scalars(
            select(SupplierMaterial).where(
                SupplierMaterial.raw_material_id == kl230.id,
                SupplierMaterial.supplier_id != po.supplier_id,
            )
        ).all():
            sm.lead_time_days = 60
        self.db.commit()

        sim = simulate_po_delay(self.db, po.id, extra_delay_days=15, settings=self.settings, reference_date=self.today)
        self.assertEqual(sim["new_plan"]["strategy"], "keep_delayed")
        self.assertFalse(sim["new_plan"]["meets_quoted_date"])

        # Apply -> creates draft customer delay mail (not sent yet)
        applied = apply_simulation(self.db, sim["id"], settings=self.settings, reference_date=self.today)
        dn_info = applied["delay_notification"]
        self.assertIsNotNone(dn_info)
        self.assertEqual(dn_info["status"], "draft")

        # HTML escaping & plain-text fallback
        plain, html_body = render_customer_delay_email(
            settings=self.settings,
            customer_name="<script>alert(1)</script>",
            order_number=order.order_number,
            quoted_delivery_date=dn_info["quoted_delivery_date"],
            revised_delivery_date=dn_info["revised_delivery_date"],
            delay_days=dn_info["delay_days"],
            reason="Supplier delay & force majeure",
        )
        self.assertNotIn("<script>", html_body)
        self.assertIn("&lt;script&gt;", html_body)
        self.assertIn(order.order_number, plain)

        # Approve & send with .example guard -> recorded as simulated (not emailed)
        sent_dn = approve_and_send_delay_notification(
            self.db, dn_info["id"], settings=self.settings
        )
        self.assertEqual(sent_dn["status"], "simulated")

        # Double-click send -> 409 conflict
        with self.assertRaises(DisruptionConflictError):
            approve_and_send_delay_notification(self.db, dn_info["id"], settings=self.settings)

        # Reset after delay mail already sent -> must WARN that email cannot be taken back!
        reset_res = reset_simulation(self.db, sim["id"], settings=self.settings, reference_date=self.today)
        warn_text = "\n".join(reset_res["warnings"])
        self.assertIn("cannot be taken back", warn_text)


if __name__ == "__main__":
    unittest.main()
