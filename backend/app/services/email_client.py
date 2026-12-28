from __future__ import annotations

import email
import imaplib
import re
import smtplib
import socket
import ssl
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.header import decode_header, make_header
from email.message import EmailMessage, Message
from email.utils import formataddr, getaddresses, parseaddr, parsedate_to_datetime
from html import unescape
from uuid import uuid4

from app.config import Settings

AUTO_SENDER_TOKENS = (
    "no-reply",
    "noreply",
    "do-not-reply",
    "donotreply",
    "mailer-daemon",
    "postmaster",
    "auto-reply",
    "autoreply",
    "bounces",
)

AUTO_PRECEDENCE_VALUES = {"bulk", "junk", "list", "auto_reply", "auto-reply"}


@dataclass
class ParsedEmail:
    message_id: str | None
    sender_email: str
    sender_name: str | None
    subject: str
    raw_text: str
    cleaned_text: str
    received_at: datetime
    in_reply_to: str | None = None
    references_header: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    imap_uid: str | None = None
    is_auto_generated: bool = False
    auto_reason: str | None = None


def sanitize_error(err: Exception | str, settings: Settings | None = None) -> str:
    msg = str(err)
    if settings is not None:
        for secret in (settings.gemini_api_key, settings.imap_password, settings.smtp_password):
            if secret and len(secret) >= 4:
                msg = msg.replace(secret, "***REDACTED***")
    msg = re.sub(r"AIza[0-9A-Za-z\-_]{10,}", "***REDACTED***", msg)
    return msg[:500]


def unfold_header_value(value: str | None) -> str:
    """Unfold RFC 5322 folded headers and collapse all CR/LF/control whitespace."""
    if not value:
        return ""
    unfolded = re.sub(r"[\r\n\t]+", " ", str(value))
    return re.sub(r"\s+", " ", unfolded).strip()


def _build_references_header(references: str | None, in_reply_to: str | None) -> str | None:
    seen: set[str] = set()
    tokens: list[str] = []
    for raw in (references, in_reply_to):
        if not raw:
            continue
        for tok in unfold_header_value(raw).split():
            if tok and tok not in seen:
                seen.add(tok)
                tokens.append(tok)
    return " ".join(tokens) or None


def _decode_header_value(raw: str | None) -> str:
    if not raw:
        return ""
    try:
        return unfold_header_value(str(make_header(decode_header(raw))))
    except Exception:
        return unfold_header_value(raw)


def _strip_html(html_text: str) -> str:
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html_text, flags=re.I | re.S)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"</p\s*>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = unescape(text)
    return re.sub(r"[ \t]+", " ", text).strip()


def _extract_body(msg: Message) -> str:
    plain_parts: list[str] = []
    html_parts: list[str] = []

    if msg.is_multipart():
        for part in msg.walk():
            disposition = str(part.get("Content-Disposition", "")).lower()
            if "attachment" in disposition:
                continue
            ctype = part.get_content_type()
            payload = part.get_payload(decode=True)
            if payload is None:
                continue
            charset = part.get_content_charset() or "utf-8"
            try:
                decoded = payload.decode(charset, errors="replace")
            except LookupError:
                decoded = payload.decode("utf-8", errors="replace")
            if ctype == "text/plain":
                plain_parts.append(decoded)
            elif ctype == "text/html":
                html_parts.append(decoded)
    else:
        payload = msg.get_payload(decode=True)
        if payload is not None:
            charset = msg.get_content_charset() or "utf-8"
            try:
                decoded = payload.decode(charset, errors="replace")
            except LookupError:
                decoded = payload.decode("utf-8", errors="replace")
            if msg.get_content_type() == "text/html":
                html_parts.append(decoded)
            else:
                plain_parts.append(decoded)

    if plain_parts:
        return "\n".join(plain_parts).strip()
    if html_parts:
        return _strip_html("\n".join(html_parts))
    return ""


def strip_quoted_reply(text: str) -> str:
    """Remove trailing quoted reply threads while preserving new customer content."""
    lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if re.match(r"^On .+ wrote:\s*$", stripped, flags=re.I):
            break
        if re.match(r"^-{2,}\s*Original Message\s*-{2,}$", stripped, flags=re.I):
            break
        if stripped.startswith("From:") and lines:
            break
        if stripped.startswith(">"):
            continue
        lines.append(line)
    cleaned = "\n".join(lines).strip()
    return cleaned or text.strip()


