from __future__ import annotations

import asyncio
import imaplib
import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.database import SessionLocal
from app.models import AppState
from app.services.email_client import (
    ParsedEmail,
    fetch_order_emails_since_uid,
    get_mailbox_snapshot,
    mark_email_seen,
    sanitize_error,
    send_threaded_reply,
)
from app.services.extractor import extract_order_with_gemini
from app.services.intake_pipeline import ExtractorFn, ReplyFn, process_incoming_email

logger = logging.getLogger(__name__)

STATE_LAST_UID = "imap_last_uid"
STATE_UIDVALIDITY = "imap_uidvalidity"

_poll_lock = threading.Lock()


@dataclass
class PollerState:
    is_running: bool = False
    last_poll_at: datetime | None = None
    last_poll_error: str | None = None
    task: asyncio.Task | None = None


poller_state = PollerState()


def _get_state(db: Session, key: str) -> str | None:
    row = db.get(AppState, key)
    return row.value if row is not None else None


def _set_state(db: Session, key: str, value: str) -> None:
    row = db.get(AppState, key)
    if row is None:
        db.add(AppState(key=key, value=value))
    else:
        row.value = value
    db.commit()


def poll_once(
    settings: Settings | None = None,
    session_factory=SessionLocal,
    imap_cls=imaplib.IMAP4_SSL,
    extractor_fn: ExtractorFn = extract_order_with_gemini,
    reply_fn: ReplyFn = send_threaded_reply,
) -> dict[str, int | str | None]:
    if not _poll_lock.acquire(blocking=False):
        return {"fetched": 0, "processed": 0, "duplicates": 0, "error": None, "skipped": "poll_in_progress"}

    try:
        cfg = settings or get_settings()
        poller_state.last_poll_at = datetime.now(timezone.utc)
        if not cfg.imap_configured:
            poller_state.last_poll_error = "IMAP credentials are not configured."
            return {"fetched": 0, "processed": 0, "duplicates": 0, "error": poller_state.last_poll_error}
        if not cfg.order_address:
            poller_state.last_poll_error = "ORDER_ADDRESS is not configured."
            return {"fetched": 0, "processed": 0, "duplicates": 0, "error": poller_state.last_poll_error}

        with session_factory() as db:
            stored_uid_raw = _get_state(db, STATE_LAST_UID)
            stored_uidvalidity = _get_state(db, STATE_UIDVALIDITY)

            # First start: baseline at current UIDNEXT - 1 so NO existing mail is ever touched.
            if stored_uid_raw is None:
                try:
                    uidvalidity, uidnext = get_mailbox_snapshot(cfg, imap_cls=imap_cls)
                except Exception as exc:
                    err = sanitize_error(exc, cfg)
                    poller_state.last_poll_error = err
                    logger.warning("IMAP initial baseline failed: %s", err)
                    return {"fetched": 0, "processed": 0, "duplicates": 0, "error": err}

                baseline_uid = max(0, (uidnext - 1) if uidnext is not None else 0)
                if uidvalidity:
                    _set_state(db, STATE_UIDVALIDITY, uidvalidity)
                _set_state(db, STATE_LAST_UID, str(baseline_uid))
                poller_state.last_poll_error = None
                return {
                    "fetched": 0,
                    "processed": 0,
                    "duplicates": 0,
                    "baseline_uid": baseline_uid,
                    "error": None,
                }

            last_uid = int(stored_uid_raw)
            processed = 0
            duplicates = 0
            mark_seen_error: str | None = None

            def handle_verified_email(parsed: ParsedEmail, uid_int: int) -> None:
                nonlocal processed, duplicates, mark_seen_error
                msg, is_dup = process_incoming_email(
                    db=db,
                    parsed=parsed,
                    settings=cfg,
                    channel="email",
                    send_smtp=cfg.smtp_configured,
                    extractor_fn=extractor_fn,
                    reply_fn=reply_fn,
                )
                if is_dup:
                    duplicates += 1
                else:
                    processed += 1

                # Mark \Seen ONLY AFTER verified ORDER_ADDRESS email is committed to SQLite
                if parsed.imap_uid and msg.id is not None:
                    try:
                        mark_email_seen(cfg, parsed.imap_uid, imap_cls=imap_cls)
                    except Exception as exc:
                        mark_seen_error = f"mark_seen failed: {sanitize_error(exc, cfg)}"
                        logger.warning("Failed to mark UID %s seen: %s", parsed.imap_uid, mark_seen_error)

                # Persist UID immediately so a later EOF drop never loses progress
                cur = int(_get_state(db, STATE_LAST_UID) or "0")
                if uid_int > cur:
                    _set_state(db, STATE_LAST_UID, str(uid_int))

            try:
                result = fetch_order_emails_since_uid(
                    cfg,
                    last_uid=last_uid,
                    expected_uidvalidity=stored_uidvalidity,
                    on_email=handle_verified_email,
                    imap_cls=imap_cls,
                )
            except Exception as exc:
                err = sanitize_error(exc, cfg)
                poller_state.last_poll_error = err
                logger.warning("IMAP poll failed: %s", err)
                return {
                    "fetched": processed + duplicates,
                    "processed": processed,
                    "duplicates": duplicates,
                    "error": err,
                }

            if result.get("uidvalidity_changed"):
                baseline_uid = int(result.get("new_last_uid") or 0)
                if result.get("uidvalidity"):
                    _set_state(db, STATE_UIDVALIDITY, str(result["uidvalidity"]))
                _set_state(db, STATE_LAST_UID, str(baseline_uid))
                poller_state.last_poll_error = None
                return {
                    "fetched": 0,
                    "processed": 0,
                    "duplicates": 0,
                    "baseline_uid": baseline_uid,
                    "error": None,
                }

            if result.get("uidvalidity"):
                _set_state(db, STATE_UIDVALIDITY, str(result["uidvalidity"]))
            new_last_uid = int(result.get("new_last_uid") or last_uid)
            cur_last_uid = int(_get_state(db, STATE_LAST_UID) or "0")
            if new_last_uid > cur_last_uid:
                _set_state(db, STATE_LAST_UID, str(new_last_uid))

            if mark_seen_error:
                poller_state.last_poll_error = mark_seen_error
                return {
                    "fetched": int(result["fetched"] or 0),
                    "processed": processed,
                    "duplicates": duplicates,
                    "error": mark_seen_error,
                }

            # Clear any previous warning after a clean successful poll
            poller_state.last_poll_error = None
            return {
                "fetched": int(result["fetched"] or 0),
                "processed": processed,
                "duplicates": duplicates,
                "error": None,
            }
    finally:
        _poll_lock.release()


async def _poll_loop() -> None:
    poller_state.is_running = True
    try:
        while True:
            cfg = get_settings()
            if cfg.email_poll_enabled and cfg.imap_configured:
                await asyncio.to_thread(poll_once, cfg)
            await asyncio.sleep(cfg.email_poll_interval_seconds)
    except asyncio.CancelledError:
        pass
    finally:
        poller_state.is_running = False


def start_poller() -> None:
    cfg = get_settings()
    if not cfg.email_poll_enabled:
        return
    if poller_state.task is None or poller_state.task.done():
        poller_state.task = asyncio.create_task(_poll_loop())


async def stop_poller() -> None:
    if poller_state.task is not None and not poller_state.task.done():
        poller_state.task.cancel()
        try:
            await poller_state.task
        except asyncio.CancelledError:
            pass
    poller_state.task = None
    poller_state.is_running = False
