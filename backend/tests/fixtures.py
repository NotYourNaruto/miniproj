from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.models import (
    Customer,
    Machine,
    MachineBooking,
    Order,
    OrderItem,
    OrderStatus,
    Product,
)
from app.seed import seed_database
from app.services.feasibility import get_today_ist


def make_wellness_settings(**overrides) -> Settings:
    defaults = dict(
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
        smtp_user="orders@greenleaf.example",
        smtp_password="secret",
        order_address="hjiscrazy22+orders@gmail.com",
        gemini_api_key="",
        gemini_model="gemini-2.5-flash",
        timezone="Asia/Kolkata",
        max_clarification_replies=2,
        max_replies_per_sender_per_hour=5,
        quotation_gst_rate=Decimal("5.00"),
        quotation_validity_days=7,
        quotation_hsn_code="",
        company_name="GreenLeaf Wellness",
    )
    defaults.update(overrides)
    return Settings(**defaults)


def seed_test_fixtures(db: Session) -> dict[str, Order]:
    """Seed catalog + test-only customers and orders (NEVER called against the real DB)."""
    seed_database(db)
    today = get_today_ist("Asia/Kolkata")
    products = {p.sku: p for p in db.scalars(select(Product)).all()}

    c1 = Customer(
        name="Aarav Wellness Store",
        company_type="retailer",
        email="orders@aaravwellness.example",
        phone="+91-9811111101",
        city="Pune",
    )
    c2 = Customer(
        name="Nashik Care Mart",
        company_type="distributor",
        email="buy@nashikcare.example",
        phone="+91-9811111102",
        city="Nashik",
    )
    c3 = Customer(
        name="AyurLife Retail",
        company_type="retailer",
        email="procurement@ayurlife.example",
        phone="+91-9811111103",
        city="Mumbai",
    )
    c4 = Customer(
        name="PureHerb Essentials",
        company_type="wholesaler",
        email="supply@pureherb.example",
        phone="+91-9811111104",
        city="Thane",
    )
    db.add_all([c1, c2, c3, c4])
    db.flush()

    def _mk(num: str, cust: Customer, due_days: int, status: OrderStatus, items: list[tuple[str, int]], city: str | None = None):
        ois = []
        total = Decimal("0.00")
        for sku, qty in items:
            p = products[sku]
            lt = (p.unit_price * Decimal(qty)).quantize(Decimal("0.01"))
            total += lt
            ois.append(OrderItem(product_id=p.id, quantity=qty, unit_price=p.unit_price, line_total=lt))
        ord_obj = Order(
            order_number=num,
            customer_id=cust.id,
            order_date=today,
            due_date=today + timedelta(days=due_days),
            delivery_city=city or cust.city,
            delivery_city_source="extracted" if city else "assumed",
            status=status.value,
            priority="normal",
            total_amount=total,
            items=ois,
        )
        db.add(ord_obj)
        db.flush()
        return ord_obj

    orders = {
        "small": _mk("ORD-TEST-SMALL", c1, 5, OrderStatus.RECEIVED, [("GL-NS-100", 50)]),
        "medium": _mk("ORD-TEST-MED", c2, 10, OrderStatus.RECEIVED, [("GL-HS-200", 200), ("GL-NS-100", 100)], "Nashik"),
        "big": _mk("ORD-TEST-BIG", c3, 10, OrderStatus.RECEIVED, [("GL-HO-200", 2000)], "Mumbai"),
        "history": _mk("ORD-TEST-HIST", c4, -3, OrderStatus.DELIVERED, [("GL-TP-100", 150)]),
    }

    # Add one booking on an existing machine to exercise capacity math where needed
    mix = db.scalars(select(Machine).where(Machine.code == "MCH-MIX-01")).one()
    db.add(MachineBooking(machine_id=mix.id, order_id=orders["history"].id, date=today - timedelta(days=5), booked_units=500))
    db.commit()
    return orders
