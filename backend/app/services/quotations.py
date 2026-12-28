from __future__ import annotations

import logging
import re
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from email.utils import make_msgid
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from sqlalchemy import select, update
from sqlalchemy.orm import Session, joinedload, selectinload

from app.config import Settings, get_settings
from app.models import (
    Order,
    OrderFeasibilityCheck,
    OrderItem,
    OrderMessage,
    OrderStatus,
    OrderSupplierRecommendation,
    Quotation,
)
from app.services.email_client import (
    ParsedEmail,
    format_reply_subject,
    is_example_address,
    sanitize_error,
    send_threaded_reply,
    unfold_header_value,
)
from app.services.email_templates import render_quotation_email
from app.services.feasibility import get_today_ist
from app.services import quotation_pdf as quotation_pdf_mod
from app.services.quotation_pdf import generate_quotation_pdf, generate_quotation_pdf_bytes

logger = logging.getLogger(__name__)

MONEY_QUANT = Decimal("0.01")
RATE_QUANT = Decimal("0.01")

ACCEPT_PHRASES = frozenset(
    {
        "ok",
        "okay",
        "confirm",
        "confirmed",
        "accept",
        "accepted",
        "approved",
        "yes",
        "haan",
        "han",
        "haan bhej do",
        "han bhej do",
        "bhej do",
        "proceed",
        "go ahead",
        "theek hai",
        "thik hai",
        "done",
    }
)

REJECT_PHRASES = frozenset(
    {
        "no",
        "cancel",
        "cancelled",
        "canceled",
        "reject",
        "rejected",
        "nahi",
        "mat bhejo",
        "decline",
        "rehne do",
        "not interested",
    }
)


class QuotationConflictError(RuntimeError):
    """Raised when attempting an illegal or duplicate quotation approval/transition."""


def _next_quotation_number(db: Session, ref_date: date) -> str:
    prefix = f"QTN-{ref_date.year}-"
    existing = db.scalars(
        select(Quotation.quotation_number).where(Quotation.quotation_number.like(f"{prefix}%"))
    ).all()
    max_seq = 1000
    for number in existing:
        tail = number.removeprefix(prefix)
        if tail.isdigit():
            max_seq = max(max_seq, int(tail))
    return f"{prefix}{max_seq + 1}"


SIGNATURE_LINE_PATTERNS = (
    re.compile(r"^--\s*$"),
    re.compile(r"^_{3,}\s*$"),
    re.compile(r"^-{3,}\s*$"),
    re.compile(r"^sent\s+from\s+(my\s+)?(iphone|ipad|ipod|android|samsung|pixel|oneplus|xiaomi|mobile|phone|blackberry|yahoo\s+mail|outlook|mail\s+for\s+windows|spark|bluemail|proton\s*mail)\b.*$", re.I),
    re.compile(r"^get\s+outlook\s+for\s+(android|ios|windows|mac)\b.*$", re.I),
    re.compile(r"^sent\s+via\s+(gmail|outlook|mobile|app)\b.*$", re.I),
)


def strip_email_signature(text: str) -> str:
    """Strip standard '-- ' signature delimiters and common mobile/mail client footers."""
    kept: list[str] = []
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if any(pat.match(line) for pat in SIGNATURE_LINE_PATTERNS):
            break
        kept.append(raw_line)
    return "\n".join(kept).strip()


def _normalize_reply_phrase(text: str) -> str:
    # Lowercase, strip punctuation except word chars/spaces/Devanagari, collapse whitespace.
    cleaned = re.sub(r"[^\w\s\u0900-\u097F]", " ", (text or "").lower())
    return re.sub(r"\s+", " ", cleaned).strip()


def classify_quotation_reply(cleaned_text: str) -> Literal["accepted", "rejected", "unclear"]:
    """Strict whole-reply match AFTER quoted text and common signatures are removed.

    Examples:
    - "ok" -> accepted
    - "confirm\\n\\nSent from my iPhone" -> accepted
    - "cancel\\n-- \\nRajesh" -> rejected
    - "no problem, confirm" -> unclear (goes to needs_human_review)
    - "ok but can we reduce price?" -> unclear (goes to needs_human_review)
    """
    without_sig = strip_email_signature(cleaned_text)
    normalized = _normalize_reply_phrase(without_sig)
    if not normalized:
        return "unclear"
    if normalized in ACCEPT_PHRASES:
        return "accepted"
    if normalized in REJECT_PHRASES:
        return "rejected"
    return "unclear"


