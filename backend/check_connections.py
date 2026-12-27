from __future__ import annotations

import imaplib
import smtplib
import ssl
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.config import get_settings


def _check_imap() -> bool:
    settings = get_settings()
    if not (settings.imap_host and settings.imap_port and settings.imap_user and settings.imap_password):
        return False
    if settings.imap_password.startswith("your-") or settings.imap_user.startswith("your-"):
        return False
    client = None
    try:
        client = imaplib.IMAP4_SSL(settings.imap_host, settings.imap_port, timeout=15)
        status, _ = client.login(settings.imap_user, settings.imap_password)
        return status == "OK"
    except Exception:
        return False
    finally:
        if client is not None:
            try:
                client.logout()
            except Exception:
                pass


def _check_smtp() -> bool:
    settings = get_settings()
    if not (settings.smtp_host and settings.smtp_port and settings.smtp_user and settings.smtp_password):
        return False
    if settings.smtp_password.startswith("your-") or settings.smtp_user.startswith("your-"):
        return False
    try:
        context = ssl.create_default_context()
        if settings.smtp_port == 465:
            with smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, context=context, timeout=15) as smtp:
                code, _ = smtp.login(settings.smtp_user, settings.smtp_password)
                return code in (235, 503)
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=15) as smtp:
            smtp.ehlo()
            smtp.starttls(context=context)
            smtp.ehlo()
            code, _ = smtp.login(settings.smtp_user, settings.smtp_password)
            return code in (235, 503)
    except Exception:
        return False


def _check_gemini() -> bool:
    settings = get_settings()
    if not (settings.gemini_api_key and settings.gemini_model):
        return False
    if settings.gemini_api_key.startswith("your-"):
        return False
    try:
        from google import genai

        client = genai.Client(api_key=settings.gemini_api_key)
        model_info = client.models.get(model=settings.gemini_model)
        return model_info is not None
    except Exception:
        return False


def main() -> int:
    imap_ok = _check_imap()
    smtp_ok = _check_smtp()
    gemini_ok = _check_gemini()

    print(f"IMAP: {'PASS' if imap_ok else 'FAIL'}")
    print(f"SMTP: {'PASS' if smtp_ok else 'FAIL'}")
    print(f"GEMINI: {'PASS' if gemini_ok else 'FAIL'}")

    return 0 if (imap_ok and smtp_ok and gemini_ok) else 1


if __name__ == "__main__":
    raise SystemExit(main())
