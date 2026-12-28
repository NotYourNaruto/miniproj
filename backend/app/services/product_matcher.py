from __future__ import annotations

import re
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.models import Order, OrderItem, OrderStatus, Product

# Deterministic keyword signals per GreenLeaf Wellness product SKU (English + Hindi + Hinglish)
PRODUCT_KEYWORDS: dict[str, tuple[str, ...]] = {
    "GL-HO-200": (
        "hair oil",
        "herbal hair oil",
        "coconut oil",
        "oil",
        "tel",
        "baal ka tel",
        "तेल",
        "हेयर ऑयल",
    ),
    "GL-HS-200": (
        "herbal shampoo",
        "shampoo",
        "shampo",
        "shampu",
        "शैम्पू",
        "शैंपू",
    ),
    "GL-NS-100": (
        "neem soap",
        "soap",
        "neem sabun",
        "sabun",
        "saabun",
        "bathing bar",
        "bar soap",
        "नीम साबुन",
        "साबुन",
    ),
    "GL-TP-100": (
        "herbal toothpaste",
        "toothpaste",
        "tooth paste",
        "paste",
        "dant manjan",
        "manjan",
        "टूथपेस्ट",
        "मंजन",
    ),
    "GL-TC-100": (
        "talcum powder",
        "talcum",
        "talc",
        "powder",
        "body powder",
        "टैल्कम",
        "पाउडर",
    ),
}

# Ambiguous umbrella terms that match multiple products when alone
_GENERIC_AMBIGUOUS_TERMS = ("herbal", "ayurvedic", "wellness", "product", "products", "items")

PLACED_ORDER_STATUSES = {
    OrderStatus.RECEIVED.value,
    OrderStatus.AWAITING_APPROVAL.value,
    OrderStatus.QUOTED.value,
    OrderStatus.ACCEPTED.value,
    OrderStatus.IN_PRODUCTION.value,
    OrderStatus.SHIPPED.value,
    OrderStatus.DELIVERED.value,
}


@dataclass
class MatchedItem:
    match_status: str  # "matched" | "ambiguous" | "unmatched"
    product_id: int | None = None
    product_sku: str | None = None
    product_name: str | None = None
    quantity: int | None = None
    source_description: str | None = None
    candidates: list[dict[str, str | int]] = field(default_factory=list)
    reason: str = ""

    def to_dict(self) -> dict:
        return {
            "match_status": self.match_status,
            "product_id": self.product_id,
            "product_sku": self.product_sku,
            "product_name": self.product_name,
            "quantity": self.quantity,
            "source_description": self.source_description,
            "candidates": self.candidates,
            "reason": self.reason,
        }


def _candidate_summary(product: Product) -> dict[str, str | int]:
    return {
        "id": product.id,
        "sku": product.sku,
        "name": product.name,
        "pack_size": product.pack_size,
    }


def _normalize(text: str | None) -> str:
    if not text:
        return ""
    return re.sub(r"\s+", " ", text.strip().lower())


def _normalize_pack_size(val: str | None) -> str:
    if not val:
        return ""
    return re.sub(r"\s+", "", val.strip().lower())


def _keyword_in_text(keyword: str, text: str) -> bool:
    kw = keyword.lower().strip()
    if not kw or not text:
        return False
    # For ASCII words use word boundaries so short Hinglish words like "tel" don't match "hotel"
    if kw.isascii() and kw.replace(" ", "").isalnum():
        return re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", text) is not None
    return kw in text