def _compute_delivery_terms(
    order: Order,
    latest_check: OrderFeasibilityCheck | None,
    latest_rec: OrderSupplierRecommendation | None,
) -> tuple[date | None, str | None]:
    requested = order.due_date
    quoted_date: date | None = None
    note: str | None = None

    if latest_check is not None:
        details = latest_check.details_json or {}
        if latest_check.result in {"FROM_STOCK", "CAN_PRODUCE"}:
            raw = details.get("expected_delivery_date")
            quoted_date = date.fromisoformat(raw) if raw else requested
        elif latest_check.result == "MATERIAL_SHORTAGE" and latest_rec is not None:
            if latest_rec.status == "OVERRIDDEN" and latest_rec.new_expected_delivery_date:
                quoted_date = latest_rec.new_expected_delivery_date
            elif latest_rec.meets_due_date and latest_rec.new_expected_delivery_date:
                quoted_date = latest_rec.new_expected_delivery_date
            else:
                quoted_date = (
                    latest_rec.earliest_possible_delivery_date
                    or latest_rec.new_expected_delivery_date
                )
        else:
            raw = details.get("expected_delivery_date")
            quoted_date = date.fromisoformat(raw) if raw else None
    else:
        quoted_date = requested

    if quoted_date is None:
        if latest_check and latest_check.result == "CAPACITY_SHORTAGE":
            note = (
                "The requested delivery date cannot currently be met due to production capacity "
                "or machine availability. Our team will confirm the revised delivery schedule shortly."
            )
    elif requested is not None and quoted_date > requested:
        note = (
            f"The requested delivery date ({requested.isoformat()}) cannot be met. "
            f"The earliest possible delivery date we can offer is {quoted_date.isoformat()}."
        )
    elif latest_check and latest_check.details_json.get("is_past_due") and requested is not None:
        note = (
            f"The requested delivery date ({requested.isoformat()}) has passed. "
            f"The earliest possible delivery date we can offer is {quoted_date.isoformat()}."
        )

    return quoted_date, note


def _populate_and_render_quotation(
    db: Session,
    quotation: Quotation,
    order: Order,
    latest_check: OrderFeasibilityCheck | None,
    latest_rec: OrderSupplierRecommendation | None,
    settings: Settings,
    today: date,
) -> Quotation:
    items_snapshot: list[dict] = []
    subtotal = Decimal("0.00")

    for oi in order.items:
        unit_price = oi.product.unit_price.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
        line_total = (unit_price * Decimal(oi.quantity)).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
        subtotal += line_total
        items_snapshot.append(
            {
                "product_id": oi.product_id,
                "product_sku": oi.product.sku,
                "product_name": oi.product.name,
                "hsn_code": oi.product.hsn_code,
                "quantity": oi.quantity,
                "unit_price": f"{unit_price:.2f}",
                "line_total": f"{line_total:.2f}",
            }
        )

    distinct_hsns = sorted({str(it.get("hsn_code") or "") for it in items_snapshot if it.get("hsn_code")})
    if len(distinct_hsns) == 1:
        summary_hsn = distinct_hsns[0]
    elif len(distinct_hsns) > 1:
        summary_hsn = "Multiple"
    else:
        summary_hsn = settings.quotation_hsn_code

    gst_rate = settings.quotation_gst_rate.quantize(RATE_QUANT, rounding=ROUND_HALF_UP)
    gst_amount = (subtotal * gst_rate / Decimal("100")).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    total_amount = (subtotal + gst_amount).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

    quoted_delivery, delivery_note = _compute_delivery_terms(order, latest_check, latest_rec)
    valid_until = today + timedelta(days=settings.quotation_validity_days)

    quotation.feasibility_check_id = latest_check.id if latest_check else None
    quotation.supplier_recommendation_id = latest_rec.id if latest_rec else None
    quotation.hsn_code = summary_hsn
    quotation.items_json = items_snapshot
    quotation.subtotal = subtotal
    quotation.gst_rate = gst_rate
    quotation.gst_amount = gst_amount
    quotation.total_amount = total_amount
    quotation.requested_due_date = order.due_date
    quotation.quoted_delivery_date = quoted_delivery
    quotation.delivery_date_note = delivery_note
    quotation.valid_until = valid_until
    quotation.terms = settings.quotation_terms

    pdf_path = generate_quotation_pdf(
        quotation_number=quotation.quotation_number,
        order_number=order.order_number,
        quotation_date=today,
        valid_until=valid_until,
        customer_name=order.customer.name,
        customer_email=order.customer.email,
        delivery_city=order.delivery_city or order.customer.city,
        hsn_code=summary_hsn,
        items=items_snapshot,
        subtotal=subtotal,
        gst_rate=gst_rate,
        gst_amount=gst_amount,
        total_amount=total_amount,
        requested_due_date=order.due_date,
        quoted_delivery_date=quoted_delivery,
        delivery_date_note=delivery_note,
        terms=settings.quotation_terms,
        settings=settings,
    )
    quotation.pdf_path = str(pdf_path)
    return quotation


