from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Annotated, Any

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, PlainSerializer

from app.models import OrderStatus, ensure_utc


def _coerce_utc(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        return ensure_utc(datetime.fromisoformat(text))
    if isinstance(value, datetime):
        return ensure_utc(value)
    return value


def _serialize_utc(dt: datetime) -> str:
    return ensure_utc(dt).isoformat().replace("+00:00", "Z")


UTCDatetime = Annotated[
    datetime,
    BeforeValidator(_coerce_utc),
    PlainSerializer(_serialize_utc, return_type=str, when_used="json"),
]


class CustomerSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    email: str
    city: str | None = None
    is_guest: bool = False


class OrderItemRead(BaseModel):
    id: int
    product_id: int
    product_sku: str
    product_name: str
    quantity: int
    unit_price: Decimal
    line_total: Decimal


class FeasibilityCheckRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    order_id: int
    result: str
    reasons: list[str]
    summary: str
    details_json: dict[str, Any]
    checked_at: UTCDatetime


class SupplierRecommendationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    order_id: int
    feasibility_check_id: int | None
    status: str
    total_purchase_cost: Decimal
    all_materials_arrival_date: date | None
    new_completion_date: date | None
    new_expected_delivery_date: date | None
    earliest_possible_delivery_date: date | None
    suggested_due_date: date | None
    meets_due_date: bool
    overrides_json: dict[str, int]
    details_json: dict[str, Any]
    computed_at: UTCDatetime


class SupplierOverrideRequest(BaseModel):
    overrides: dict[str, int] = Field(default_factory=dict)


class QuotationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    quotation_number: str
    order_id: int
    feasibility_check_id: int | None
    supplier_recommendation_id: int | None
    status: str
    hsn_code: str
    items_json: list[dict[str, Any]]
    subtotal: Decimal
    gst_rate: Decimal
    gst_amount: Decimal
    total_amount: Decimal
    requested_due_date: date | None
    quoted_delivery_date: date | None
    delivery_date_note: str | None
    valid_until: date
    terms: str
    pdf_path: str | None
    sent_message_id: str | None
    approved_at: UTCDatetime | None
    sent_at: UTCDatetime | None
    rejected_at: UTCDatetime | None
    customer_responded_at: UTCDatetime | None
    customer_response_note: str | None
    send_error: str | None
    created_at: UTCDatetime


class OrderRead(BaseModel):
    id: int
    order_number: str
    customer: CustomerSummary
    order_date: date
    due_date: date | None
    delivery_city: str | None = None
    delivery_city_source: str | None = None
    clarification_count: int = 0
    status: OrderStatus
    priority: str
    total_amount: Decimal
    notes: str | None
    created_at: UTCDatetime
    items: list[OrderItemRead]
    feasibility: FeasibilityCheckRead | None = None
    supplier_recommendation: SupplierRecommendationRead | None = None
    quotation: QuotationRead | None = None


class OrderMessageRead(BaseModel):
    id: int
    message_id: str | None
    in_reply_to: str | None
    sender_email: str | None
    sender_name: str | None
    subject: str | None
    received_at: UTCDatetime | None
    raw_text: str
    channel: str
    status: str
    stage: str
    extracted_json: dict[str, Any] | None
    missing_fields: list[str] | None
    flags: list[str] | None
    error_message: str | None
    reply_subject: str | None
    reply_body: str | None
    reply_sent_at: UTCDatetime | None
    is_auto_generated: bool
    customer: CustomerSummary | None = None
    order_id: int | None
    order_number: str | None = None
    order_status: str | None = None
    order_clarification_count: int | None = None
    created_at: UTCDatetime


class PasteEmailRequest(BaseModel):
    sender_email: str = Field(..., min_length=3, max_length=200)
    sender_name: str | None = Field(default=None, max_length=150)
    subject: str = Field(default="Box Order Inquiry", max_length=300)
    body: str = Field(..., min_length=1, max_length=20000)
    received_at: datetime | None = None
    in_reply_to: str | None = None
    message_id: str | None = None


class PollerStatusRead(BaseModel):
    poll_enabled: bool
    imap_configured: bool
    smtp_configured: bool
    gemini_configured: bool
    gemini_model: str
    demo_mode: bool
    order_email_address: str | None
    timezone: str
    poll_interval_seconds: int
    max_clarification_replies: int
    max_replies_per_sender_per_hour: int
    last_poll_at: UTCDatetime | None
    last_poll_error: str | None
    is_polling_loop_running: bool
