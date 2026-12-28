from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.config import Settings
from app.models import Customer, Order, OrderItem, OrderMessage, OrderStatus, Product
from app.services.email_client import (
    ParsedEmail,
    format_reply_subject,
    is_example_address,
    sanitize_error,
    send_threaded_reply,
    unfold_header_value,
)
from app.services.extractor import (
    ExtractedOrderPayload,
    detect_prompt_injection,
    extract_order_with_gemini,
    extract_relative_due_date,
)
from app.services.email_templates import (
    render_clarification_email,
    render_order_received_email,
)
from app.services.feasibility import run_feasibility_check
from app.services.product_matcher import MatchedItem, match_order_items

logger = logging.getLogger(__name__)

MONEY_QUANT = Decimal("0.01")

ExtractorFn = Callable[[str, str, datetime, Settings], ExtractedOrderPayload]
ReplyFn = Callable[[Settings, str, str, str, str | None, str | None], None]


def _append_flag(msg: OrderMessage, flag: str) -> None:
    current = list(msg.flags or [])
    if flag not in current:
        current.append(flag)
    msg.flags = current


def _next_order_number(db: Session, order_date: date) -> str:
    prefix = f"ORD-{order_date.year}-"
    existing = db.scalars(
        select(Order.order_number).where(Order.order_number.like(f"{prefix}%"))
    ).all()
    max_seq = 1000
    for number in existing:
        tail = number.removeprefix(prefix)
        if tail.isdigit():
            max_seq = max(max_seq, int(tail))
    return f"{prefix}{max_seq + 1}"


def _count_recent_replies(db: Session, sender_email: str, now_utc: datetime) -> int:
    window_start = now_utc - timedelta(hours=1)
    count = db.scalar(
        select(func.count(OrderMessage.id)).where(
            func.lower(OrderMessage.sender_email) == sender_email.lower(),
            OrderMessage.reply_sent_at.is_not(None),
            OrderMessage.reply_sent_at >= window_start,
        )
    )
    return int(count or 0)


def _find_thread_order(db: Session, parsed: ParsedEmail, customer_id: int | None) -> Order | None:
    ref_ids: list[str] = []
    if parsed.in_reply_to:
        ref_ids.append(parsed.in_reply_to.strip())
    if parsed.references_header:
        for token in parsed.references_header.split():
            tok = token.strip()
            if tok and tok not in ref_ids:
                ref_ids.append(tok)

    if ref_ids:
        prior_msg = db.scalars(
            select(OrderMessage)
            .where(
                OrderMessage.message_id.in_(ref_ids),
                OrderMessage.order_id.is_not(None),
            )
            .order_by(OrderMessage.id.desc())
        ).first()
        if prior_msg and prior_msg.order_id is not None:
            order = db.get(Order, prior_msg.order_id)
            if order is not None and order.status == OrderStatus.NEEDS_CLARIFICATION.value:
                return order

    if customer_id is not None:
        return db.scalars(
            select(Order)
            .where(
                Order.customer_id == customer_id,
                Order.status == OrderStatus.NEEDS_CLARIFICATION.value,
            )
            .order_by(Order.id.desc())
        ).first()
    return None


def _get_prior_draft_state(db: Session, order_id: int, exclude_message_id: int) -> dict | None:
    prior = db.scalars(
        select(OrderMessage)
        .where(
            OrderMessage.order_id == order_id,
            OrderMessage.id != exclude_message_id,
            OrderMessage.extracted_json.is_not(None),
        )
        .order_by(OrderMessage.id.desc())
    ).first()
    if prior and isinstance(prior.extracted_json, dict):
        return prior.extracted_json.get("draft_state")
    return None


