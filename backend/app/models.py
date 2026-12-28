from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    Numeric,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class UTCDateTime(TypeDecorator):
    """Store datetimes in UTC and always return timezone-aware UTC datetimes on SQLite."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, _dialect) -> datetime | None:
        return ensure_utc(value)

    def process_result_value(self, value: datetime | None, _dialect) -> datetime | None:
        return ensure_utc(value)


class OrderStatus(str, Enum):
    RECEIVED = "received"
    NEEDS_CLARIFICATION = "needs_clarification"
    AWAITING_APPROVAL = "awaiting_approval"
    QUOTED = "quoted"
    ACCEPTED = "accepted"
    IN_PRODUCTION = "in_production"
    SHIPPED = "shipped"
    DELIVERED = "delivered"
    REJECTED = "rejected"
    CANCELLED = "cancelled"


ORDER_STATUS_VALUES = tuple(status.value for status in OrderStatus)
ORDER_STATUS_CHECK_SQL = "status IN (" + ", ".join(f"'{s}'" for s in ORDER_STATUS_VALUES) + ")"


class Customer(Base):
    __tablename__ = "customers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    company_type: Mapped[str] = mapped_column(String(80), nullable=False)
    email: Mapped[str] = mapped_column(String(200), unique=True, nullable=False, index=True)
    phone: Mapped[str | None] = mapped_column(String(40), nullable=True)
    address: Mapped[str | None] = mapped_column(Text, nullable=True)
    city: Mapped[str | None] = mapped_column(String(100), nullable=True)
    is_guest: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, nullable=False)

    orders: Mapped[list[Order]] = relationship(back_populates="customer")


class Product(Base):
    __tablename__ = "products"
    __table_args__ = (
        CheckConstraint("ply_count IN (3, 5, 7)", name="ck_products_ply_count"),
        CheckConstraint("length_mm > 0 AND width_mm > 0 AND height_mm > 0", name="ck_products_dimensions_positive"),
        CheckConstraint("unit_price >= 0", name="ck_products_unit_price_non_negative"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    sku: Mapped[str] = mapped_column(String(50), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    box_type: Mapped[str] = mapped_column(String(80), nullable=False)
    ply_count: Mapped[int] = mapped_column(Integer, nullable=False)
    flute_type: Mapped[str] = mapped_column(String(10), nullable=False)
    length_mm: Mapped[int] = mapped_column(Integer, nullable=False)
    width_mm: Mapped[int] = mapped_column(Integer, nullable=False)
    height_mm: Mapped[int] = mapped_column(Integer, nullable=False)
    unit_price: Mapped[Decimal] = mapped_column(Numeric(12, 2, asdecimal=True), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    bom_items: Mapped[list[BillOfMaterial]] = relationship(
        back_populates="product", cascade="all, delete-orphan"
    )
    order_items: Mapped[list[OrderItem]] = relationship(back_populates="product")
    inventory_records: Mapped[list[Inventory]] = relationship(back_populates="product")
    routing_steps: Mapped[list[ProductRouting]] = relationship(
        back_populates="product", cascade="all, delete-orphan", order_by="ProductRouting.sequence"
    )


class RawMaterial(Base):
    __tablename__ = "raw_materials"
    __table_args__ = (
        CheckConstraint("reorder_point >= 0", name="ck_raw_materials_reorder_non_negative"),
        CheckConstraint("gsm IS NULL OR gsm > 0", name="ck_raw_materials_gsm_positive"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    code: Mapped[str] = mapped_column(String(50), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    category: Mapped[str] = mapped_column(String(80), nullable=False)
    unit: Mapped[str] = mapped_column(String(30), nullable=False)
    gsm: Mapped[int | None] = mapped_column(Integer, nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    reorder_point: Mapped[Decimal] = mapped_column(Numeric(12, 4, asdecimal=True), nullable=False, default=Decimal("0"))

    bom_items: Mapped[list[BillOfMaterial]] = relationship(back_populates="raw_material")
    supplier_materials: Mapped[list[SupplierMaterial]] = relationship(
        back_populates="raw_material", cascade="all, delete-orphan"
    )
    inventory_records: Mapped[list[Inventory]] = relationship(back_populates="raw_material")


class BillOfMaterial(Base):
    __tablename__ = "bill_of_materials"
    __table_args__ = (
        UniqueConstraint("product_id", "raw_material_id", name="uq_bom_product_material"),
        CheckConstraint("quantity_per_unit > 0", name="ck_bom_qty_positive"),
        CheckConstraint("waste_factor_pct >= 0", name="ck_bom_waste_non_negative"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    product_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("products.id", ondelete="CASCADE"), nullable=False, index=True
    )
    raw_material_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("raw_materials.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    quantity_per_unit: Mapped[Decimal] = mapped_column(Numeric(12, 4, asdecimal=True), nullable=False)
    unit: Mapped[str] = mapped_column(String(30), nullable=False)
    waste_factor_pct: Mapped[Decimal] = mapped_column(
        Numeric(5, 2, asdecimal=True), nullable=False, default=Decimal("0.00")
    )

    product: Mapped[Product] = relationship(back_populates="bom_items")
    raw_material: Mapped[RawMaterial] = relationship(back_populates="bom_items")


class Inventory(Base):
    __tablename__ = "inventory"
    __table_args__ = (
        CheckConstraint(
            "(item_type = 'raw_material' AND raw_material_id IS NOT NULL AND product_id IS NULL) OR "
            "(item_type = 'product' AND product_id IS NOT NULL AND raw_material_id IS NULL)",
            name="ck_inventory_single_item_ref",
        ),
        CheckConstraint("quantity_on_hand >= 0", name="ck_inventory_on_hand_non_negative"),
        CheckConstraint("quantity_reserved >= 0", name="ck_inventory_reserved_non_negative"),
        CheckConstraint("reorder_level >= 0", name="ck_inventory_reorder_non_negative"),
        UniqueConstraint("raw_material_id", name="uq_inventory_raw_material"),
        UniqueConstraint("product_id", name="uq_inventory_product"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    item_type: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    raw_material_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("raw_materials.id", ondelete="CASCADE"), nullable=True
    )
    product_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("products.id", ondelete="CASCADE"), nullable=True
    )
    quantity_on_hand: Mapped[Decimal] = mapped_column(Numeric(12, 4, asdecimal=True), nullable=False, default=Decimal("0"))
    quantity_reserved: Mapped[Decimal] = mapped_column(Numeric(12, 4, asdecimal=True), nullable=False, default=Decimal("0"))
    reorder_level: Mapped[Decimal] = mapped_column(Numeric(12, 4, asdecimal=True), nullable=False, default=Decimal("0"))
    warehouse_location: Mapped[str] = mapped_column(String(100), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=utcnow, onupdate=utcnow, nullable=False
    )

    raw_material: Mapped[RawMaterial | None] = relationship(back_populates="inventory_records")
    product: Mapped[Product | None] = relationship(back_populates="inventory_records")


class Supplier(Base):
    __tablename__ = "suppliers"
    __table_args__ = (
        CheckConstraint(
            "reliability_score >= 0 AND reliability_score <= 5",
            name="ck_suppliers_reliability_range",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    name: Mapped[str] = mapped_column(String(150), unique=True, nullable=False)
    contact_name: Mapped[str] = mapped_column(String(120), nullable=False)
    email: Mapped[str] = mapped_column(String(200), nullable=False)
    phone: Mapped[str | None] = mapped_column(String(40), nullable=True)
    city: Mapped[str] = mapped_column(String(100), nullable=False)
    reliability_score: Mapped[Decimal] = mapped_column(Numeric(3, 2, asdecimal=True), nullable=False)
    payment_terms: Mapped[str] = mapped_column(String(50), nullable=False)

    supplier_materials: Mapped[list[SupplierMaterial]] = relationship(
        back_populates="supplier", cascade="all, delete-orphan"
    )


class SupplierMaterial(Base):
    __tablename__ = "supplier_materials"
    __table_args__ = (
        UniqueConstraint("supplier_id", "raw_material_id", name="uq_supplier_material_pair"),
        CheckConstraint("unit_cost > 0", name="ck_supplier_materials_cost_positive"),
        CheckConstraint("lead_time_days >= 0", name="ck_supplier_materials_lead_non_negative"),
        CheckConstraint("min_order_qty > 0", name="ck_supplier_materials_moq_positive"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    supplier_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("suppliers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    raw_material_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("raw_materials.id", ondelete="CASCADE"), nullable=False, index=True
    )
    unit_cost: Mapped[Decimal] = mapped_column(Numeric(12, 2, asdecimal=True), nullable=False)
    lead_time_days: Mapped[int] = mapped_column(Integer, nullable=False)
    min_order_qty: Mapped[Decimal] = mapped_column(Numeric(12, 4, asdecimal=True), nullable=False)
    is_preferred: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    supplier: Mapped[Supplier] = relationship(back_populates="supplier_materials")
    raw_material: Mapped[RawMaterial] = relationship(back_populates="supplier_materials")


class Machine(Base):
    __tablename__ = "machines"
    __table_args__ = (
        CheckConstraint("daily_capacity_units > 0", name="ck_machines_capacity_positive"),
        CheckConstraint("setup_time_minutes >= 0", name="ck_machines_setup_non_negative"),
        CheckConstraint(
            "status IN ('operational', 'maintenance', 'offline')",
            name="ck_machines_status",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    code: Mapped[str] = mapped_column(String(40), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    machine_type: Mapped[str] = mapped_column(String(80), nullable=False)
    daily_capacity_units: Mapped[int] = mapped_column(Integer, nullable=False)
    capacity_unit: Mapped[str] = mapped_column(String(40), nullable=False)
    setup_time_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="operational")

    routing_steps: Mapped[list[ProductRouting]] = relationship(back_populates="machine")
    bookings: Mapped[list[MachineBooking]] = relationship(back_populates="machine")


class ProductRouting(Base):
    __tablename__ = "product_routing"
    __table_args__ = (
        UniqueConstraint("product_id", "sequence", name="uq_product_routing_sequence"),
        CheckConstraint("sequence >= 1", name="ck_product_routing_sequence_positive"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    product_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("products.id", ondelete="CASCADE"), nullable=False, index=True
    )
    machine_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("machines.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)

    product: Mapped[Product] = relationship(back_populates="routing_steps")
    machine: Mapped[Machine] = relationship(back_populates="routing_steps")


class Order(Base):
    __tablename__ = "orders"
    __table_args__ = (
        CheckConstraint(ORDER_STATUS_CHECK_SQL, name="ck_orders_status"),
        CheckConstraint("priority IN ('low', 'normal', 'high', 'urgent')", name="ck_orders_priority"),
        CheckConstraint("total_amount >= 0", name="ck_orders_total_non_negative"),
        CheckConstraint("clarification_count >= 0", name="ck_orders_clarification_count_non_negative"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    order_number: Mapped[str] = mapped_column(String(50), unique=True, nullable=False, index=True)
    customer_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("customers.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    order_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    due_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    delivery_city: Mapped[str | None] = mapped_column(String(100), nullable=True)
    delivery_city_source: Mapped[str | None] = mapped_column(String(30), nullable=True)
    clarification_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default=OrderStatus.RECEIVED.value, index=True)
    priority: Mapped[str] = mapped_column(String(20), nullable=False, default="normal")
    total_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2, asdecimal=True), nullable=False, default=Decimal("0.00")
    )
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, nullable=False)

    customer: Mapped[Customer] = relationship(back_populates="orders")
    items: Mapped[list[OrderItem]] = relationship(back_populates="order", cascade="all, delete-orphan")
    messages: Mapped[list[OrderMessage]] = relationship(back_populates="order")
    machine_bookings: Mapped[list[MachineBooking]] = relationship(
        back_populates="order", cascade="all, delete-orphan"
    )
    feasibility_checks: Mapped[list[OrderFeasibilityCheck]] = relationship(
        back_populates="order", cascade="all, delete-orphan", order_by="OrderFeasibilityCheck.id.desc()"
    )
    supplier_recommendations: Mapped[list[OrderSupplierRecommendation]] = relationship(
        back_populates="order",
        cascade="all, delete-orphan",
        order_by="OrderSupplierRecommendation.id.desc()",
    )
    quotations: Mapped[list[Quotation]] = relationship(
        back_populates="order",
        cascade="all, delete-orphan",
        order_by="Quotation.id.desc()",
    )
    inventory_reservations: Mapped[list[InventoryReservation]] = relationship(
        back_populates="order",
        cascade="all, delete-orphan",
    )
    production_request: Mapped[ProductionRequest | None] = relationship(
        back_populates="order",
        cascade="all, delete-orphan",
        uselist=False,
    )
    purchase_orders: Mapped[list[PurchaseOrder]] = relationship(
        back_populates="order",
        cascade="all, delete-orphan",
        order_by="PurchaseOrder.id.asc()",
    )
    invoices: Mapped[list[Invoice]] = relationship(
        back_populates="order",
        cascade="all, delete-orphan",
        order_by="Invoice.id.asc()",
    )


class OrderItem(Base):
    __tablename__ = "order_items"
    __table_args__ = (
        UniqueConstraint("order_id", "product_id", name="uq_order_item_order_product"),
        CheckConstraint("quantity > 0", name="ck_order_items_qty_positive"),
        CheckConstraint("unit_price >= 0", name="ck_order_items_unit_price_non_negative"),
        CheckConstraint("line_total >= 0", name="ck_order_items_line_total_non_negative"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    order_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    product_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("products.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    unit_price: Mapped[Decimal] = mapped_column(Numeric(12, 2, asdecimal=True), nullable=False)
    line_total: Mapped[Decimal] = mapped_column(Numeric(12, 2, asdecimal=True), nullable=False)

    order: Mapped[Order] = relationship(back_populates="items")
    product: Mapped[Product] = relationship(back_populates="order_items")


class OrderMessage(Base):
    __tablename__ = "order_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    message_id: Mapped[str | None] = mapped_column(String(255), unique=True, nullable=True, index=True)
    in_reply_to: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    references_header: Mapped[str | None] = mapped_column(Text, nullable=True)
    sender_email: Mapped[str | None] = mapped_column(String(200), nullable=True, index=True)
    sender_name: Mapped[str | None] = mapped_column(String(150), nullable=True)
    subject: Mapped[str | None] = mapped_column(String(300), nullable=True)
    received_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    raw_text: Mapped[str] = mapped_column(Text, nullable=False)
    channel: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(40), nullable=False, default="pending", index=True)
    stage: Mapped[str] = mapped_column(String(40), nullable=False, default="received")
    extracted_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    missing_fields: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    flags: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    reply_subject: Mapped[str | None] = mapped_column(String(300), nullable=True)
    reply_body: Mapped[str | None] = mapped_column(Text, nullable=True)
    reply_sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, index=True)
    is_auto_generated: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    customer_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("customers.id", ondelete="SET NULL"), nullable=True, index=True
    )
    order_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("orders.id", ondelete="SET NULL"), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, nullable=False)

    order: Mapped[Order | None] = relationship(back_populates="messages")
    customer: Mapped[Customer | None] = relationship()


class MachineBooking(Base):
    __tablename__ = "machine_bookings"
    __table_args__ = (
        CheckConstraint("booked_units > 0", name="ck_machine_bookings_units_positive"),
        Index("ix_machine_bookings_machine_date", "machine_id", "date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    machine_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("machines.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    order_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    date: Mapped[date] = mapped_column(Date, nullable=False)
    booked_units: Mapped[int] = mapped_column(Integer, nullable=False)

    machine: Mapped[Machine] = relationship(back_populates="bookings")
    order: Mapped[Order] = relationship(back_populates="machine_bookings")


class AppState(Base):
    __tablename__ = "app_state"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=utcnow, onupdate=utcnow, nullable=False
    )


FEASIBILITY_RESULTS = ("FROM_STOCK", "CAN_PRODUCE", "MATERIAL_SHORTAGE", "CAPACITY_SHORTAGE")
FEASIBILITY_CHECK_SQL = "result IN (" + ", ".join(f"'{r}'" for r in FEASIBILITY_RESULTS) + ")"


class OrderFeasibilityCheck(Base):
    __tablename__ = "order_feasibility_checks"
    __table_args__ = (
        CheckConstraint(FEASIBILITY_CHECK_SQL, name="ck_feasibility_result"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    order_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    result: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    reasons: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    details_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    checked_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, nullable=False)

    order: Mapped[Order] = relationship(back_populates="feasibility_checks")


SUPPLIER_REC_STATUSES = ("RECOMMENDED", "NO_SUPPLIER_IN_TIME", "OVERRIDDEN")
SUPPLIER_REC_STATUS_CHECK_SQL = "status IN (" + ", ".join(f"'{s}'" for s in SUPPLIER_REC_STATUSES) + ")"


class OrderSupplierRecommendation(Base):
    __tablename__ = "order_supplier_recommendations"
    __table_args__ = (
        CheckConstraint(SUPPLIER_REC_STATUS_CHECK_SQL, name="ck_supplier_rec_status"),
        CheckConstraint("total_purchase_cost >= 0", name="ck_supplier_rec_cost_non_negative"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    order_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    feasibility_check_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("order_feasibility_checks.id", ondelete="CASCADE"), nullable=True, index=True
    )
    status: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    total_purchase_cost: Mapped[Decimal] = mapped_column(
        Numeric(12, 2, asdecimal=True), nullable=False, default=Decimal("0.00")
    )
    all_materials_arrival_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    new_completion_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    new_expected_delivery_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    earliest_possible_delivery_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    suggested_due_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    meets_due_date: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    overrides_json: Mapped[dict[str, int]] = mapped_column(JSON, nullable=False, default=dict)
    details_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    computed_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, nullable=False)

    order: Mapped[Order] = relationship(back_populates="supplier_recommendations")


QUOTATION_STATUSES = (
    "draft",
    "sending",
    "sent",
    "send_failed",
    "accepted",
    "rejected",
    "needs_human_review",
)
QUOTATION_STATUS_CHECK_SQL = "status IN (" + ", ".join(f"'{s}'" for s in QUOTATION_STATUSES) + ")"


class Quotation(Base):
    __tablename__ = "quotations"
    __table_args__ = (
        CheckConstraint(QUOTATION_STATUS_CHECK_SQL, name="ck_quotations_status"),
        CheckConstraint("subtotal >= 0 AND gst_amount >= 0 AND total_amount >= 0", name="ck_quotations_amounts_non_negative"),
        CheckConstraint("gst_rate >= 0 AND gst_rate <= 100", name="ck_quotations_gst_rate_range"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    quotation_number: Mapped[str] = mapped_column(String(50), unique=True, nullable=False, index=True)
    order_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    feasibility_check_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("order_feasibility_checks.id", ondelete="SET NULL"), nullable=True
    )
    supplier_recommendation_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("order_supplier_recommendations.id", ondelete="SET NULL"), nullable=True
    )
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="draft", index=True)
    hsn_code: Mapped[str] = mapped_column(String(20), nullable=False, default="4819")
    items_json: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False)
    subtotal: Mapped[Decimal] = mapped_column(Numeric(12, 2, asdecimal=True), nullable=False)
    gst_rate: Mapped[Decimal] = mapped_column(Numeric(5, 2, asdecimal=True), nullable=False)
    gst_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2, asdecimal=True), nullable=False)
    total_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2, asdecimal=True), nullable=False)
    requested_due_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    quoted_delivery_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    delivery_date_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    valid_until: Mapped[date] = mapped_column(Date, nullable=False)
    terms: Mapped[str] = mapped_column(Text, nullable=False)
    pdf_path: Mapped[str | None] = mapped_column(String(255), nullable=True)
    sent_message_id: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    approved_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    rejected_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    customer_responded_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    customer_reply_message_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    customer_response_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    send_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, nullable=False)

    order: Mapped[Order] = relationship(back_populates="quotations")


RESERVATION_STATUSES = ("active", "released", "consumed")
RESERVATION_STATUS_CHECK_SQL = "status IN (" + ", ".join(f"'{s}'" for s in RESERVATION_STATUSES) + ")"


class InventoryReservation(Base):
    __tablename__ = "inventory_reservations"
    __table_args__ = (
        UniqueConstraint("order_id", "inventory_id", name="uq_reservation_order_inventory"),
        CheckConstraint(RESERVATION_STATUS_CHECK_SQL, name="ck_reservation_status"),
        CheckConstraint("quantity >= 0", name="ck_reservation_qty_non_negative"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    order_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    inventory_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("inventory.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    item_type: Mapped[str] = mapped_column(String(20), nullable=False)
    product_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("products.id", ondelete="SET NULL"), nullable=True
    )
    raw_material_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("raw_materials.id", ondelete="SET NULL"), nullable=True
    )
    quantity: Mapped[Decimal] = mapped_column(Numeric(12, 4, asdecimal=True), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active", index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, nullable=False)
    released_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    consumed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)

    order: Mapped[Order] = relationship(back_populates="inventory_reservations")
    inventory: Mapped[Inventory] = relationship()


PR_STATUSES = ("pending", "in_production", "completed", "cancelled")
PR_STATUS_CHECK_SQL = "status IN (" + ", ".join(f"'{s}'" for s in PR_STATUSES) + ")"


class ProductionRequest(Base):
    __tablename__ = "production_requests"
    __table_args__ = (
        CheckConstraint(PR_STATUS_CHECK_SQL, name="ck_pr_status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    pr_number: Mapped[str] = mapped_column(String(50), unique=True, nullable=False, index=True)
    order_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, unique=True, index=True
    )
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="pending", index=True)
    items_json: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False)
    timeline_json: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    start_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    completion_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    expected_delivery_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    delivery_warning: Mapped[str | None] = mapped_column(Text, nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, nullable=False)
    cancelled_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)

    order: Mapped[Order] = relationship(back_populates="production_request")


PO_STATUSES = (
    "draft",
    "sending",
    "sent",
    "simulated",
    "send_failed",
    "received",
    "cancellation_needed",
    "cancelled",
)
PO_STATUS_CHECK_SQL = "status IN (" + ", ".join(f"'{s}'" for s in PO_STATUSES) + ")"


class PurchaseOrder(Base):
    __tablename__ = "purchase_orders"
    __table_args__ = (
        UniqueConstraint("order_id", "supplier_id", name="uq_po_order_supplier"),
        CheckConstraint(PO_STATUS_CHECK_SQL, name="ck_po_status"),
        CheckConstraint("subtotal >= 0 AND total_amount >= 0", name="ck_po_amounts_non_negative"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    po_number: Mapped[str] = mapped_column(String(50), unique=True, nullable=False, index=True)
    order_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    supplier_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("suppliers.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="draft", index=True)
    items_json: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False)
    subtotal: Mapped[Decimal] = mapped_column(Numeric(12, 2, asdecimal=True), nullable=False)
    total_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2, asdecimal=True), nullable=False)
    expected_arrival_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    payment_terms: Mapped[str | None] = mapped_column(String(50), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    received_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    sent_message_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    send_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, nullable=False)

    order: Mapped[Order] = relationship(back_populates="purchase_orders")
    supplier: Mapped[Supplier] = relationship()


INVOICE_TYPES = ("proforma", "tax")
INVOICE_TYPE_CHECK_SQL = "invoice_type IN ('proforma', 'tax')"
INVOICE_STATUSES = ("draft", "sending", "sent", "simulated", "send_failed", "issued", "cancelled")
INVOICE_STATUS_CHECK_SQL = "status IN (" + ", ".join(f"'{s}'" for s in INVOICE_STATUSES) + ")"


class Invoice(Base):
    __tablename__ = "invoices"
    __table_args__ = (
        UniqueConstraint("order_id", "invoice_type", name="uq_invoice_order_type"),
        CheckConstraint(INVOICE_TYPE_CHECK_SQL, name="ck_invoice_type"),
        CheckConstraint(INVOICE_STATUS_CHECK_SQL, name="ck_invoice_status"),
        CheckConstraint(
            "subtotal >= 0 AND gst_amount >= 0 AND total_amount >= 0 "
            "AND advance_amount >= 0 AND balance_amount >= 0 AND amount_due_now >= 0",
            name="ck_invoice_amounts_non_negative",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    invoice_number: Mapped[str] = mapped_column(String(50), unique=True, nullable=False, index=True)
    order_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    quotation_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("quotations.id", ondelete="SET NULL"), nullable=True
    )
    invoice_type: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="draft", index=True)
    hsn_code: Mapped[str] = mapped_column(String(20), nullable=False, default="4819")
    items_json: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False)
    subtotal: Mapped[Decimal] = mapped_column(Numeric(12, 2, asdecimal=True), nullable=False)
    gst_rate: Mapped[Decimal] = mapped_column(Numeric(5, 2, asdecimal=True), nullable=False)
    gst_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2, asdecimal=True), nullable=False)
    total_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2, asdecimal=True), nullable=False)
    advance_percent: Mapped[Decimal] = mapped_column(
        Numeric(5, 2, asdecimal=True), nullable=False, default=Decimal("50.00")
    )
    advance_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2, asdecimal=True), nullable=False)
    balance_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2, asdecimal=True), nullable=False)
    amount_due_now: Mapped[Decimal] = mapped_column(Numeric(12, 2, asdecimal=True), nullable=False)
    dispatched_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    sent_message_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    send_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, nullable=False)

    order: Mapped[Order] = relationship(back_populates="invoices")


STOCK_MOVEMENT_TYPES = ("manual_add", "manual_adjust", "po_received", "dispatch")
STOCK_MOVEMENT_TYPE_CHECK_SQL = (
    "movement_type IN (" + ", ".join(f"'{t}'" for t in STOCK_MOVEMENT_TYPES) + ")"
)


class StockMovement(Base):
    __tablename__ = "stock_movements"
    __table_args__ = (
        CheckConstraint(STOCK_MOVEMENT_TYPE_CHECK_SQL, name="ck_stock_movement_type"),
        CheckConstraint(
            "(item_type = 'raw_material' AND raw_material_id IS NOT NULL AND product_id IS NULL) OR "
            "(item_type = 'product' AND product_id IS NOT NULL AND raw_material_id IS NULL)",
            name="ck_stock_movement_single_item_ref",
        ),
        CheckConstraint("quantity_before >= 0 AND quantity_after >= 0", name="ck_stock_movement_balances_non_negative"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    inventory_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("inventory.id", ondelete="CASCADE"), nullable=False, index=True
    )
    item_type: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    raw_material_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("raw_materials.id", ondelete="SET NULL"), nullable=True
    )
    product_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("products.id", ondelete="SET NULL"), nullable=True
    )
    movement_type: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    quantity_change: Mapped[Decimal] = mapped_column(Numeric(12, 4, asdecimal=True), nullable=False)
    quantity_before: Mapped[Decimal] = mapped_column(Numeric(12, 4, asdecimal=True), nullable=False)
    quantity_after: Mapped[Decimal] = mapped_column(Numeric(12, 4, asdecimal=True), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    order_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("orders.id", ondelete="SET NULL"), nullable=True, index=True
    )
    po_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("purchase_orders.id", ondelete="SET NULL"), nullable=True, index=True
    )
    reference: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, nullable=False, index=True)

    inventory: Mapped[Inventory] = relationship()
    raw_material: Mapped[RawMaterial | None] = relationship()
    product: Mapped[Product | None] = relationship()
    order: Mapped[Order | None] = relationship()
    purchase_order: Mapped[PurchaseOrder | None] = relationship()


SIMULATION_STATUSES = ("preview", "applied", "reset")
SIMULATION_STATUS_CHECK_SQL = (
    "status IN (" + ", ".join(f"'{s}'" for s in SIMULATION_STATUSES) + ")"
)


class DisruptionSimulation(Base):
    __tablename__ = "disruption_simulations"
    __table_args__ = (
        CheckConstraint(SIMULATION_STATUS_CHECK_SQL, name="ck_disruption_sim_status"),
        CheckConstraint("extra_delay_days > 0", name="ck_disruption_sim_delay_positive"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    order_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    po_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("purchase_orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    extra_delay_days: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="preview", index=True)
    old_plan_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    new_plan_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    recommendation_text: Mapped[str] = mapped_column(Text, nullable=False)
    snapshot_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    applied_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    reset_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, nullable=False, index=True)

    order: Mapped[Order] = relationship()
    purchase_order: Mapped[PurchaseOrder] = relationship()
    delay_notifications: Mapped[list[CustomerDelayNotification]] = relationship(
        back_populates="simulation"
    )


DELAY_NOTIFICATION_STATUSES = ("draft", "sending", "sent", "simulated", "send_failed", "cancelled")
DELAY_NOTIFICATION_STATUS_CHECK_SQL = (
    "status IN (" + ", ".join(f"'{s}'" for s in DELAY_NOTIFICATION_STATUSES) + ")"
)


class CustomerDelayNotification(Base):
    __tablename__ = "customer_delay_notifications"
    __table_args__ = (
        CheckConstraint(DELAY_NOTIFICATION_STATUS_CHECK_SQL, name="ck_delay_notif_status"),
        CheckConstraint("delay_days >= 0", name="ck_delay_notif_days_non_negative"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    order_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    simulation_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("disruption_simulations.id", ondelete="SET NULL"), nullable=True, index=True
    )
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="draft", index=True)
    recipient_email: Mapped[str] = mapped_column(String(200), nullable=False)
    subject: Mapped[str] = mapped_column(String(300), nullable=False)
    quoted_delivery_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    revised_delivery_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    delay_days: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    approved_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    sent_message_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    send_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, nullable=False, index=True)

    order: Mapped[Order] = relationship()
    simulation: Mapped[DisruptionSimulation | None] = relationship(back_populates="delay_notifications")