def recipient_headers_match(msg: Message, target_address: str) -> bool:
    """Return True only if target_address appears in the email's To or Cc headers."""
    target = (target_address or "").strip().lower()
    if not target:
        return False
    raw_recipients: list[str] = []
    for header_name in ("To", "Cc"):
        values = msg.get_all(header_name) or []
        for val in values:
            raw_recipients.append(_decode_header_value(val))
    for _name, addr in getaddresses(raw_recipients):
        if addr.strip().lower() == target:
            return True
    return False


def recipient_header_bytes_match(header_bytes: bytes, target_address: str) -> bool:
    msg = email.message_from_bytes(header_bytes)
    return recipient_headers_match(msg, target_address)


def detect_auto_generated(
    sender_email: str,
    headers: dict[str, str],
    own_addresses: set[str],
) -> tuple[bool, str | None]:
    normalized_sender = (sender_email or "").strip().lower()
    if not normalized_sender:
        return True, "empty_sender"

    if normalized_sender in own_addresses:
        return True, "own_address"

    local_part = normalized_sender.split("@", 1)[0]
    for token in AUTO_SENDER_TOKENS:
        if token in local_part:
            return True, f"auto_sender:{token}"

    lower_headers = {k.lower(): v.strip() for k, v in headers.items() if v is not None}

    auto_submitted = lower_headers.get("auto-submitted", "").lower()
    if auto_submitted and auto_submitted != "no":
        return True, f"auto_submitted:{auto_submitted}"

    precedence = lower_headers.get("precedence", "").lower()
    if precedence in AUTO_PRECEDENCE_VALUES:
        return True, f"precedence:{precedence}"

    if lower_headers.get("x-auto-response-suppress"):
        return True, "x-auto-response-suppress"

    if lower_headers.get("x-autoreply", "").lower() in {"yes", "true", "1"}:
        return True, "x-autoreply"

    if lower_headers.get("list-id") or lower_headers.get("list-unsubscribe"):
        return True, "mailing_list_header"

    return False, None


def parse_raw_email_bytes(
    raw_bytes: bytes,
    own_addresses: set[str],
    imap_uid: str | None = None,
) -> ParsedEmail:
    msg = email.message_from_bytes(raw_bytes)
    headers = {k.lower(): _decode_header_value(v) for k, v in msg.items()}

    raw_from = _decode_header_value(msg.get("From"))
    sender_name, sender_email = parseaddr(raw_from)
    sender_email = sender_email.strip().lower()
    sender_name = sender_name.strip() or None

    subject = _decode_header_value(msg.get("Subject")) or "(No Subject)"
    message_id = unfold_header_value(msg.get("Message-ID")) or None
    in_reply_to = unfold_header_value(msg.get("In-Reply-To")) or None
    references_header = unfold_header_value(msg.get("References")) or None

    received_at = datetime.now(timezone.utc)
    raw_date = msg.get("Date")
    if raw_date:
        try:
            dt = parsedate_to_datetime(raw_date)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            received_at = dt.astimezone(timezone.utc)
        except Exception:
            pass

    raw_text = _extract_body(msg)
    cleaned_text = strip_quoted_reply(raw_text)
    is_auto, auto_reason = detect_auto_generated(sender_email, headers, own_addresses)

    return ParsedEmail(
        message_id=message_id,
        sender_email=sender_email,
        sender_name=sender_name,
        subject=subject,
        raw_text=raw_text,
        cleaned_text=cleaned_text,
        received_at=received_at,
        in_reply_to=in_reply_to,
        references_header=references_header,
        headers=headers,
        imap_uid=imap_uid,
        is_auto_generated=is_auto,
        auto_reason=auto_reason,
    )