def _merge_draft_state(prior_state: dict | None, new_payload: ExtractedOrderPayload) -> dict:
    new_dict = new_payload.model_dump(mode="json")
    if not prior_state:
        return {
            "items": new_dict.get("items") or [],
            "due_date": new_dict.get("due_date"),
            "delivery_city": new_dict.get("delivery_city"),
            "notes": new_dict.get("notes"),
        }

    merged_items = list(prior_state.get("items") or [])
    new_items = list(new_dict.get("items") or [])

    if new_items:
        # If prior had exactly 1 incomplete item and new reply gives partial patch details
        # (e.g. only quantity or only product description), merge into it instead of appending a broken row.
        if len(merged_items) == 1 and len(new_items) == 1:
            base = dict(merged_items[0])
            patch = new_items[0]
            base_incomplete = (
                base.get("quantity") is None
                or (not base.get("product_description") and not base.get("same_as_last_order"))
            )
            patch_partial = (
                patch.get("quantity") is None
                or (
                    not patch.get("product_description")
                    and not patch.get("dimensions")
                    and patch.get("ply") is None
                    and not patch.get("same_as_last_order")
                )
            )
            if base_incomplete or patch_partial:
                for key in ("product_description", "dimensions", "ply", "quantity"):
                    if patch.get(key) is not None:
                        base[key] = patch[key]
                if patch.get("same_as_last_order"):
                    base["same_as_last_order"] = True
                merged_items = [base]
            else:
                merged_items.extend(new_items)
        else:
            # Replace placeholder item lacking description/qty if user replied with specific product choices
            if all(
                (i.get("product_description") or i.get("dimensions") or i.get("ply") or i.get("same_as_last_order"))
                for i in new_items
            ):
                kept = []
                for old in merged_items:
                    if len(new_items) == 1 and old.get("quantity") is not None and new_items[0].get("quantity") is None:
                        new_items[0]["quantity"] = old["quantity"]
                        continue
                    kept.append(old)
                merged_items = kept + new_items
            else:
                merged_items.extend(new_items)

    notes_parts = [p for p in (prior_state.get("notes"), new_dict.get("notes")) if p]
    return {
        "items": merged_items,
        "due_date": new_dict.get("due_date") or prior_state.get("due_date"),
        "delivery_city": new_dict.get("delivery_city") or prior_state.get("delivery_city"),
        "notes": " | ".join(dict.fromkeys(notes_parts)) if notes_parts else None,
    }


def _compute_missing_fields(
    matched_items: list[MatchedItem],
    due_date_str: str | None,
    resolved_city: str | None,
) -> tuple[list[str], list[str]]:
    missing: list[str] = []
    prompts: list[str] = []

    if not matched_items:
        missing.append("items")
        prompts.append("Which box type (or dimensions & ply) and quantity do you need?")
    else:
        for idx, item in enumerate(matched_items, start=1):
            label = f"item_{idx}"
            if item.match_status == "ambiguous":
                opts = ", ".join(f"{c['sku']} ({c['name']})" for c in item.candidates)
                missing.append(f"{label}.product_choice")
                prompts.append(f"Please confirm which box you meant for item {idx}: {opts}.")
            elif item.match_status == "unmatched":
                missing.append(f"{label}.product")
                if item.reason == "no_previous_order":
                    prompts.append(
                        "We could not find a previous order on your account — please specify the box type, dimensions, or ply."
                    )
                else:
                    prompts.append(
                        f"Which box product do you need for item {idx}? (Please share box type, dimensions in mm, or ply.)"
                    )
            if item.quantity is None or item.quantity <= 0:
                missing.append(f"{label}.quantity")
                name_hint = item.product_name or item.source_description or f"item {idx}"
                prompts.append(f"What quantity do you need for {name_hint}?")

    if not due_date_str:
        missing.append("due_date")
        prompts.append("What is your required delivery date?")

    if not resolved_city:
        missing.append("delivery_city")
        prompts.append("Which city should we deliver this order to?")

    return missing, prompts