def render_current_quotation_pdf_bytes(
    db: Session,
    quotation_id: int,
    settings: Settings | None = None,
) -> tuple[Quotation, bytes]:
    """Always render the PDF fresh from the current database record (never trust stale disk file)."""
    cfg = settings or get_settings()
    quotation = db.scalars(
        select(Quotation)
        .options(joinedload(Quotation.order).joinedload(Order.customer))
        .where(Quotation.id == quotation_id)
    ).unique().one_or_none()
    if quotation is None:
        raise LookupError(f"Quotation {quotation_id} not found.")

    order = quotation.order
    quotation_date = quotation.created_at.astimezone(ZoneInfo(cfg.timezone)).date()
    pdf_bytes = generate_quotation_pdf_bytes(
        quotation_number=quotation.quotation_number,
        order_number=order.order_number,
        quotation_date=quotation_date,
        valid_until=quotation.valid_until,
        customer_name=order.customer.name,
        customer_email=order.customer.email,
        delivery_city=order.delivery_city or order.customer.city,
        hsn_code=quotation.hsn_code,
        items=quotation.items_json,
        subtotal=quotation.subtotal,
        gst_rate=quotation.gst_rate,
        gst_amount=quotation.gst_amount,
        total_amount=quotation.total_amount,
        requested_due_date=quotation.requested_due_date,
        quoted_delivery_date=quotation.quoted_delivery_date,
        delivery_date_note=quotation.delivery_date_note,
        terms=quotation.terms,
        settings=cfg,
    )
    return quotation, pdf_bytes


def _load_order_for_quotation(db: Session, order_id: int) -> Order:
    order = db.scalars(
        select(Order)
        .options(
            joinedload(Order.customer),
            selectinload(Order.items).joinedload(OrderItem.product),
            selectinload(Order.feasibility_checks),
            selectinload(Order.supplier_recommendations),
            selectinload(Order.quotations),
        )
        .where(Order.id == order_id)
    ).unique().one_or_none()
    if order is None:
        raise LookupError(f"Order {order_id} not found.")
    return order


def create_or_refresh_draft_quotation(
    db: Session,
    order_id: int,
    settings: Settings | None = None,
    reference_date: date | None = None,
) -> Quotation:
    """Create a draft quotation from DB prices only (or refresh an existing draft/send_failed one)."""
    cfg = settings or get_settings()
    today = reference_date or get_today_ist(cfg.timezone)
    order = _load_order_for_quotation(db, order_id)

    if not order.items:
        raise ValueError(f"Order {order.order_number} has no items to quote.")

    latest_check = order.feasibility_checks[0] if order.feasibility_checks else None
    latest_rec = order.supplier_recommendations[0] if order.supplier_recommendations else None

    existing = order.quotations[0] if order.quotations else None
    if existing is not None:
        if existing.status in {"draft", "send_failed"}:
            _populate_and_render_quotation(db, existing, order, latest_check, latest_rec, cfg, today)
            if order.status == OrderStatus.RECEIVED.value:
                order.status = OrderStatus.AWAITING_APPROVAL.value
            db.commit()
            db.refresh(existing)
            return existing
        raise QuotationConflictError(
            f"Quotation {existing.quotation_number} is already '{existing.status}' and cannot be replaced."
        )

    quotation = Quotation(
        quotation_number=_next_quotation_number(db, today),
        order_id=order.id,
        status="draft",
        hsn_code=cfg.quotation_hsn_code,
        items_json=[],
        subtotal=Decimal("0.00"),
        gst_rate=cfg.quotation_gst_rate,
        gst_amount=Decimal("0.00"),
        total_amount=Decimal("0.00"),
        valid_until=today + timedelta(days=cfg.quotation_validity_days),
        terms=cfg.quotation_terms,
    )
    db.add(quotation)
    db.flush()

    _populate_and_render_quotation(db, quotation, order, latest_check, latest_rec, cfg, today)
    order.status = OrderStatus.AWAITING_APPROVAL.value
    db.commit()
    db.refresh(quotation)
    return quotation