def build_parsed_email_from_paste(
    sender_email: str,
    subject: str,
    body: str,
    own_addresses: set[str],
    sender_name: str | None = None,
    received_at: datetime | None = None,
    in_reply_to: str | None = None,
    message_id: str | None = None,
    headers: dict[str, str] | None = None,
) -> ParsedEmail:
    cleaned_sender = unfold_header_value(sender_email).lower()
    hdrs = {unfold_header_value(k).lower(): unfold_header_value(v) for k, v in (headers or {}).items()}
    ts = received_at or datetime.now(timezone.utc)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    is_auto, auto_reason = detect_auto_generated(cleaned_sender, hdrs, own_addresses)
    clean_in_reply_to = unfold_header_value(in_reply_to) or None
    return ParsedEmail(
        message_id=unfold_header_value(message_id or f"<paste-{uuid4()}@local>") or f"<paste-{uuid4()}@local>",
        sender_email=cleaned_sender,
        sender_name=unfold_header_value(sender_name) or None,
        subject=unfold_header_value(subject) or "Box Order Inquiry",
        raw_text=body.strip(),
        cleaned_text=strip_quoted_reply(body.strip()),
        received_at=ts.astimezone(timezone.utc),
        in_reply_to=clean_in_reply_to,
        references_header=clean_in_reply_to,
        headers=hdrs,
        imap_uid=None,
        is_auto_generated=is_auto,
        auto_reason=auto_reason,
    )


def _open_imap(settings: Settings, imap_cls=imaplib.IMAP4_SSL):
    return imap_cls(settings.imap_host, settings.imap_port, timeout=settings.imap_timeout_seconds)


def _close_imap_safely(client) -> None:
    if client is None:
        return
    try:
        client.close()
    except Exception:
        pass
    try:
        client.logout()
    except Exception:
        pass
    sock = getattr(client, "sock", None)
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        try:
            sock.close()
        except Exception:
            pass


def _parse_mailbox_status(status_data: list | None) -> tuple[str | None, int | None]:
    if not status_data:
        return None, None
    joined = " ".join(
        item.decode("ascii", errors="ignore") if isinstance(item, (bytes, bytearray)) else str(item)
        for item in status_data
    )
    uv_match = re.search(r"UIDVALIDITY\s+(\d+)", joined, flags=re.I)
    un_match = re.search(r"UIDNEXT\s+(\d+)", joined, flags=re.I)
    uidvalidity = uv_match.group(1) if uv_match else None
    uidnext = int(un_match.group(1)) if un_match else None
    return uidvalidity, uidnext


def _extract_fetch_payload(msg_data: list | None) -> bytes | None:
    if not msg_data:
        return None
    for item in msg_data:
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
            return bytes(item[1])
    return None


def get_mailbox_snapshot(settings: Settings, imap_cls=imaplib.IMAP4_SSL) -> tuple[str | None, int | None]:
    """Open a fresh IMAP connection, read (UIDVALIDITY, UIDNEXT) for INBOX, and close cleanly."""
    if not settings.imap_configured:
        return None, None
    client = None
    try:
        client = _open_imap(settings, imap_cls=imap_cls)
        client.login(settings.imap_user, settings.imap_password)
        status, status_data = client.status("INBOX", "(UIDVALIDITY UIDNEXT)")
        if status != "OK":
            raise RuntimeError(f"IMAP STATUS failed: {status}")
        return _parse_mailbox_status(status_data)
    finally:
        _close_imap_safely(client)


