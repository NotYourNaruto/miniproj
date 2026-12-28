from __future__ import annotations

import os
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from dotenv import load_dotenv

BACKEND_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BACKEND_DIR / ".env")


def _as_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _as_int(value: str | None, default: int) -> int:
    if value is None or not value.strip():
        return default
    return int(value.strip())


def _as_decimal(value: str | None, default: str) -> "Decimal":
    from decimal import Decimal

    if value is None or not value.strip():
        return Decimal(default)
    return Decimal(value.strip())


@dataclass(frozen=True)
class Settings:
    database_url: str
    cors_origins: list[str]
    demo_mode: bool
    email_poll_enabled: bool
    email_poll_interval_seconds: int
    imap_host: str
    imap_port: int
    imap_user: str
    imap_password: str
    imap_timeout_seconds: int
    imap_batch_size: int
    smtp_host: str
    smtp_port: int
    smtp_user: str
    smtp_password: str
    order_address: str
    gemini_api_key: str
    gemini_model: str
    timezone: str
    max_clarification_replies: int
    max_replies_per_sender_per_hour: int
    supplier_weight_cost: Decimal = Decimal("0.50")
    supplier_weight_lead_time: Decimal = Decimal("0.30")
    supplier_weight_reliability: Decimal = Decimal("0.20")
    risk_low_reliability_threshold: Decimal = Decimal("4.00")
    risk_medium_buffer_days: int = 2
    quotation_gst_rate: Decimal = Decimal("5.00")
    quotation_validity_days: int = 7
    quotation_hsn_code: str = "4819"
    company_name: str = "BoxCraft Corrugated Packaging Pvt. Ltd."
    company_address: str = "MIDC Industrial Area, Pune, Maharashtra"
    company_gstin: str = ""
    quotation_terms: str = (
        "Prices in INR exclusive of freight unless specified. "
        "50% advance with confirmation, balance before dispatch. "
        "Subject to raw material availability at confirmation."
    )

    @property
    def imap_configured(self) -> bool:
        return bool(self.imap_host and self.imap_user and self.imap_password)

    @property
    def smtp_configured(self) -> bool:
        return bool(self.smtp_host and self.smtp_user and self.smtp_password)

    @property
    def order_email_address(self) -> str:
        return self.order_address

    @property
    def own_addresses(self) -> set[str]:
        addrs = set()
        for addr in (self.imap_user, self.smtp_user, self.order_address):
            cleaned = addr.strip().lower()
            if cleaned and not cleaned.startswith("your-"):
                addrs.add(cleaned)
        return addrs


def get_settings() -> Settings:
    imap_user = os.getenv("IMAP_USER", "").strip()
    smtp_user = os.getenv("SMTP_USER", "").strip() or imap_user
    order_address = (
        os.getenv("ORDER_ADDRESS", "").strip()
        or os.getenv("ORDER_EMAIL_ADDRESS", "").strip()
        or imap_user
    )
    cors_raw = os.getenv("CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173")

    return Settings(
        database_url=os.getenv("DATABASE_URL", "").strip(),
        cors_origins=[o.strip() for o in cors_raw.split(",") if o.strip()],
        demo_mode=_as_bool(os.getenv("DEMO_MODE"), default=False),
        email_poll_enabled=_as_bool(os.getenv("EMAIL_POLL_ENABLED"), default=False),
        email_poll_interval_seconds=max(5, _as_int(os.getenv("EMAIL_POLL_INTERVAL_SECONDS"), 15)),
        imap_host=os.getenv("IMAP_HOST", "imap.gmail.com").strip(),
        imap_port=_as_int(os.getenv("IMAP_PORT"), 993),
        imap_user=imap_user,
        imap_password=os.getenv("IMAP_PASSWORD", "").strip(),
        imap_timeout_seconds=max(5, _as_int(os.getenv("IMAP_TIMEOUT_SECONDS"), 15)),
        imap_batch_size=max(1, _as_int(os.getenv("IMAP_BATCH_SIZE"), 20)),
        smtp_host=os.getenv("SMTP_HOST", "smtp.gmail.com").strip(),
        smtp_port=_as_int(os.getenv("SMTP_PORT"), 587),
        smtp_user=smtp_user,
        smtp_password=os.getenv("SMTP_PASSWORD", "").strip(),
        order_address=order_address,
        gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
        gemini_model=os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip(),
        timezone=os.getenv("TIMEZONE", "Asia/Kolkata").strip() or "Asia/Kolkata",
        max_clarification_replies=max(1, _as_int(os.getenv("MAX_CLARIFICATION_REPLIES"), 2)),
        max_replies_per_sender_per_hour=max(1, _as_int(os.getenv("MAX_REPLIES_PER_SENDER_PER_HOUR"), 5)),
        supplier_weight_cost=_as_decimal(os.getenv("SUPPLIER_WEIGHT_COST"), "0.50"),
        supplier_weight_lead_time=_as_decimal(os.getenv("SUPPLIER_WEIGHT_LEAD_TIME"), "0.30"),
        supplier_weight_reliability=_as_decimal(os.getenv("SUPPLIER_WEIGHT_RELIABILITY"), "0.20"),
        quotation_gst_rate=_as_decimal(os.getenv("QUOTATION_GST_RATE"), "5.00"),
        quotation_validity_days=max(1, _as_int(os.getenv("QUOTATION_VALIDITY_DAYS"), 7)),
        quotation_hsn_code=os.getenv("QUOTATION_HSN_CODE", "4819").strip() or "4819",
        company_name=(
            os.getenv("COMPANY_NAME", "BoxCraft Corrugated Packaging Pvt. Ltd.").strip()
            or "BoxCraft Corrugated Packaging Pvt. Ltd."
        ),
        company_address=(
            os.getenv("COMPANY_ADDRESS", "MIDC Industrial Area, Pune, Maharashtra").strip()
            or "MIDC Industrial Area, Pune, Maharashtra"
        ),
        company_gstin=os.getenv("COMPANY_GSTIN", "").strip(),
        quotation_terms=(
            os.getenv("QUOTATION_TERMS", "").strip()
            or "Prices in INR exclusive of freight unless specified. "
            "50% advance with confirmation, balance before dispatch. "
            "Subject to raw material availability at confirmation."
        ),
    )
