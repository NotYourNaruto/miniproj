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
    Inventory,
    InventoryReservation,
    Order,
    OrderItem,
    OrderStatus,
    Product,
    PurchaseOrder,
    Quotation,
    RawMaterial,
    StockMovement,
    Supplier,
    SupplierMaterial,
)
from app.routers.inventory import _serialize_payload
from tests.fixtures import seed_test_fixtures
from app.services import quotation_pdf as quotation_pdf_mod
from app.services.feasibility import get_today_ist, run_feasibility_check
from app.services.fulfillment import (
    dispatch_order_and_create_tax_invoice,
    execute_order_fulfillment,
    receive_po_and_recheck,
)
from app.services.inventory import (
    add_stock,
    adjust_stock,
    get_inventory_summary,
    list_inventory_items,
    list_stock_movements,
    list_supplier_materials,
)
from app.services.quotations import create_or_refresh_draft_quotation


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


class TestInventoryTask7(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.pdf_patch = patch.object(quotation_pdf_mod, "QUOTATIONS_DIR", Path(self.tmpdir.name))
        self.pdf_patch.start()
        db_path = Path(self.tmpdir.name) / "test_inv.db"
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

    def _close_seeded_orders(self) -> None:
        for ord_obj in self.db.scalars(select(Order)).all():
            ord_obj.status = OrderStatus.DELIVERED.value
        self.db.commit()

    def tearDown(self) -> None:
        self.db.close()
        self.engine.dispose()
        self.pdf_patch.stop()
        self.tmpdir.cleanup()

    def _get_rm_inv(self, code: str) -> Inventory:
        rm = self.db.scalars(select(RawMaterial).where(RawMaterial.code == code)).one()
        return self.db.scalars(
            select(Inventory).where(
                Inventory.item_type == "raw_material",
                Inventory.raw_material_id == rm.id,
            )
        ).one()

    def _get_prod_inv(self, sku: str) -> Inventory:
        prod = self.db.scalars(select(Product).where(Product.sku == sku)).one()
        return self.db.scalars(
            select(Inventory).where(
                Inventory.item_type == "product",
                Inventory.product_id == prod.id,
            )
        ).one()

    def _create_order(
        self,
        order_number: str,
        sku: str,
        qty: int,
        due_days: int,
        status: OrderStatus = OrderStatus.ACCEPTED,
    ) -> Order:
        cust = self.db.scalars(select(Customer)).first()
        prod = self.db.scalars(select(Product).where(Product.sku == sku)).one()
        order = Order(
            order_number=order_number,
            customer_id=cust.id,
            order_date=self.today,
            due_date=self.today + timedelta(days=due_days),
            delivery_city="Pune",
            delivery_city_source="extracted",
            status=status.value,
            priority="normal",
            total_amount=prod.unit_price * Decimal(qty),
            items=[
                OrderItem(
                    product_id=prod.id,
                    quantity=qty,
                    unit_price=prod.unit_price,
                    line_total=prod.unit_price * Decimal(qty),
                )
            ],
        )
        self.db.add(order)
        self.db.commit()
        self.db.refresh(order)
        return order

    def test_summary_and_supplier_catalog(self) -> None:
        rm_inv = self._get_rm_inv("RM-COCO")
        rm_inv.quantity_on_hand = Decimal("10.0000")
        rm_inv.quantity_reserved = Decimal("10.0000")
        fg_inv = self._get_prod_inv("GL-NS-100")
        fg_inv.reorder_level = Decimal("500.0000")
        fg_inv.quantity_on_hand = Decimal("100.0000")
        fg_inv.quantity_reserved = Decimal("0.0000")
        self.db.commit()

        summary = get_inventory_summary(self.db)
        self.assertGreaterEqual(summary["out_of_stock_count"], 1)
        self.assertGreaterEqual(summary["low_stock_count"], 1)
        self.assertEqual(
            summary["raw_materials_count"] + summary["finished_boxes_count"],
            summary["out_of_stock_count"] + summary["low_stock_count"] + summary["in_stock_count"],
        )

        items = list_inventory_items(self.db, item_type="raw_material")
        target = next(i for i in items if i["code"] == "RM-COCO")
        self.assertEqual(target["status"], "out_of_stock")
        self.assertEqual(target["quantity_available"], "0.0000")

        suppliers = list_supplier_materials(self.db)
        self.assertGreater(len(suppliers), 0)
        self.assertIn("unit_cost", suppliers[0])
        self.assertIn("lead_time_days", suppliers[0])
        self.assertIn("min_order_qty", suppliers[0])
        self.assertIn("reliability_score", suppliers[0])

    def test_add_and_adjust_validation_and_history(self) -> None:
        self._close_seeded_orders()
        inv = self._get_rm_inv("RM-ALOE")
        inv.quantity_on_hand = Decimal("500.0000")
        inv.quantity_reserved = Decimal("200.0000")
        self.db.commit()

        # Invalid add: <= 0 and blank reason
        with self.assertRaises(ValueError):
            add_stock(self.db, inventory_id=inv.id, quantity=0, reason="bad")
        with self.assertRaises(ValueError):
            add_stock(self.db, inventory_id=inv.id, quantity=-10, reason="bad")
        with self.assertRaises(ValueError):
            add_stock(self.db, inventory_id=inv.id, quantity=10, reason="   ")

        # Valid add
        res = add_stock(
            self.db,
            inventory_id=inv.id,
            quantity=Decimal("150.5"),
            reason="GRN delivery",
            reference="GRN-99",
            settings=self.settings,
            reference_date=self.today,
        )
        self.assertEqual(res["item"]["quantity_on_hand"], "650.5000")
        self.assertEqual(res["movement"]["movement_type"], "manual_add")
        self.assertEqual(res["movement"]["quantity_change"], "150.5000")
        self.assertEqual(res["movement"]["reference"], "GRN-99")

        # Block negative adjust
        with self.assertRaises(ValueError):
            adjust_stock(self.db, inventory_id=inv.id, new_on_hand=-5, reason="oops")

        # Block below reserved adjust
        with self.assertRaises(ValueError):
            adjust_stock(self.db, inventory_id=inv.id, new_on_hand=150, reason="count")

        # Block blank reason & zero change
        with self.assertRaises(ValueError):
            adjust_stock(self.db, inventory_id=inv.id, new_on_hand=300, reason="  ")
        with self.assertRaises(ValueError):
            adjust_stock(self.db, inventory_id=inv.id, new_on_hand=Decimal("650.5"), reason="same")

        # Valid adjust downward but >= reserved
        adj = adjust_stock(
            self.db,
            inventory_id=inv.id,
            new_on_hand=Decimal("200.0"),
            reason="Damaged reel written off",
            settings=self.settings,
            reference_date=self.today,
        )
        self.assertEqual(adj["item"]["quantity_on_hand"], "200.0000")
        self.assertEqual(adj["item"]["quantity_available"], "0.0000")
        self.assertEqual(adj["movement"]["movement_type"], "manual_adjust")
        self.assertEqual(adj["movement"]["quantity_change"], "-450.5000")

        # UTC Z serialization
        movements = _serialize_payload(list_stock_movements(self.db, inventory_id=inv.id))
        self.assertEqual(len(movements), 2)
        self.assertTrue(movements[0]["created_at"].endswith("Z"))

    def test_two_short_orders_compete_earliest_due_date_first(self) -> None:
        self._close_seeded_orders()
        # Zero out RM-KL230 and finished BOX-DW-5P so both orders need RM-KL230 cleanly
        kl230 = self._get_rm_inv("RM-COCO")
        kl230.quantity_on_hand = Decimal("0.0000")
        kl230.quantity_reserved = Decimal("0.0000")
        dw_fg = self._get_prod_inv("GL-HO-200")
        dw_fg.quantity_on_hand = Decimal("0.0000")
        dw_fg.quantity_reserved = Decimal("0.0000")
        # Ensure other materials are plentiful
        for code in ("RM-ALOE", "RM-NEEM", "RM-FRAG", "RM-BTL", "RM-CTN", "RM-LBL"):
            rm_inv = self._get_rm_inv(code)
            rm_inv.quantity_on_hand = Decimal("50000.0000")
            rm_inv.quantity_reserved = Decimal("0.0000")
        self.db.commit()

        # Create LATER due date order first (id is smaller) and EARLIER due date order second!
        late_order = self._create_order("ORD-COMP-LATE", "GL-HO-200", 100, due_days=14)
        early_order = self._create_order("ORD-COMP-EARLY", "GL-HO-200", 100, due_days=5)

        run_feasibility_check(self.db, late_order.id, reference_date=self.today)
        run_feasibility_check(self.db, early_order.id, reference_date=self.today)
        execute_order_fulfillment(self.db, late_order.id, settings=self.settings, reference_date=self.today)
        execute_order_fulfillment(self.db, early_order.id, settings=self.settings, reference_date=self.today)

        # Find exact RM-COCO need for 100 GL-HO-200
        check = run_feasibility_check(self.db, early_order.id, reference_date=self.today)
        need_each = Decimal(
            str(next(m["needed"] for m in check.details_json["materials"] if m["code"] == "RM-COCO"))
        )

        # Add enough for early_order + 10 kg leftover (not enough for late_order!)
        add_amt = need_each + Decimal("10.0000")
        res = add_stock(
            self.db,
            inventory_id=kl230.id,
            quantity=add_amt,
            reason="Partial mill delivery",
            settings=self.settings,
            reference_date=self.today,
        )

        self.db.refresh(kl230)
        self.assertEqual(kl230.quantity_on_hand, add_amt)
        self.assertEqual(kl230.quantity_reserved, add_amt)  # no over/double reservation

        early_res = self.db.scalars(
            select(InventoryReservation).where(
                InventoryReservation.order_id == early_order.id,
                InventoryReservation.inventory_id == kl230.id,
            )
        ).one()
        late_res = self.db.scalars(
            select(InventoryReservation).where(
                InventoryReservation.order_id == late_order.id,
                InventoryReservation.inventory_id == kl230.id,
            )
        ).one()

        # Earliest due date gets full need; later order gets the 10 kg leftover
        self.assertEqual(early_res.quantity, need_each)
        self.assertEqual(late_res.quantity, Decimal("10.0000"))

        # Early order's draft PO should be cancelled; late order's draft PO updated (smaller qty)
        early_po = self.db.scalars(
            select(PurchaseOrder).where(PurchaseOrder.order_id == early_order.id)
        ).first()
        late_po = self.db.scalars(
            select(PurchaseOrder).where(PurchaseOrder.order_id == late_order.id)
        ).first()
        self.assertIsNotNone(early_po)
        self.assertEqual(early_po.status, "cancelled")
        self.assertIsNotNone(late_po)
        self.assertEqual(late_po.status, "draft")

        # Verify early order flipped from MATERIAL_SHORTAGE to CAN_PRODUCE (or non-MATERIAL_SHORTAGE)
        rechecked_map = {r["order_number"]: r for r in res["rechecked_orders"]}
        self.assertIn("ORD-COMP-EARLY", rechecked_map)
        self.assertNotEqual(rechecked_map["ORD-COMP-EARLY"]["new_result"], "MATERIAL_SHORTAGE")
        self.assertEqual(rechecked_map["ORD-COMP-LATE"]["new_result"], "MATERIAL_SHORTAGE")

    def test_draft_po_cancelled_and_sent_or_simulated_po_and_sent_quote_only_warn(self) -> None:
        self._close_seeded_orders()
        kl230 = self._get_rm_inv("RM-COCO")
        kl230.quantity_on_hand = Decimal("0.0000")
        kl230.quantity_reserved = Decimal("0.0000")
        dw_fg = self._get_prod_inv("GL-HO-200")
        dw_fg.quantity_on_hand = Decimal("0.0000")
        dw_fg.quantity_reserved = Decimal("0.0000")
        for code in ("RM-ALOE", "RM-NEEM", "RM-FRAG", "RM-BTL", "RM-CTN", "RM-LBL"):
            rm_inv = self._get_rm_inv(code)
            rm_inv.quantity_on_hand = Decimal("50000.0000")
            rm_inv.quantity_reserved = Decimal("0.0000")
        self.db.commit()

        # Order 1: draft PO + draft PR (both should be updated/cancelled automatically)
        ord_draft = self._create_order("ORD-PO-DRAFT", "GL-HO-200", 100, due_days=12)
        run_feasibility_check(self.db, ord_draft.id, reference_date=self.today)
        execute_order_fulfillment(self.db, ord_draft.id, settings=self.settings, reference_date=self.today)
        draft_po = self.db.scalars(select(PurchaseOrder).where(PurchaseOrder.order_id == ord_draft.id)).one()
        self.assertEqual(draft_po.status, "draft")

        # Order 2: sent PO + sent quotation (must NOT be modified, must emit warnings)
        ord_sent = self._create_order("ORD-PO-SENT", "GL-HO-200", 100, due_days=15)
        run_feasibility_check(self.db, ord_sent.id, reference_date=self.today)
        qtn_sent = create_or_refresh_draft_quotation(
            self.db, ord_sent.id, settings=self.settings, reference_date=self.today
        )
        qtn_sent.status = "sent"
        ord_sent.status = OrderStatus.ACCEPTED.value
        self.db.commit()
        execute_order_fulfillment(self.db, ord_sent.id, settings=self.settings, reference_date=self.today)
        sent_po = self.db.scalars(select(PurchaseOrder).where(PurchaseOrder.order_id == ord_sent.id)).one()
        sent_po.status = "sent"
        sent_po_orig_total = sent_po.total_amount
        qtn_orig_total = qtn_sent.total_amount
        self.db.commit()

        # Order 3: simulated PO (must NOT be modified, must emit warning)
        ord_sim = self._create_order("ORD-PO-SIM", "GL-HO-200", 100, due_days=18)
        run_feasibility_check(self.db, ord_sim.id, reference_date=self.today)
        execute_order_fulfillment(self.db, ord_sim.id, settings=self.settings, reference_date=self.today)
        sim_po = self.db.scalars(select(PurchaseOrder).where(PurchaseOrder.order_id == ord_sim.id)).one()
        sim_po.status = "simulated"
        sim_po_orig_total = sim_po.total_amount
        self.db.commit()

        # Add plenty of RM-KL230 to cover all three
        res = add_stock(
            self.db,
            inventory_id=kl230.id,
            quantity=Decimal("2000.0000"),
            reason="Bulk restock",
            settings=self.settings,
            reference_date=self.today,
        )

        self.db.refresh(draft_po)
        self.db.refresh(sent_po)
        self.db.refresh(sim_po)
        self.db.refresh(qtn_sent)

        # Draft PO cancelled automatically
        self.assertEqual(draft_po.status, "cancelled")
        # Sent PO, simulated PO, and sent quotation untouched
        self.assertEqual(sent_po.status, "sent")
        self.assertEqual(sent_po.total_amount, sent_po_orig_total)
        self.assertEqual(sim_po.status, "simulated")
        self.assertEqual(sim_po.total_amount, sim_po_orig_total)
        self.assertEqual(qtn_sent.status, "sent")
        self.assertEqual(qtn_sent.total_amount, qtn_orig_total)

        warn_text = "\n".join(res["warnings"])
        self.assertIn(sent_po.po_number, warn_text)
        self.assertIn(sim_po.po_number, warn_text)
        self.assertIn(qtn_sent.quotation_number, warn_text)

    def test_po_received_prioritizes_own_order_and_dispatch_logs_movements(self) -> None:
        self._close_seeded_orders()
        kl230 = self._get_rm_inv("RM-COCO")
        kl230.quantity_on_hand = Decimal("0.0000")
        kl230.quantity_reserved = Decimal("0.0000")
        dw_fg = self._get_prod_inv("GL-HO-200")
        dw_fg.quantity_on_hand = Decimal("0.0000")
        dw_fg.quantity_reserved = Decimal("0.0000")
        for code in ("RM-ALOE", "RM-NEEM", "RM-FRAG", "RM-BTL", "RM-CTN", "RM-LBL"):
            rm_inv = self._get_rm_inv(code)
            rm_inv.quantity_on_hand = Decimal("50000.0000")
            rm_inv.quantity_reserved = Decimal("0.0000")
        self.db.commit()

        # Earlier due order has NO PO receiving yet; LATER due order receives its PO!
        early_ord = self._create_order("ORD-PRIO-EARLY", "GL-HO-200", 100, due_days=5)
        late_ord = self._create_order("ORD-PRIO-LATE", "GL-HO-200", 100, due_days=20)
        run_feasibility_check(self.db, early_ord.id, reference_date=self.today)
        run_feasibility_check(self.db, late_ord.id, reference_date=self.today)
        execute_order_fulfillment(self.db, early_ord.id, settings=self.settings, reference_date=self.today)
        execute_order_fulfillment(self.db, late_ord.id, settings=self.settings, reference_date=self.today)

        late_po = self.db.scalars(select(PurchaseOrder).where(PurchaseOrder.order_id == late_ord.id)).one()
        po, _post = receive_po_and_recheck(
            self.db, late_po.id, settings=self.settings, reference_date=self.today
        )
        self.assertEqual(po.status, "received")

        # Movement logged with po_received and PO reference
        po_mvs = self.db.scalars(
            select(StockMovement).where(
                StockMovement.movement_type == "po_received",
                StockMovement.po_id == late_po.id,
            )
        ).all()
        self.assertGreaterEqual(len(po_mvs), 1)
        self.assertEqual(po_mvs[0].reference, late_po.po_number)
        self.assertEqual(po_mvs[0].order_id, late_ord.id)

        # Late order got its own PO material FIRST!
        late_res = self.db.scalars(
            select(InventoryReservation).where(
                InventoryReservation.order_id == late_ord.id,
                InventoryReservation.inventory_id == kl230.id,
            )
        ).one()
        self.assertGreater(late_res.quantity, Decimal("0"))

        # Dispatch late_ord and verify negative dispatch movements logged
        dispatch_order_and_create_tax_invoice(
            self.db, late_ord.id, settings=self.settings, reference_date=self.today
        )
        disp_mvs = self.db.scalars(
            select(StockMovement).where(
                StockMovement.movement_type == "dispatch",
                StockMovement.order_id == late_ord.id,
            )
        ).all()
        self.assertGreaterEqual(len(disp_mvs), 1)
        self.assertTrue(all(mv.quantity_change < 0 for mv in disp_mvs))
        self.assertTrue(all(mv.reference == late_ord.order_number for mv in disp_mvs))


if __name__ == "__main__":
    unittest.main()