def _build_confirmation_emails(
    settings: Settings,
    order: Order,
    customer_name: str,
    items: list[OrderItem],
    products_by_id: dict[int, Product],
) -> tuple[str, str]:
    """First acknowledgement reply (plain + HTML): NEVER promises a price, total, or delivery date."""
    item_dicts = [
        {
            "sku": products_by_id[item.product_id].sku,
            "name": products_by_id[item.product_id].name,
            "quantity": item.quantity,
        }
        for item in items
    ]
    return render_order_received_email(
        settings=settings,
        customer_name=customer_name,
        order_number=order.order_number,
        delivery_city=order.delivery_city,
        delivery_city_source=order.delivery_city_source,
        requested_due_date=order.due_date.isoformat() if order.due_date else None,
        items=item_dicts,
    )


def _build_clarification_emails(
    settings: Settings,
    customer_name: str,
    order_number: str,
    matched_items: list[MatchedItem],
    due_date_str: str | None,
    resolved_city: str | None,
    missing_fields: list[str],
    prompts: list[str],
) -> tuple[str, str]:
    understood_rows: list[tuple[str, str]] = []
    if matched_items:
        item_bits = []
        for it in matched_items:
            name = it.product_sku or it.source_description or "box item"
            qty_txt = f"× {it.quantity}" if it.quantity else "(qty missing)"
            item_bits.append(f"{name} {qty_txt}")
        understood_rows.append(("Items", ", ".join(item_bits)))
    if due_date_str:
        understood_rows.append(("Requested Date", due_date_str))
    if resolved_city:
        understood_rows.append(("Delivery City", resolved_city))

    example_parts: list[str] = []
    for f in missing_fields:
        if f.endswith(".product_choice") or f.endswith(".product"):
            example_parts.append("BOX-MLR-E")
        elif f.endswith(".quantity"):
            example_parts.append("500 boxes")
        elif f == "items":
            example_parts.append("500 pizza boxes")
        elif f == "due_date":
            example_parts.append("by 2027-01-10")
        elif f == "delivery_city":
            example_parts.append("Nashik delivery")
    example_reply = ", ".join(dict.fromkeys(example_parts)) or "500 pizza boxes, by 2027-01-10, Nashik delivery"

    return render_clarification_email(
        settings=settings,
        customer_name=customer_name,
        order_number=order_number,
        understood_rows=understood_rows,
        missing_prompts=prompts,
        example_reply=example_reply,
    )


def _attempt_reply(
    db: Session,
    msg: OrderMessage,
    subject: str,
    body: str,
    settings: Settings,
    send_smtp: bool,
    reply_fn: ReplyFn,
    now_utc: datetime,
    html_body: str | None = None,
) -> tuple[bool, str | None]:
    """Send reply if allowed by safety & rate limits. Returns (sent_ok, block_or_error)."""
    if msg.is_auto_generated or not msg.sender_email:
        return False, "auto_or_empty_sender"

    recent_count = _count_recent_replies(db, msg.sender_email, now_utc)
    if recent_count >= settings.max_replies_per_sender_per_hour:
        _append_flag(msg, "rate_limited")
        return False, "rate_limited"

    msg.reply_subject = format_reply_subject(subject)
    msg.reply_body = body

    if not send_smtp:
        # Demo paste mode records reply text cleanly without hitting real SMTP.
        return True, "simulated"

    if reply_fn is send_threaded_reply and is_example_address(msg.sender_email):
        _append_flag(msg, "example_domain_not_sent")
        return True, "simulated_example"

    if not settings.smtp_configured:
        _append_flag(msg, "smtp_not_configured")
        return False, "smtp_not_configured"

    try:
        if reply_fn is send_threaded_reply:
            reply_fn(
                settings,
                msg.sender_email,
                subject,
                body,
                msg.message_id,
                msg.references_header,
                html_body=html_body,
            )
        else:
            reply_fn(
                settings,
                msg.sender_email,
                subject,
                body,
                msg.message_id,
                msg.references_header,
            )
        msg.reply_sent_at = now_utc
        return True, None
    except Exception as exc:
        _append_flag(msg, "smtp_failed")
        msg.error_message = sanitize_error(exc, settings)
        return False, "smtp_failed"


