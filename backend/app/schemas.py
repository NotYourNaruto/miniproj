from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.models import OrderStatus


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
    checked_at: datetime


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
    created_at: datetime
    items: list[OrderItemRead]
    feasibility: FeasibilityCheckRead | None = None


class OrderMessageRead(BaseModel):
    id: int
    message_id: str | None
    in_reply_to: str | None
    sender_email: str | None
    sender_name: str | None
    subject: str | None
    received_at: datetime | None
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
    reply_sent_at: datetime | None
    is_auto_generated: bool
    customer: CustomerSummary | None = None
    order_id: int | None
    order_number: str | None = None
    order_status: str | None = None
    order_clarification_count: int | None = None
    created_at: datetime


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
    last_poll_at: datetime | None
    last_poll_error: str | None
    is_polling_loop_running: bool