def regenerate_draft_quotation_if_exists(
    db: Session,
    order_id: int,
    settings: Settings | None = None,
    reference_date: date | None = None,
) -> Quotation | None:
    """Regenerate PDF & dates when feasibility or supplier choice changes on a draft quotation."""
    existing = db.scalars(
        select(Quotation)
        .where(Quotation.order_id == order_id)
        .order_by(Quotation.id.desc())
    ).first()
    if existing is None or existing.status not in {"draft", "send_failed"}:
        return None
    return create_or_refresh_draft_quotation(
        db=db,
        order_id=order_id,
        settings=settings,
        reference_date=reference_date,
    )


def _build_quotation_emails(
    settings: Settings,
    quotation: Quotation,
    order: Order,
) -> tuple[str, str]:
    return render_quotation_email(
        settings=settings,
        customer_name=order.customer.name,
        quotation_number=quotation.quotation_number,
        order_number=order.order_number,
        hsn_code=quotation.hsn_code,
        items=quotation.items_json,
        subtotal=quotation.subtotal,
        gst_rate=quotation.gst_rate,
        gst_amount=quotation.gst_amount,
        total_amount=quotation.total_amount,
        quoted_delivery_date=quotation.quoted_delivery_date.isoformat() if quotation.quoted_delivery_date else None,
        requested_due_date=quotation.requested_due_date.isoformat() if quotation.requested_due_date else None,
        delivery_date_note=quotation.delivery_date_note,
        valid_until=quotation.valid_until.isoformat(),
        terms=quotation.terms,
    )


def _get_thread_context(db: Session, order_id: int) -> tuple[str | None, str | None, str | None]:
    last_msg = db.scalars(
        select(OrderMessage)
        .where(OrderMessage.order_id == order_id)
        .order_by(OrderMessage.id.desc())
    ).first()
    if last_msg is None:
        return None, None, None
    refs = " ".join(
        unfold_header_value(part)
        for part in (last_msg.references_header, last_msg.message_id)
        if part and unfold_header_value(part)
    ) or None
    return unfold_header_value(last_msg.message_id) or None, refs, unfold_header_value(last_msg.subject) or None