def _finalize_or_clarify(
    db: Session,
    msg: OrderMessage,
    customer: Customer,
    payload: ExtractedOrderPayload,
    settings: Settings,
    send_smtp: bool,
    reply_fn: ReplyFn,
) -> OrderMessage:
    now_utc = datetime.now(timezone.utc)
    ref_dt = msg.received_at or now_utc

    parsed_for_thread = ParsedEmail(
        message_id=msg.message_id,
        sender_email=msg.sender_email or customer.email,
        sender_name=msg.sender_name,
        subject=msg.subject or "Box Order Inquiry",
        raw_text=msg.raw_text,
        cleaned_text=msg.raw_text,
        received_at=ref_dt,
        in_reply_to=msg.in_reply_to,
        references_header=msg.references_header,
    )

    # Check if this belongs to an open clarification thread
    thread_order = _find_thread_order(db, parsed_for_thread, customer.id)
    is_reply_to_open_thread = thread_order is not None and (
        payload.intent == "clarification_reply"
        or bool(msg.in_reply_to)
        or payload.intent == "new_order"
    )

    # Non-order email (and not a reply to an open clarification thread) -> no order, no reply
    if payload.intent == "other" and not (thread_order is not None and msg.in_reply_to):
        msg.status = "ignored_non_order"
        msg.stage = "ignored"
        msg.extracted_json = {
            "parsed": payload.model_dump(mode="json"),
            "matched_items": [],
        }
        msg.missing_fields = []
        db.commit()
        db.refresh(msg)
        return msg

    prior_state = (
        _get_prior_draft_state(db, thread_order.id, exclude_message_id=msg.id)
        if is_reply_to_open_thread and thread_order is not None
        else None
    )
    due_date_fallback_applied = False
    if payload.due_date is None:
        fallback_due = extract_relative_due_date(
            f"{msg.subject or ''}\n{msg.raw_text}",
            ref_dt,
            settings.timezone,
        )
        if fallback_due is not None:
            payload = payload.model_copy(update={"due_date": fallback_due})
            due_date_fallback_applied = True
    merged_state = _merge_draft_state(prior_state, payload)

    matched_items = match_order_items(
        db,
        merged_state.get("items") or [],
        customer_id=customer.id,
        exclude_order_id=thread_order.id if thread_order else None,
    )

    # Resolve delivery_city: extracted/merged -> customer.city ("assumed") -> missing
    delivery_city = merged_state.get("delivery_city")
    delivery_city_source: str | None = None
    if delivery_city:
        delivery_city_source = "extracted"
    elif customer.city:
        delivery_city = customer.city
        delivery_city_source = "assumed"

    due_date_str = merged_state.get("due_date")
    due_date_obj = date.fromisoformat(due_date_str) if due_date_str else None

    missing_fields, prompts = _compute_missing_fields(matched_items, due_date_str, delivery_city)

    if any(i.match_status == "ambiguous" for i in matched_items):
        _append_flag(msg, "ambiguous_product")

    msg.stage = "matched"
    msg.extracted_json = {
        "parsed": payload.model_dump(mode="json"),
        "draft_state": merged_state,
        "matched_items": [i.to_dict() for i in matched_items],
        "delivery_city_resolved": delivery_city,
        "delivery_city_source": delivery_city_source,
        **({"due_date_source": "relative_fallback"} if due_date_fallback_applied else {}),
    }
    msg.missing_fields = missing_fields
    db.commit()

    # Complete -> create/update Order with status='received', DB prices ONLY, send confirmation
    if not missing_fields:
        products = db.scalars(
            select(Product).where(Product.id.in_([i.product_id for i in matched_items if i.product_id]))
        ).all()
        products_by_id = {p.id: p for p in products}

        if thread_order is not None and is_reply_to_open_thread:
            order = db.scalars(
                select(Order).options(selectinload(Order.items)).where(Order.id == thread_order.id)
            ).one()
            order.items.clear()
            db.flush()
        else:
            order_dt = ref_dt.date()
            order = Order(
                order_number=_next_order_number(db, order_dt),
                customer_id=customer.id,
                order_date=order_dt,
                priority="normal",
                status=OrderStatus.RECEIVED.value,
                total_amount=Decimal("0.00"),
            )
            db.add(order)
            db.flush()

        order.due_date = due_date_obj
        order.delivery_city = delivery_city
        order.delivery_city_source = delivery_city_source
        order.status = OrderStatus.RECEIVED.value
        order.notes = merged_state.get("notes")

        total_amount = Decimal("0.00")
        created_items: list[OrderItem] = []
        for item in matched_items:
            assert item.product_id is not None and item.quantity is not None
            product = products_by_id[item.product_id]
            unit_price = product.unit_price.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
            line_total = (unit_price * Decimal(item.quantity)).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
            total_amount += line_total
            oi = OrderItem(
                order_id=order.id,
                product_id=product.id,
                quantity=item.quantity,
                unit_price=unit_price,
                line_total=line_total,
            )
            db.add(oi)
            created_items.append(oi)

        order.total_amount = total_amount
        msg.order_id = order.id
        msg.error_message = None
        db.commit()
        db.refresh(order)
        db.refresh(msg)

        # Trigger pure-Python feasibility check automatically; never break intake on failure
        try:
            run_feasibility_check(db, order.id)
        except Exception as exc:
            logger.warning("Automatic feasibility check failed for order %s: %s", order.order_number, exc)
            db.rollback()
            order = db.get(Order, order.id)
            msg = db.get(OrderMessage, msg.id)

        # Auto-draft quotation (awaiting_approval); never break intake or feasibility on failure
        try:
            from app.services.quotations import create_or_refresh_draft_quotation

            create_or_refresh_draft_quotation(db, order.id, settings=settings)
            order = db.get(Order, order.id)
            msg = db.get(OrderMessage, msg.id)
        except Exception as exc:
            logger.warning("Automatic draft quotation failed for order %s: %s", order.order_number, exc)
            db.rollback()
            order = db.get(Order, order.id)
            msg = db.get(OrderMessage, msg.id)

        reply_body, reply_html = _build_confirmation_emails(
            settings, order, customer.name, created_items, products_by_id
        )
        sent_ok, err = _attempt_reply(
            db,
            msg,
            subject=msg.subject or order.order_number,
            body=reply_body,
            settings=settings,
            send_smtp=send_smtp,
            reply_fn=reply_fn,
            now_utc=now_utc,
            html_body=reply_html,
        )
        if not sent_ok and err == "smtp_failed":
            msg.status = "reply_failed"
            msg.stage = "order_created"
        else:
            msg.status = "processed_order"
            msg.stage = "order_created"
        db.commit()
        db.refresh(msg)
        return msg

    # Incomplete -> create/update draft Order in needs_clarification
    if thread_order is not None and is_reply_to_open_thread:
        order = thread_order
    else:
        order_dt = ref_dt.date()
        order = Order(
            order_number=_next_order_number(db, order_dt),
            customer_id=customer.id,
            order_date=order_dt,
            priority="normal",
            status=OrderStatus.NEEDS_CLARIFICATION.value,
            total_amount=Decimal("0.00"),
            clarification_count=0,
        )
        db.add(order)
        db.flush()

    order.due_date = due_date_obj
    order.delivery_city = delivery_city
    order.delivery_city_source = delivery_city_source
    order.status = OrderStatus.NEEDS_CLARIFICATION.value
    order.notes = merged_state.get("notes")
    msg.order_id = order.id

    # Enforce max clarification replies per order (default 2) -> escalate to human
    if order.clarification_count >= settings.max_clarification_replies:
        _append_flag(msg, "escalated_max_clarifications")
        msg.status = "escalated"
        msg.stage = "escalated"
        db.commit()
        db.refresh(msg)
        return msg

    clarification_body, clarification_html = _build_clarification_emails(
        settings=settings,
        customer_name=customer.name,
        order_number=order.order_number,
        matched_items=matched_items,
        due_date_str=due_date_str,
        resolved_city=delivery_city,
        missing_fields=missing_fields,
        prompts=prompts,
    )
    sent_ok, err = _attempt_reply(
        db,
        msg,
        subject=msg.subject or order.order_number,
        body=clarification_body,
        settings=settings,
        send_smtp=send_smtp,
        reply_fn=reply_fn,
        now_utc=now_utc,
        html_body=clarification_html,
    )
    if sent_ok:
        order.clarification_count += 1
        msg.status = "merged_clarification" if prior_state else "needs_clarification"
        msg.stage = "asked_customer"
        msg.error_message = None
    elif err == "rate_limited":
        msg.status = "needs_clarification"
        msg.stage = "asked_customer"
    elif err == "smtp_failed":
        msg.status = "reply_failed"
        msg.stage = "failed"
    else:
        msg.status = "needs_clarification"
        msg.stage = "asked_customer"

    db.commit()
    db.refresh(msg)
    return msg


