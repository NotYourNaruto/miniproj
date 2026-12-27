from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from app.config import get_settings
from app.database import get_db
from app.models import OrderMessage
from app.schemas import CustomerSummary, OrderMessageRead, PasteEmailRequest, PollerStatusRead
from app.services.email_client import build_parsed_email_from_paste
from app.services.email_poller import poll_once, poller_state
from app.services.intake_pipeline import process_incoming_email, retry_order_message

router = APIRouter(prefix="/api/inbox", tags=["inbox"])


def _to_message_read(msg: OrderMessage) -> OrderMessageRead:
    return OrderMessageRead(
        id=msg.id,
        message_id=msg.message_id,
        in_reply_to=msg.in_reply_to,
        sender_email=msg.sender_email,
        sender_name=msg.sender_name,
        subject=msg.subject,
        received_at=msg.received_at,
        raw_text=msg.raw_text,
        channel=msg.channel,
        status=msg.status,
        stage=msg.stage,
        extracted_json=msg.extracted_json,
        missing_fields=msg.missing_fields,
        flags=msg.flags,
        error_message=msg.error_message,
        reply_subject=msg.reply_subject,
        reply_body=msg.reply_body,
        reply_sent_at=msg.reply_sent_at,
        is_auto_generated=msg.is_auto_generated,
        customer=CustomerSummary.model_validate(msg.customer) if msg.customer else None,
        order_id=msg.order_id,
        order_number=msg.order.order_number if msg.order else None,
        order_status=msg.order.status if msg.order else None,
        order_clarification_count=msg.order.clarification_count if msg.order else None,
        created_at=msg.created_at,
    )


@router.get("", response_model=list[OrderMessageRead])
def list_inbox_messages(
    status: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
) -> list[OrderMessageRead]:
    stmt = (
        select(OrderMessage)
        .options(joinedload(OrderMessage.customer), joinedload(OrderMessage.order))
        .order_by(OrderMessage.id.desc())
        .offset(offset)
        .limit(limit)
    )
    if status:
        stmt = stmt.where(OrderMessage.status == status)
    messages = db.scalars(stmt).all()
    return [_to_message_read(msg) for msg in messages]


@router.get("/status", response_model=PollerStatusRead)
def get_inbox_status() -> PollerStatusRead:
    cfg = get_settings()
    order_email = cfg.order_email_address
    if order_email and order_email.startswith("your-"):
        order_email = ""
    return PollerStatusRead(
        poll_enabled=cfg.email_poll_enabled,
        imap_configured=cfg.imap_configured,
        smtp_configured=cfg.smtp_configured,
        gemini_configured=bool(cfg.gemini_api_key and not cfg.gemini_api_key.startswith("your-")),
        gemini_model=cfg.gemini_model,
        demo_mode=cfg.demo_mode,
        order_email_address=order_email or None,
        timezone=cfg.timezone,
        poll_interval_seconds=cfg.email_poll_interval_seconds,
        max_clarification_replies=cfg.max_clarification_replies,
        max_replies_per_sender_per_hour=cfg.max_replies_per_sender_per_hour,
        last_poll_at=poller_state.last_poll_at,
        last_poll_error=poller_state.last_poll_error,
        is_polling_loop_running=poller_state.is_running,
    )


@router.post("/paste", response_model=OrderMessageRead)
def paste_email(
    payload: PasteEmailRequest,
    db: Session = Depends(get_db),
) -> OrderMessageRead:
    cfg = get_settings()
    parsed = build_parsed_email_from_paste(
        sender_email=payload.sender_email,
        sender_name=payload.sender_name,
        subject=payload.subject,
        body=payload.body,
        own_addresses=cfg.own_addresses,
        received_at=payload.received_at,
        in_reply_to=payload.in_reply_to,
        message_id=payload.message_id,
    )
    msg, _is_dup = process_incoming_email(
        db=db,
        parsed=parsed,
        settings=cfg,
        channel="paste",
        send_smtp=False,
    )
    reloaded = db.scalars(
        select(OrderMessage)
        .options(joinedload(OrderMessage.customer), joinedload(OrderMessage.order))
        .where(OrderMessage.id == msg.id)
    ).one()
    return _to_message_read(reloaded)


@router.post("/{message_id}/retry", response_model=OrderMessageRead)
def retry_message(
    message_id: int,
    db: Session = Depends(get_db),
) -> OrderMessageRead:
    cfg = get_settings()
    try:
        msg = retry_order_message(
            db=db,
            message_id=message_id,
            settings=cfg,
            send_smtp=cfg.smtp_configured,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    reloaded = db.scalars(
        select(OrderMessage)
        .options(joinedload(OrderMessage.customer), joinedload(OrderMessage.order))
        .where(OrderMessage.id == msg.id)
    ).one()
    return _to_message_read(reloaded)


@router.post("/poll")
async def trigger_manual_poll() -> dict[str, int | str | None]:
    cfg = get_settings()
    return await asyncio.to_thread(poll_once, cfg)