def approve_and_send_quotation(
    db: Session,
    quotation_id: int,
    settings: Settings | None = None,
    reply_fn: Callable = send_threaded_reply,
    reference_date: date | None = None,
) -> Quotation:
    """Atomically approve and email the quotation PDF once (double-click safe).

    - Regenerates draft if feasibility/supplier changed since PDF creation.
    - Uses conditional SQL UPDATE draft|send_failed -> sending so concurrent clicks get 409.
    - Never sends real SMTP mail to *.example addresses.
    """
    cfg = settings or get_settings()
    now_utc = datetime.now(timezone.utc)

    # Atomic lock transition prevents double-click / race sending twice
    lock_result = db.execute(
        update(Quotation)
        .where(
            Quotation.id == quotation_id,
            Quotation.status.in_(("draft", "send_failed")),
        )
        .values(status="sending", approved_at=now_utc, send_error=None)
    )
    db.commit()

    if lock_result.rowcount != 1:
        existing = db.get(Quotation, quotation_id)
        if existing is None:
            raise LookupError(f"Quotation {quotation_id} not found.")
        raise QuotationConflictError(
            f"Quotation {existing.quotation_number} cannot be approved in status '{existing.status}'."
        )

    quotation = db.get(Quotation, quotation_id)
    assert quotation is not None
    order = _load_order_for_quotation(db, quotation.order_id)

    # Guarantee we never send a stale PDF — refresh if feasibility/supplier changed
    latest_check = order.feasibility_checks[0] if order.feasibility_checks else None
    latest_rec = order.supplier_recommendations[0] if order.supplier_recommendations else None
    latest_check_id = latest_check.id if latest_check else None
    latest_rec_id = latest_rec.id if latest_rec else None
    if (
        quotation.feasibility_check_id != latest_check_id
        or quotation.supplier_recommendation_id != latest_rec_id
    ):
        today = reference_date or get_today_ist(cfg.timezone)
        _populate_and_render_quotation(db, quotation, order, latest_check, latest_rec, cfg, today)
        db.commit()

    # Always render PDF bytes directly from the current DB record at send time
    _q, pdf_bytes = render_current_quotation_pdf_bytes(db, quotation.id, settings=cfg)
    pdf_path = quotation_pdf_mod.QUOTATIONS_DIR / f"{quotation.quotation_number}.pdf"
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    pdf_path.write_bytes(pdf_bytes)
    quotation.pdf_path = str(pdf_path)
    pdf_filename = f"{quotation.quotation_number}.pdf"
    body, html_body = _build_quotation_emails(cfg, quotation, order)
    in_reply_to, references, orig_subject = _get_thread_context(db, order.id)
    subject = orig_subject or f"Quotation {quotation.quotation_number} for {order.order_number}"
    outgoing_msg_id = make_msgid(domain="box-fulfillment.local")

    to_email = order.customer.email
    is_real_smtp = reply_fn is send_threaded_reply
    if is_real_smtp and is_example_address(to_email):
        # Hard requirement: NEVER send real mail to .example addresses
        quotation.status = "sent"
        quotation.sent_at = now_utc
        quotation.sent_message_id = outgoing_msg_id
        quotation.customer_response_note = "Demo .example address — email not dispatched over SMTP."
        order.status = OrderStatus.QUOTED.value
        db.commit()
        db.refresh(quotation)
        return quotation

    try:
        reply_fn(
            cfg,
            to_email,
            subject,
            body,
            in_reply_to,
            references,
            attachments=[(pdf_filename, pdf_bytes, "application", "pdf")],
            message_id_override=outgoing_msg_id,
            html_body=html_body,
        )
    except Exception as exc:
        quotation.status = "send_failed"
        quotation.send_error = sanitize_error(exc, cfg)
        order.status = OrderStatus.AWAITING_APPROVAL.value
        db.commit()
        db.refresh(quotation)
        return quotation

    quotation.status = "sent"
    quotation.sent_at = now_utc
    quotation.sent_message_id = outgoing_msg_id
    quotation.send_error = None
    order.status = OrderStatus.QUOTED.value
    db.commit()
    db.refresh(quotation)
    return quotation


def reject_quotation(db: Session, quotation_id: int) -> Quotation:
    quotation = db.get(Quotation, quotation_id)
    if quotation is None:
        raise LookupError(f"Quotation {quotation_id} not found.")
    if quotation.status not in {"draft", "send_failed"}:
        raise QuotationConflictError(
            f"Quotation {quotation.quotation_number} cannot be rejected from status '{quotation.status}'."
        )
    order = db.get(Order, quotation.order_id)
    quotation.status = "rejected"
    quotation.rejected_at = datetime.now(timezone.utc)
    if order is not None:
        order.status = OrderStatus.REJECTED.value
    db.commit()
    db.refresh(quotation)
    return quotation


def find_quoted_order_quotation_for_reply(
    db: Session,
    parsed: ParsedEmail,
) -> Quotation | None:
    """Match an incoming email to a sent quotation (for accept/reject or wrong-sender guard)."""
    ref_tokens: list[str] = []
    if parsed.in_reply_to:
        ref_tokens.append(parsed.in_reply_to.strip())
    if parsed.references_header:
        for tok in parsed.references_header.split():
            t = tok.strip()
            if t and t not in ref_tokens:
                ref_tokens.append(t)

    # 1. Exact thread match against Quotation.sent_message_id
    if ref_tokens:
        q = db.scalars(
            select(Quotation)
            .options(joinedload(Quotation.order).joinedload(Order.customer))
            .where(
                Quotation.sent_message_id.in_(ref_tokens),
                Quotation.status == "sent",
            )
            .order_by(Quotation.id.desc())
        ).first()
        if q is not None:
            return q

        # 2. Thread match against any prior message on a quoted order
        prior = db.scalars(
            select(OrderMessage)
            .where(
                OrderMessage.message_id.in_(ref_tokens),
                OrderMessage.order_id.is_not(None),
            )
            .order_by(OrderMessage.id.desc())
        ).first()
        if prior is not None and prior.order_id is not None:
            q = db.scalars(
                select(Quotation)
                .options(joinedload(Quotation.order).joinedload(Order.customer))
                .where(
                    Quotation.order_id == prior.order_id,
                    Quotation.status == "sent",
                )
                .order_by(Quotation.id.desc())
            ).first()
            if q is not None:
                return q

    # 3. Explicit quotation number cited in subject or body (catches wrong sender too!)
    haystack = f"{parsed.subject or ''} {parsed.cleaned_text or ''}"
    qtn_match = re.search(r"\bQTN-\d{4}-\d+\b", haystack, flags=re.I)
    if qtn_match:
        qtn_num = qtn_match.group(0).upper()
        q = db.scalars(
            select(Quotation)
            .options(joinedload(Quotation.order).joinedload(Order.customer))
            .where(Quotation.quotation_number == qtn_num, Quotation.status == "sent")
        ).first()
        if q is not None:
            return q

    return None