def _match_single_product(item_dict: dict, products: list[Product]) -> MatchedItem:
    raw_desc = item_dict.get("product_description") or ""
    desc = _normalize(raw_desc)
    pack_size = _normalize_pack_size(item_dict.get("pack_size"))
    qty = item_dict.get("quantity")

    # 1. Exact SKU or exact product name match (internal lookup)
    if desc:
        for p in products:
            if p.sku.lower() == desc or p.name.lower() == desc:
                return MatchedItem(
                    match_status="matched",
                    product_id=p.id,
                    product_sku=p.sku,
                    product_name=p.name,
                    quantity=qty,
                    source_description=raw_desc or p.name,
                    reason="exact_name",
                )

    # 2. Keyword scoring (English + Hindi + Hinglish)
    if desc:
        scored: list[tuple[int, Product]] = []
        for p in products:
            kws = PRODUCT_KEYWORDS.get(p.sku, ())
            best_len = 0
            for kw in kws:
                if _keyword_in_text(kw, desc):
                    best_len = max(best_len, len(kw))
            if best_len > 0:
                scored.append((best_len, p))

        if len(scored) == 1:
            p = scored[0][1]
            return MatchedItem(
                match_status="matched",
                product_id=p.id,
                product_sku=p.sku,
                product_name=p.name,
                quantity=qty,
                source_description=raw_desc or p.name,
                reason="keyword",
            )
        if len(scored) > 1:
            # Prefer exact longest keyword hit (e.g. "neem soap" beats "neem")
            max_len = max(s[0] for s in scored)
            top = [p for score_len, p in scored if score_len == max_len]
            if pack_size:
                ps_top = [p for p in top if _normalize_pack_size(p.pack_size) == pack_size]
                if ps_top:
                    top = ps_top
            if len(top) == 1:
                p = top[0]
                return MatchedItem(
                    match_status="matched",
                    product_id=p.id,
                    product_sku=p.sku,
                    product_name=p.name,
                    quantity=qty,
                    source_description=raw_desc or p.name,
                    reason="keyword",
                )
            return MatchedItem(
                match_status="ambiguous",
                quantity=qty,
                source_description=raw_desc,
                candidates=[_candidate_summary(p) for p in top],
                reason="multiple_keyword_matches",
            )

        # Generic word like "herbal" / "products" alone -> ask customer to pick
        if any(_keyword_in_text(g, desc) for g in _GENERIC_AMBIGUOUS_TERMS) or desc in {"neem", "200ml", "100g"}:
            pool = products
            if "neem" in desc:
                pool = [p for p in products if p.sku in {"GL-HO-200", "GL-HS-200", "GL-NS-100", "GL-TP-100"}]
            elif pack_size or desc in {"200ml", "100g"}:
                target_ps = pack_size or desc
                pool = [p for p in products if _normalize_pack_size(p.pack_size) == target_ps] or products
            return MatchedItem(
                match_status="ambiguous",
                quantity=qty,
                source_description=raw_desc,
                candidates=[_candidate_summary(p) for p in pool],
                reason="generic_description",
            )

    # 3. Only pack size given -> ambiguous among products with that pack size
    if pack_size:
        pool = [p for p in products if _normalize_pack_size(p.pack_size) == pack_size]
        if len(pool) == 1:
            p = pool[0]
            return MatchedItem(
                match_status="matched",
                product_id=p.id,
                product_sku=p.sku,
                product_name=p.name,
                quantity=qty,
                source_description=raw_desc or p.name,
                reason="pack_size",
            )
        if len(pool) > 1:
            return MatchedItem(
                match_status="ambiguous",
                quantity=qty,
                source_description=raw_desc or pack_size,
                candidates=[_candidate_summary(p) for p in pool],
                reason="ambiguous_pack_size",
            )

    return MatchedItem(
        match_status="unmatched",
        quantity=qty,
        source_description=raw_desc or None,
        reason="no_match",
    )


def _get_last_order_items(
    db: Session,
    customer_id: int | None,
    exclude_order_id: int | None = None,
) -> list[OrderItem]:
    if customer_id is None:
        return []
    stmt = (
        select(Order)
        .options(selectinload(Order.items).joinedload(OrderItem.product))
        .where(
            Order.customer_id == customer_id,
            Order.status.in_(tuple(PLACED_ORDER_STATUSES)),
        )
        .order_by(Order.order_date.desc(), Order.id.desc())
    )
    if exclude_order_id is not None:
        stmt = stmt.where(Order.id != exclude_order_id)
    last_order = db.scalars(stmt).first()
    if last_order is None or not last_order.items:
        return []
    return list(last_order.items)


def _merge_duplicate_matched_items(items: list[MatchedItem]) -> list[MatchedItem]:
    """Sum quantities whenever two lines match the same product_id."""
    merged: list[MatchedItem] = []
    by_product_id: dict[int, MatchedItem] = {}

    for item in items:
        if item.match_status == "matched" and item.product_id is not None:
            existing = by_product_id.get(item.product_id)
            if existing is not None:
                if existing.quantity is not None and item.quantity is not None:
                    existing.quantity += item.quantity
                elif item.quantity is not None:
                    existing.quantity = item.quantity
                if item.source_description and item.source_description != existing.source_description:
                    existing.source_description = ", ".join(
                        p for p in (existing.source_description, item.source_description) if p
                    )
                continue
            by_product_id[item.product_id] = item
        merged.append(item)

    return merged


def match_order_items(
    db: Session,
    extracted_items: list[dict],
    customer_id: int | None = None,
    exclude_order_id: int | None = None,
) -> list[MatchedItem]:
    products = db.scalars(
        select(Product).where(Product.is_active.is_(True)).order_by(Product.id.asc())
    ).all()

    results: list[MatchedItem] = []
    for item_dict in extracted_items:
        if item_dict.get("same_as_last_order"):
            last_items = _get_last_order_items(db, customer_id, exclude_order_id=exclude_order_id)
            if not last_items:
                results.append(
                    MatchedItem(
                        match_status="unmatched",
                        quantity=item_dict.get("quantity"),
                        source_description=item_dict.get("product_description") or "same as last order",
                        reason="no_previous_order",
                    )
                )
                continue
            override_qty = item_dict.get("quantity") if len(last_items) == 1 else None
            for oi in last_items:
                results.append(
                    MatchedItem(
                        match_status="matched",
                        product_id=oi.product_id,
                        product_sku=oi.product.sku,
                        product_name=oi.product.name,
                        quantity=override_qty if override_qty is not None else oi.quantity,
                        source_description=f"same as last order ({oi.product.name})",
                        reason="same_as_last_order",
                    )
                )
            continue

        results.append(_match_single_product(item_dict, products))

    return _merge_duplicate_matched_items(results)