def process_incoming_email(
    db: Session,
    parsed: ParsedEmail,
    settings: Settings,
    channel: str = "email",
    send_smtp: bool = True,
    extractor_fn: ExtractorFn = extract_order_with_gemini,
    reply_fn: ReplyFn = send_threaded_reply,
) -> tuple[OrderMessage, bool]:
    """Process an email through the full intake pipeline.

    Returns (OrderMessage, is_duplicate).
    """
    # 1. Deduplicate by Message-ID
    if parsed.message_id:
        existing = db.scalars(
            select(OrderMessage).where(OrderMessage.message_id == parsed.message_id)
        ).first()
        if existing is not None:
            return existing, True

    # 2. Save raw message immediately before any LLM/SMTP calls
    msg = OrderMessage(
        message_id=unfold_header_value(parsed.message_id) or None,
        in_reply_to=unfold_header_value(parsed.in_reply_to) or None,
        references_header=unfold_header_value(parsed.references_header) or None,
        sender_email=unfold_header_value(parsed.sender_email).lower() or None,
        sender_name=unfold_header_value(parsed.sender_name) or None,
        subject=unfold_header_value(parsed.subject) or None,
        received_at=parsed.received_at,
        raw_text=parsed.raw_text,
        channel=channel,
        status="pending",
        stage="received",
        flags=[],
        is_auto_generated=parsed.is_auto_generated,
    )
    db.add(msg)
    db.commit()
    db.refresh(msg)

    # 3. Auto-generated / no-reply / own-address safety check (applies even in DEMO_MODE)
    if parsed.is_auto_generated:
        _append_flag(msg, "auto_generated")
        if parsed.auto_reason:
            _append_flag(msg, parsed.auto_reason)
        msg.status = "ignored_auto"
        msg.stage = "ignored"
        db.commit()
        db.refresh(msg)
        return msg, False

    # 3b. Plain-Python quotation reply check (accept / reject / unclear / wrong sender / expired)
    from app.services.quotations import (
        find_quoted_order_quotation_for_reply,
        handle_quotation_customer_reply,
    )

    quoted_qtn = find_quoted_order_quotation_for_reply(db, parsed)
    if quoted_qtn is not None:
        handled = handle_quotation_customer_reply(db, msg, parsed, quoted_qtn, settings)
        return handled, False

    # 4. Customer lookup (DEMO_MODE creates "unverified guest"; otherwise flag human review)
    customer = db.scalars(
        select(Customer).where(func.lower(Customer.email) == parsed.sender_email.lower())
    ).first()
    if customer is None:
        if settings.demo_mode:
            guest_name = parsed.sender_name or parsed.sender_email.split("@", 1)[0].replace(".", " ").title()
            customer = Customer(
                name=guest_name,
                company_type="unverified guest",
                email=parsed.sender_email.lower(),
                city=None,
                is_guest=True,
            )
            db.add(customer)
            db.flush()
            msg.customer_id = customer.id
            _append_flag(msg, "guest_customer")
            db.commit()
        else:
            _append_flag(msg, "unknown_sender")
            msg.status = "needs_human_review"
            msg.stage = "human_review"
            db.commit()
            db.refresh(msg)
            return msg, False
    else:
        msg.customer_id = customer.id
        if customer.is_guest:
            _append_flag(msg, "guest_customer")
        db.commit()

    # 5. Flag obvious prompt-injection attempts (email is still processed strictly as data)
    if detect_prompt_injection(parsed.cleaned_text) or detect_prompt_injection(parsed.subject):
        _append_flag(msg, "prompt_injection_suspected")

    # 6. LLM extraction
    msg.stage = "extracting"
    db.commit()
    try:
        payload = extractor_fn(parsed.cleaned_text, parsed.subject, parsed.received_at, settings)
    except Exception as exc:
        _append_flag(msg, "llm_failed")
        msg.status = "extraction_failed"
        msg.stage = "failed"
        msg.error_message = sanitize_error(exc, settings)
        db.commit()
        db.refresh(msg)
        return msg, False

    msg = _finalize_or_clarify(
        db=db,
        msg=msg,
        customer=customer,
        payload=payload,
        settings=settings,
        send_smtp=send_smtp,
        reply_fn=reply_fn,
    )
    return msg, False