def fetch_order_emails_since_uid(
    settings: Settings,
    last_uid: int,
    expected_uidvalidity: str | None = None,
    on_email: Callable[[ParsedEmail, int], None] | None = None,
    imap_cls=imaplib.IMAP4_SSL,
) -> dict[str, int | str | bool | None]:
    """Fetch ONLY unread mail addressed (To or Cc) to ORDER_ADDRESS with UID > last_uid.

    - Uses a fresh IMAP connection with timeout and closes it cleanly.
    - Checks UIDVALIDITY first; resets safely without touching old mail if changed.
    - Filters server-side via UID range + UNSEEN + OR TO/CC ORDER_ADDRESS.
    - Verifies To/Cc headers ONLY before ever fetching BODY.PEEK[].
    - Never fetches bodies of, saves, marks, or replies to any other mail.
    - Invokes on_email(parsed, uid_int) immediately per verified message so a mid-batch
      EOF drop never loses previously processed messages.
    """
    if not settings.imap_configured or not settings.order_address:
        return {"fetched": 0, "new_last_uid": last_uid, "uidvalidity": None, "uidvalidity_changed": False}

    target_addr = settings.order_address.strip()
    fetched_count = 0
    advanced_uid = last_uid
    client = None

    try:
        client = _open_imap(settings, imap_cls=imap_cls)
        client.login(settings.imap_user, settings.imap_password)

        st_code, st_data = client.status("INBOX", "(UIDVALIDITY UIDNEXT)")
        if st_code != "OK":
            raise RuntimeError(f"IMAP STATUS failed: {st_code}")
        uidvalidity, uidnext = _parse_mailbox_status(st_data)
        snapshot_max_uid = (uidnext - 1) if uidnext is not None and uidnext > 0 else last_uid

        if expected_uidvalidity and uidvalidity and uidvalidity != expected_uidvalidity:
            return {
                "fetched": 0,
                "new_last_uid": max(0, snapshot_max_uid),
                "uidvalidity": uidvalidity,
                "uidvalidity_changed": True,
            }

        # Fast path: no new mail since last_uid
        if uidnext is not None and snapshot_max_uid <= last_uid:
            return {
                "fetched": 0,
                "new_last_uid": last_uid,
                "uidvalidity": uidvalidity,
                "uidvalidity_changed": False,
            }

        client.select("INBOX", readonly=True)
        quoted_addr = f'"{target_addr}"'
        search_status, search_data = client.uid(
            "search",
            None,
            "UID",
            f"{last_uid + 1}:*",
            "UNSEEN",
            "OR",
            "TO",
            quoted_addr,
            "CC",
            quoted_addr,
        )
        if search_status != "OK":
            raise RuntimeError(f"IMAP UID SEARCH failed: {search_status}")

        raw_uids = search_data[0].split() if search_data and search_data[0] else []
        candidate_uids = sorted(
            uid_int
            for uid_bytes in raw_uids
            if (uid_int := int(uid_bytes.decode("ascii", errors="ignore") or "0")) > last_uid
        )

        # Bound batch per cycle to keep TLS sessions short and resilient
        batch_uids = candidate_uids[: settings.imap_batch_size]
        has_more = len(candidate_uids) > len(batch_uids)

        for uid_int in batch_uids:
            uid_str = str(uid_int)
            # Step 1: fetch ONLY To/Cc headers first — never fetch body of non-order mail
            hdr_status, hdr_data = client.uid(
                "fetch", uid_str, "(BODY.PEEK[HEADER.FIELDS (TO CC)])"
            )
            if hdr_status != "OK":
                raise RuntimeError(f"IMAP header fetch failed for UID {uid_str}")
            hdr_bytes = _extract_fetch_payload(hdr_data)
            if not hdr_bytes or not recipient_header_bytes_match(hdr_bytes, target_addr):
                advanced_uid = max(advanced_uid, uid_int)
                continue

            # Step 2: verified ORDER_ADDRESS recipient -> now fetch full message with BODY.PEEK[]
            body_status, body_data = client.uid("fetch", uid_str, "(BODY.PEEK[])")
            if body_status != "OK":
                raise RuntimeError(f"IMAP body fetch failed for UID {uid_str}")
            raw_bytes = _extract_fetch_payload(body_data)
            if raw_bytes is None:
                advanced_uid = max(advanced_uid, uid_int)
                continue

            parsed = parse_raw_email_bytes(raw_bytes, settings.own_addresses, imap_uid=uid_str)
            # Double-check full parsed message headers in code before processing
            full_msg = email.message_from_bytes(raw_bytes)
            if not recipient_headers_match(full_msg, target_addr):
                advanced_uid = max(advanced_uid, uid_int)
                continue

            fetched_count += 1
            if on_email is not None:
                on_email(parsed, uid_int)
            advanced_uid = max(advanced_uid, uid_int)

        if not has_more and snapshot_max_uid > advanced_uid:
            advanced_uid = snapshot_max_uid

        return {
            "fetched": fetched_count,
            "new_last_uid": advanced_uid,
            "uidvalidity": uidvalidity,
            "uidvalidity_changed": False,
        }
    finally:
        _close_imap_safely(client)


