from __future__ import annotations

import re
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.models import Order, OrderItem, OrderStatus, Product

# Deterministic keyword signals per product SKU (English + Hindi/Hinglish)
PRODUCT_KEYWORDS: dict[str, tuple[str, ...]] = {
    "BOX-RSC-3P": (
        "rsc",
        "shipping box",
        "shipping carton",
        "single wall",
        "single-wall",
        "regular slotted",
        "standard box",
        "c-flute",
        "c flute",
    ),
    "BOX-DW-5P": (
        "double wall",
        "double-wall",
        "export carton",
        "export box",
        "export",
        "heavy duty",
        "heavy-duty",
        "bc-flute",
        "bc flute",
        "डबल वॉल",
        "एक्सपोर्ट",
    ),
    "BOX-MLR-E": (
        "mailer",
        "mailers",
        "die-cut mailer",
        "die cut mailer",
        "e-commerce mailer",
        "tuck",
        "d2c",
        "मेलर",
    ),
    "BOX-PZA-E": (
        "pizza",
        "piza",
        "food-grade",
        "food grade",
        "12-inch",
        "12 inch",
        "पिज़्ज़ा",
        "पिज्जा",
    ),
    "BOX-IND-7P": (
        "industrial",
        "bulk",
        "triple wall",
        "triple-wall",
        "bcb",
        "automotive",
        "machinery",
        "इंडस्ट्रियल",
        "बल्क",
    ),
}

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
        "ply_count": product.ply_count,
        "dims": f"{product.length_mm}x{product.width_mm}x{product.height_mm}mm",
    }


def _extract_dims(item_dict: dict) -> tuple[int | None, int | None, int | None]:
    dims = item_dict.get("dimensions")
    if isinstance(dims, dict):
        return dims.get("length_mm"), dims.get("width_mm"), dims.get("height_mm")
    return None, None, None


def _norm_text(text: str | None) -> str:
    if not text:
        return ""
    return re.sub(r"\s+", " ", text.strip().lower())


def match_single_item(item_dict: dict, products: list[Product]) -> MatchedItem:
    desc = _norm_text(item_dict.get("product_description"))
    ply = item_dict.get("ply")
    length_mm, width_mm, height_mm = _extract_dims(item_dict)
    quantity = item_dict.get("quantity")

    # 1. Exact SKU match
    if desc:
        for product in products:
            if product.sku.lower() in desc:
                return MatchedItem(
                    match_status="matched",
                    product_id=product.id,
                    product_sku=product.sku,
                    product_name=product.name,
                    quantity=quantity,
                    source_description=item_dict.get("product_description"),
                    reason="exact_sku",
                )

    # 2. Exact product name match
    if desc:
        exact_name = [p for p in products if p.name.lower() in desc or desc == p.box_type.lower()]
        if len(exact_name) == 1:
            p = exact_name[0]
            return MatchedItem(
                match_status="matched",
                product_id=p.id,
                product_sku=p.sku,
                product_name=p.name,
                quantity=quantity,
                source_description=item_dict.get("product_description"),
                reason="exact_name",
            )

    # 3. Exact dimensions (+ optional ply) match
    if all(v is not None for v in (length_mm, width_mm, height_mm)):
        dim_matches = [
            p
            for p in products
            if (p.length_mm, p.width_mm, p.height_mm) == (length_mm, width_mm, height_mm)
        ]
        if ply is not None and len(dim_matches) > 1:
            ply_filtered = [p for p in dim_matches if p.ply_count == ply]
            if ply_filtered:
                dim_matches = ply_filtered
        if len(dim_matches) == 1:
            p = dim_matches[0]
            return MatchedItem(
                match_status="matched",
                product_id=p.id,
                product_sku=p.sku,
                product_name=p.name,
                quantity=quantity,
                source_description=item_dict.get("product_description"),
                reason="dimensions",
            )
        if len(dim_matches) > 1:
            return MatchedItem(
                match_status="ambiguous",
                quantity=quantity,
                source_description=item_dict.get("product_description"),
                candidates=[_candidate_summary(p) for p in dim_matches],
                reason="multiple_dimension_matches",
            )

    # 4. Keyword scoring (optionally narrowed by ply)
    scores: dict[int, int] = {}
    if desc:
        for product in products:
            score = 0
            keywords = PRODUCT_KEYWORDS.get(product.sku, ())
            for kw in keywords:
                if kw in desc:
                    score += 3 if " " in kw or "-" in kw else 2
            # Token overlap with product name / box_type
            for token in re.findall(r"[a-z0-9]+", f"{product.name} {product.box_type}".lower()):
                if len(token) >= 4 and token not in {"boxes", "box", "carton", "ply", "with", "wall"}:
                    if token in desc:
                        score += 1
            if score > 0:
                scores[product.id] = score

    if scores:
        if ply is not None:
            ply_scores = {
                pid: sc
                for pid, sc in scores.items()
                if next(p for p in products if p.id == pid).ply_count == ply
            }
            if ply_scores:
                scores = ply_scores

        max_score = max(scores.values())
        top_products = [p for p in products if scores.get(p.id) == max_score]
        if len(top_products) == 1:
            p = top_products[0]
            return MatchedItem(
                match_status="matched",
                product_id=p.id,
                product_sku=p.sku,
                product_name=p.name,
                quantity=quantity,
                source_description=item_dict.get("product_description"),
                reason="keyword",
            )
        return MatchedItem(
            match_status="ambiguous",
            quantity=quantity,
            source_description=item_dict.get("product_description"),
            candidates=[_candidate_summary(p) for p in top_products],
            reason="multiple_keyword_matches",
        )

    # 5. Ply-only filter (e.g. "3 ply boxes" -> matches 3 products -> ambiguous!)
    if ply is not None:
        ply_matches = [p for p in products if p.ply_count == ply]
        if len(ply_matches) == 1:
            p = ply_matches[0]
            return MatchedItem(
                match_status="matched",
                product_id=p.id,
                product_sku=p.sku,
                product_name=p.name,
                quantity=quantity,
                source_description=item_dict.get("product_description"),
                reason="unique_ply",
            )
        if len(ply_matches) > 1:
            return MatchedItem(
                match_status="ambiguous",
                quantity=quantity,
                source_description=item_dict.get("product_description"),
                candidates=[_candidate_summary(p) for p in ply_matches],
                reason="ambiguous_ply_only",
            )

    return MatchedItem(
        match_status="unmatched",
        quantity=quantity,
        source_description=item_dict.get("product_description"),
        candidates=[],
        reason="no_match",
    )