def handle_quotation_customer_reply(
    db: Session,
    msg: OrderMessage,
    parsed: ParsedEmail,
    quotation: Quotation,
    settings: Settings,
) -> OrderMessage:
    """Process a customer reply to a sent quotation without LLM."""
    order = quotation.order
    expected_sender = order.customer.email.strip().lower()
    actual_sender = parsed.sender_email.strip().lower()
    now_utc = datetime.now(timezone.utc)

    msg.order_id = order.id
    msg.customer_id = order.customer_id if actual_sender == expected_sender else None
    flags = list(msg.flags or [])

    def add_flag(f: str) -> None:
        if f not in flags:
            flags.append(f)

    # Strict sender check
    if actual_sender != expected_sender:
        add_flag("wrong_sender_quotation_reply")
        msg.flags = flags
        msg.status = "needs_human_review"
        msg.stage = "human_review"
        msg.customer_id = None
        msg.error_message = (
            f"Reply for {quotation.quotation_number} came from {actual_sender}, "
            f"expected {expected_sender}."
        )
        db.commit()
        db.refresh(msg)
        return msg

    # Expiry check (using Asia/Kolkata date of receipt!)
    reply_date_ist = parsed.received_at.astimezone(ZoneInfo(settings.timezone)).date()
    if reply_date_ist > quotation.valid_until:
        add_flag("quotation_expired")
        msg.flags = flags
        msg.status = "needs_human_review"
        msg.stage = "human_review"
        quotation.status = "needs_human_review"
        quotation.customer_responded_at = now_utc
        quotation.customer_reply_message_id = parsed.message_id
        quotation.customer_response_note = (
            f"Reply received on {reply_date_ist.isoformat()} after validity date "
            f"{quotation.valid_until.isoformat()} — requires human review."
        )
        db.commit()
        db.refresh(msg)
        return msg

    decision = classify_quotation_reply(parsed.cleaned_text)
    msg.extracted_json = {
        "quotation_number": quotation.quotation_number,
        "quotation_decision": decision,
        "cleaned_reply": parsed.cleaned_text,
    }
    quotation.customer_responded_at = now_utc
    quotation.customer_reply_message_id = parsed.message_id

    if decision == "accepted":
        quotation.status = "accepted"
        quotation.customer_response_note = f"Customer accepted: {parsed.cleaned_text[:120]}"
        order.status = OrderStatus.ACCEPTED.value
        msg.status = "quotation_accepted"
        msg.stage = "order_created"
    elif decision == "rejected":
        quotation.status = "rejected"
        quotation.rejected_at = now_utc
        quotation.customer_response_note = f"Customer rejected: {parsed.cleaned_text[:120]}"
        order.status = OrderStatus.REJECTED.value
        msg.status = "quotation_rejected"
        msg.stage = "ignored"
    else:
        add_flag("unclear_quotation_reply")
        msg.flags = flags
        quotation.status = "needs_human_review"
        quotation.customer_response_note = (
            f"Unclear reply — flagged for human review: {parsed.cleaned_text[:120]}"
        )
        msg.status = "needs_human_review"
        msg.stage = "human_review"

    db.commit()
    db.refresh(msg)

    # Task 6: automatically execute fulfillment on acceptance (never undo acceptance on failure)
    if decision == "accepted":
        try:
            from app.services.fulfillment import execute_order_fulfillment

            execute_order_fulfillment(db, order.id, settings=settings)
        except Exception as exc:
            logger.warning("Automatic fulfillment failed for order %s: %s", order.order_number, exc)
            db.rollback()
            db.refresh(msg)

    return msg