def mark_email_seen(settings: Settings, imap_uid: str, imap_cls=imaplib.IMAP4_SSL) -> None:
    """Mark a verified ORDER_ADDRESS email as \\Seen only after DB commit."""
    if not settings.imap_configured or not imap_uid:
        return
    client = None
    try:
        client = _open_imap(settings, imap_cls=imap_cls)
        client.login(settings.imap_user, settings.imap_password)
        client.select("INBOX")
        client.uid("store", imap_uid, "+FLAGS", r"(\Seen)")
    finally:
        _close_imap_safely(client)


def is_example_address(addr: str | None) -> bool:
    return bool(addr and addr.strip().lower().endswith(".example"))


def format_reply_subject(subject: str) -> str:
    clean = unfold_header_value(subject) or "Your Box Order"
    if clean.lower().startswith("re:"):
        return clean
    return f"Re: {clean}"


def build_reply_message(
    settings: Settings,
    to_email: str,
    subject: str,
    body: str,
    in_reply_to: str | None = None,
    references: str | None = None,
    attachments: list[tuple[str, bytes, str, str]] | None = None,
    message_id_override: str | None = None,
    html_body: str | None = None,
) -> EmailMessage:
    from app.services.email_templates import render_generic_email

    reply = EmailMessage()
    safe_company = unfold_header_value(settings.company_name)
    safe_smtp_user = unfold_header_value(settings.smtp_user)
    safe_to = unfold_header_value(to_email)
    safe_order_addr = unfold_header_value(settings.order_address)
    safe_msg_id = unfold_header_value(message_id_override)
    safe_in_reply_to = unfold_header_value(in_reply_to)
    safe_refs = _build_references_header(references, safe_in_reply_to)

    reply["From"] = formataddr((safe_company, safe_smtp_user)) if safe_company else safe_smtp_user
    reply["To"] = safe_to
    if safe_order_addr:
        reply["Reply-To"] = safe_order_addr
    reply_subject = format_reply_subject(subject)
    reply["Subject"] = reply_subject
    reply["Auto-Submitted"] = "auto-replied"
    if safe_msg_id:
        reply["Message-ID"] = safe_msg_id
    if safe_in_reply_to:
        reply["In-Reply-To"] = safe_in_reply_to
    if safe_refs:
        reply["References"] = safe_refs

    # Plain-text fallback first, then HTML alternative (multipart/alternative)
    reply.set_content(body)
    rendered_html = html_body or render_generic_email(
        settings=settings,
        subject=reply_subject,
        plain_text=body,
    )
    reply.add_alternative(rendered_html, subtype="html")

    if attachments:
        for filename, content, maintype, subtype in attachments:
            reply.add_attachment(content, maintype=maintype, subtype=subtype, filename=filename)
    return reply


def send_threaded_reply(
    settings: Settings,
    to_email: str,
    subject: str,
    body: str,
    in_reply_to: str | None = None,
    references: str | None = None,
    attachments: list[tuple[str, bytes, str, str]] | None = None,
    message_id_override: str | None = None,
    html_body: str | None = None,
) -> None:
    if is_example_address(to_email):
        raise RuntimeError(f"Blocked sending real email to reserved .example domain: {to_email}")
    if not settings.smtp_configured:
        raise RuntimeError("SMTP is not configured in .env.")

    reply = build_reply_message(
        settings=settings,
        to_email=to_email,
        subject=subject,
        body=body,
        in_reply_to=in_reply_to,
        references=references,
        attachments=attachments,
        message_id_override=message_id_override,
        html_body=html_body,
    )

    context = ssl.create_default_context()
    if settings.smtp_port == 465:
        with smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, context=context, timeout=20) as smtp:
            smtp.login(settings.smtp_user, settings.smtp_password)
            smtp.send_message(reply)
    else:
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=20) as smtp:
            smtp.ehlo()
            smtp.starttls(context=context)
            smtp.ehlo()
            smtp.login(settings.smtp_user, settings.smtp_password)
            smtp.send_message(reply)