def retry_order_message(
    db: Session,
    message_id: int,
    settings: Settings,
    send_smtp: bool = True,
    extractor_fn: ExtractorFn = extract_order_with_gemini,
    reply_fn: ReplyFn = send_threaded_reply,
) -> OrderMessage:
    msg = db.get(OrderMessage, message_id)
    if msg is None:
        raise LookupError(f"Message {message_id} not found.")

    if msg.is_auto_generated:
        raise ValueError("Cannot retry auto-generated message.")

    if msg.status == "reply_failed":
        if not msg.reply_body:
            raise ValueError("No stored reply body to resend.")
        order = db.get(Order, msg.order_id) if msg.order_id else None
        is_clarification = order is not None and order.status == OrderStatus.NEEDS_CLARIFICATION.value
        if is_clarification and order.clarification_count >= settings.max_clarification_replies:
            _append_flag(msg, "escalated_max_clarifications")
            msg.status = "escalated"
            msg.stage = "escalated"
            db.commit()
            db.refresh(msg)
            return msg

        now_utc = datetime.now(timezone.utc)
        sent_ok, err = _attempt_reply(
            db,
            msg,
            subject=msg.subject or (order.order_number if order else "Your Box Order"),
            body=msg.reply_body,
            settings=settings,
            send_smtp=send_smtp,
            reply_fn=reply_fn,
            now_utc=now_utc,
        )
        if sent_ok:
            msg.flags = [f for f in (msg.flags or []) if f != "smtp_failed"]
            msg.error_message = None
            if is_clarification and order is not None:
                order.clarification_count += 1
                msg.status = "needs_clarification"
                msg.stage = "asked_customer"
            else:
                msg.status = "processed_order"
                msg.stage = "order_created"
        elif err == "rate_limited":
            msg.status = "needs_clarification" if is_clarification else "processed_order"
        db.commit()
        db.refresh(msg)
        return msg

    if msg.status in {"extraction_failed", "pending"}:
        customer = db.get(Customer, msg.customer_id) if msg.customer_id else None
        if customer is None:
            raise ValueError("Cannot retry extraction without a linked customer.")
        msg.flags = [f for f in (msg.flags or []) if f != "llm_failed"]
        msg.error_message = None
        msg.stage = "extracting"
        db.commit()
        try:
            payload = extractor_fn(
                msg.raw_text,
                msg.subject or "",
                msg.received_at or datetime.now(timezone.utc),
                settings,
            )
        except Exception as exc:
            _append_flag(msg, "llm_failed")
            msg.status = "extraction_failed"
            msg.stage = "failed"
            msg.error_message = sanitize_error(exc, settings)
            db.commit()
            db.refresh(msg)
            return msg

        return _finalize_or_clarify(
            db=db,
            msg=msg,
            customer=customer,
            payload=payload,
            settings=settings,
            send_smtp=send_smtp,
            reply_fn=reply_fn,
        )

    raise ValueError(f"Message status '{msg.status}' does not require retry.")