def get_last_customer_order(
    db: Session,
    customer_id: int,
    exclude_order_id: int | None = None,
) -> Order | None:
    stmt = (
        select(Order)
        .options(selectinload(Order.items).joinedload(OrderItem.product))
        .where(
            Order.customer_id == customer_id,
            Order.status.in_(PLACED_ORDER_STATUSES),
        )
        .order_by(Order.order_date.desc(), Order.id.desc())
    )
    if exclude_order_id is not None:
        stmt = stmt.where(Order.id != exclude_order_id)
    return db.scalars(stmt).first()


def consolidate_matched_items(items: list[MatchedItem]) -> list[MatchedItem]:
    """If two items match the same product_id, add their quantities together."""
    consolidated: list[MatchedItem] = []
    by_product_id: dict[int, MatchedItem] = {}

    for item in items:
        if item.match_status != "matched" or item.product_id is None:
            consolidated.append(item)
            continue

        if item.product_id not in by_product_id:
            copied = MatchedItem(
                match_status=item.match_status,
                product_id=item.product_id,
                product_sku=item.product_sku,
                product_name=item.product_name,
                quantity=item.quantity,
                source_description=item.source_description,
                candidates=list(item.candidates),
                reason=item.reason,
            )
            by_product_id[item.product_id] = copied
            consolidated.append(copied)
        else:
            existing = by_product_id[item.product_id]
            if existing.quantity is not None and item.quantity is not None:
                existing.quantity += item.quantity
            elif item.quantity is not None:
                existing.quantity = item.quantity
            existing.reason = f"{existing.reason}+merged_duplicate"

    return consolidated


def match_order_items(
    db: Session,
    raw_items: list[dict],
    customer_id: int | None,
    exclude_order_id: int | None = None,
) -> list[MatchedItem]:
    products = db.scalars(
        select(Product).where(Product.is_active.is_(True)).order_by(Product.id.asc())
    ).all()

    matched: list[MatchedItem] = []
    for item_dict in raw_items:
        if item_dict.get("same_as_last_order"):
            last_order = (
                get_last_customer_order(db, customer_id, exclude_order_id=exclude_order_id)
                if customer_id is not None
                else None
            )
            if last_order is None or not last_order.items:
                matched.append(
                    MatchedItem(
                        match_status="unmatched",
                        quantity=item_dict.get("quantity"),
                        source_description=item_dict.get("product_description") or "same as last order",
                        reason="no_previous_order",
                    )
                )
            elif len(last_order.items) == 1:
                prev = last_order.items[0]
                matched.append(
                    MatchedItem(
                        match_status="matched",
                        product_id=prev.product_id,
                        product_sku=prev.product.sku,
                        product_name=prev.product.name,
                        quantity=item_dict.get("quantity") or prev.quantity,
                        source_description=f"Same as {last_order.order_number}",
                        reason="same_as_last_order",
                    )
                )
            else:
                for prev in last_order.items:
                    matched.append(
                        MatchedItem(
                            match_status="matched",
                            product_id=prev.product_id,
                            product_sku=prev.product.sku,
                            product_name=prev.product.name,
                            quantity=prev.quantity,
                            source_description=f"Same as {last_order.order_number}",
                            reason="same_as_last_order",
                        )
                    )
        else:
            matched.append(match_single_item(item_dict, products))

    return consolidate_matched_items(matched)
