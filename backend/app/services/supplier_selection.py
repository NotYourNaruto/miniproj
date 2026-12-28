from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload, selectinload

from app.config import Settings, get_settings
from app.models import (
    Order,
    OrderFeasibilityCheck,
    OrderItem,
    OrderSupplierRecommendation,
    Product,
    ProductRouting,
    SupplierMaterial,
)
from app.services.feasibility import get_today_ist, simulate_production_and_delivery

MONEY_QUANT = Decimal("0.01")
QTY_QUANT = Decimal("0.0001")
SCORE_QUANT = Decimal("0.0001")


def _fmt_money(val: Decimal) -> str:
    return f"{val.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP):.2f}"


def _fmt_qty(val: Decimal) -> str:
    s = f"{val.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):.2f}"
    return s.rstrip("0").rstrip(".") if "." in s else s


def _normalized_weights(settings: Settings) -> tuple[Decimal, Decimal, Decimal]:
    wc = max(Decimal("0"), settings.supplier_weight_cost)
    wl = max(Decimal("0"), settings.supplier_weight_lead_time)
    wr = max(Decimal("0"), settings.supplier_weight_reliability)
    total = wc + wl + wr
    if total <= 0:
        return Decimal("0.50"), Decimal("0.30"), Decimal("0.20")
    return wc / total, wl / total, wr / total


def _normalize_lower_is_better(value: Decimal, min_val: Decimal, max_val: Decimal) -> Decimal:
    span = max_val - min_val
    if span == 0:
        return Decimal("1.0000")
    return (Decimal("1") - (value - min_val) / span).quantize(SCORE_QUANT, rounding=ROUND_HALF_UP)


def _load_order_context(db: Session, order_id: int) -> Order:
    order = db.scalars(
        select(Order)
        .options(
            joinedload(Order.customer),
            selectinload(Order.items)
            .joinedload(OrderItem.product)
            .selectinload(Product.routing_steps)
            .joinedload(ProductRouting.machine),
        )
        .where(Order.id == order_id)
    ).unique().one_or_none()
    if order is None:
        raise LookupError(f"Order {order_id} not found.")
    return order


def run_supplier_selection(
    db: Session,
    order_id: int,
    feasibility_check_id: int | None = None,
    overrides: dict[str, int] | None = None,
    settings: Settings | None = None,
    reference_date: date | None = None,
) -> OrderSupplierRecommendation:
    """Compare suppliers for every short material and recommend the best feasible option.

    - Recommendation only: NEVER creates POs, reserves stock, or books machines.
    - When `overrides` is None, preserves any existing manual overrides on this order
      (so Re-check keeps manual overrides until explicitly reset with `overrides={}`).
    - Allows overriding to a late supplier, setting `meets_due_date=False` with a warning.
    - Safe against single-supplier or equal-value score normalization (no divide-by-zero).
    """
    cfg = settings or get_settings()
    today = reference_date or get_today_ist(cfg.timezone)
    order = _load_order_context(db, order_id)

    if feasibility_check_id is not None:
        check = db.get(OrderFeasibilityCheck, feasibility_check_id)
    else:
        check = db.scalars(
            select(OrderFeasibilityCheck)
            .where(OrderFeasibilityCheck.order_id == order.id)
            .order_by(OrderFeasibilityCheck.id.desc())
        ).first()
    if check is None:
        raise LookupError(f"No feasibility check found for order {order.id}.")

    # Resolve preserved overrides vs explicit overrides (explicit {} resets!)
    if overrides is None:
        prev_rec = db.scalars(
            select(OrderSupplierRecommendation)
            .where(OrderSupplierRecommendation.order_id == order.id)
            .order_by(OrderSupplierRecommendation.id.desc())
        ).first()
        active_overrides: dict[str, int] = dict(prev_rec.overrides_json) if prev_rec and prev_rec.overrides_json else {}
    else:
        active_overrides = {str(k): int(v) for k, v in overrides.items()}

    items_by_sku = {item.product.sku: item.product for item in order.items}
    items_to_produce: list[tuple[Product, int]] = []
    for item_info in check.details_json.get("items") or []:
        qty_to_prod = int(item_info.get("qty_to_produce") or 0)
        prod = items_by_sku.get(item_info.get("product_sku"))
        if prod is not None and qty_to_prod > 0:
            items_to_produce.append((prod, qty_to_prod))

    delivery_city = order.delivery_city or (order.customer.city if order.customer else None)
    due_date = order.due_date
    w_cost, w_lead, w_rel = _normalized_weights(cfg)

    short_rows = [
        row for row in (check.details_json.get("materials") or []) if row.get("is_short")
    ]

    material_comparisons: list[dict[str, Any]] = []
    valid_overrides_kept: dict[str, int] = {}
    selected_by_code: dict[str, dict[str, Any]] = {}
    fastest_by_code: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []
    any_missing_in_time = False

    for mat_row in short_rows:
        mat_id = int(mat_row["raw_material_id"])
        mat_code = str(mat_row["code"])
        mat_name = str(mat_row["name"])
        mat_unit = str(mat_row["unit"])
        shortage = Decimal(str(mat_row["short"])).quantize(QTY_QUANT, rounding=ROUND_HALF_UP)

        sm_rows = db.scalars(
            select(SupplierMaterial)
            .options(joinedload(SupplierMaterial.supplier))
            .where(SupplierMaterial.raw_material_id == mat_id)
            .order_by(SupplierMaterial.supplier_id.asc())
        ).all()

        if not sm_rows:
            any_missing_in_time = True
            warnings.append(f"No suppliers configured for {mat_code} ({mat_name}).")
            material_comparisons.append(
                {
                    "raw_material_id": mat_id,
                    "code": mat_code,
                    "name": mat_name,
                    "unit": mat_unit,
                    "shortage": f"{shortage:.4f}",
                    "options": [],
                    "recommended_supplier_id": None,
                    "selected_supplier_id": None,
                    "is_override": False,
                    "explanation": f"No suppliers are linked to {mat_code} ({mat_name}).",
                }
            )
            continue

        # Validate manual override if present
        override_sup_id = active_overrides.get(mat_code)
        if override_sup_id is not None:
            valid_sup_ids = {sm.supplier_id for sm in sm_rows}
            if override_sup_id not in valid_sup_ids:
                if overrides is not None:
                    raise ValueError(f"Supplier {override_sup_id} does not supply {mat_code}.")
                override_sup_id = None  # silently drop stale override on automatic re-check

        candidates: list[dict[str, Any]] = []
        for sm in sm_rows:
            sup = sm.supplier
            purchase_qty = max(shortage, sm.min_order_qty).quantize(QTY_QUANT, rounding=ROUND_HALF_UP)
            total_cost = (purchase_qty * sm.unit_cost).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
            arrival_date = today + timedelta(days=sm.lead_time_days)

            sim = simulate_production_and_delivery(
                db=db,
                items_to_produce=items_to_produce,
                start_date=arrival_date,
                delivery_city=delivery_city,
                due_date=due_date,
                today=today,
                exclude_order_id=order.id,
            )
            proj_delivery: date | None = sim["expected_delivery_date"]
            proj_completion: date | None = sim["earliest_completion_date"]

            is_rejected = False
            reject_reason: str | None = None
            if sim["offline_detected"] or sim["horizon_exceeded"]:
                is_rejected = True
                reject_reason = "; ".join(sim["machine_issues"]) or "Production blocked by machine availability"
            elif due_date is not None and proj_delivery is not None and proj_delivery > due_date:
                is_rejected = True
                reject_reason = (
                    f"Arrives {arrival_date.isoformat()} ({sm.lead_time_days}d lead); "
                    f"production + {sim['transit_days']}d transit delivers {proj_delivery.isoformat()}, "
                    f"missing due date {due_date.isoformat()}"
                )
            elif sim["is_past_due"] and due_date is not None:
                is_rejected = True
                reject_reason = f"Due date {due_date.isoformat()} is already in the past"

            candidates.append(
                {
                    "supplier_id": sup.id,
                    "supplier_name": sup.name,
                    "supplier_city": sup.city,
                    "unit_cost": _fmt_money(sm.unit_cost),
                    "_unit_cost": sm.unit_cost,
                    "lead_time_days": sm.lead_time_days,
                    "moq": f"{sm.min_order_qty:.4f}",
                    "_moq": sm.min_order_qty,
                    "purchase_qty": f"{purchase_qty:.4f}",
                    "_purchase_qty": purchase_qty,
                    "total_cost": _fmt_money(total_cost),
                    "_total_cost": total_cost,
                    "reliability_score": f"{sup.reliability_score:.2f}",
                    "_reliability": sup.reliability_score,
                    "payment_terms": sup.payment_terms,
                    "arrival_date": arrival_date.isoformat(),
                    "_arrival_date": arrival_date,
                    "projected_completion_date": proj_completion.isoformat() if proj_completion else None,
                    "projected_delivery_date": proj_delivery.isoformat() if proj_delivery else None,
                    "_projected_delivery": proj_delivery,
                    "is_rejected": is_rejected,
                    "reject_reason": reject_reason,
                    "is_preferred": sm.is_preferred,
                    "score": "0.0000",
                    "_score": Decimal("0"),
                    "is_recommended": False,
                    "is_selected": False,
                    "is_override": False,
                }
            )

        # Normalize & score across all suppliers safely (no divide-by-zero on single/equal values)
        eligible = [c for c in candidates if not c["is_rejected"]]
        pool = eligible if eligible else candidates

        min_cost = min(c["_total_cost"] for c in pool)
        max_cost = max(c["_total_cost"] for c in pool)
        min_lead = Decimal(min(c["lead_time_days"] for c in pool))
        max_lead = Decimal(max(c["lead_time_days"] for c in pool))

        for c in candidates:
            cost_s = _normalize_lower_is_better(c["_total_cost"], min_cost, max_cost) if c in pool else Decimal("0")
            lead_s = _normalize_lower_is_better(Decimal(c["lead_time_days"]), min_lead, max_lead) if c in pool else Decimal("0")
            rel_s = (c["_reliability"] / Decimal("5")).quantize(SCORE_QUANT, rounding=ROUND_HALF_UP)
            weighted = (w_cost * cost_s + w_lead * lead_s + w_rel * rel_s).quantize(
                SCORE_QUANT, rounding=ROUND_HALF_UP
            )
            c["_score"] = weighted
            c["score"] = f"{weighted:.4f}"

        # Deterministic tie-breaker: score DESC, total_cost ASC, lead_time ASC, reliability DESC, supplier_id ASC
        def sort_key(c: dict[str, Any]):
            return (
                0 if not c["is_rejected"] else 1,
                -c["_score"],
                c["_total_cost"],
                c["lead_time_days"],
                -c["_reliability"],
                c["supplier_id"],
            )

        candidates.sort(key=sort_key)

        fastest = min(
            candidates,
            key=lambda c: (c["lead_time_days"], c["_total_cost"], -c["_reliability"], c["supplier_id"]),
        )
        fastest_by_code[mat_code] = fastest

        recommended: dict[str, Any] | None = None
        if eligible:
            recommended = next(c for c in candidates if not c["is_rejected"])
            recommended["is_recommended"] = True
        else:
            any_missing_in_time = True

        # Apply manual override if set (even if late!)
        is_override = False
        if override_sup_id is not None:
            selected = next(c for c in candidates if c["supplier_id"] == override_sup_id)
            selected["is_override"] = True
            is_override = True
            valid_overrides_kept[mat_code] = override_sup_id
        elif recommended is not None:
            selected = recommended
        else:
            selected = fastest

        selected["is_selected"] = True
        selected_by_code[mat_code] = selected

        # Build crisp plain-English explanation with real numbers
        cheapest_overall = min(candidates, key=lambda c: (c["_total_cost"], c["lead_time_days"]))
        if is_override:
            if selected["is_rejected"]:
                reason_txt = selected["reject_reason"] or "misses due date"
                explanation = (
                    f"Manual override: selected {selected['supplier_name']} "
                    f"(INR {selected['total_cost']}, {selected['lead_time_days']}d lead) — WARNING: {reason_txt}."
                )
                warnings.append(
                    f"Override for {mat_name} uses late supplier {selected['supplier_name']}: {reason_txt}."
                )
            else:
                explanation = (
                    f"Manual override: selected {selected['supplier_name']} "
                    f"(INR {selected['total_cost']}, {selected['lead_time_days']}d lead, "
                    f"delivery {selected['projected_delivery_date']})."
                )
        elif recommended is None:
            due_txt = due_date.isoformat() if due_date else "target date"
            explanation = (
                f"No supplier meets due date {due_txt}; fastest option is {fastest['supplier_name']} "
                f"({fastest['lead_time_days']}d lead, arrives {fastest['arrival_date']}, "
                f"INR {fastest['total_cost']}), delivering {fastest['projected_delivery_date'] or 'later'}."
            )
        elif cheapest_overall["supplier_id"] != recommended["supplier_id"]:
            if cheapest_overall["is_rejected"]:
                explanation = (
                    f"Chose {recommended['supplier_name']} (INR {recommended['total_cost']}, "
                    f"{recommended['lead_time_days']}d lead, score {recommended['score']}) over cheaper "
                    f"{cheapest_overall['supplier_name']} (INR {cheapest_overall['total_cost']}, "
                    f"{cheapest_overall['lead_time_days']}d lead) because "
                    f"{cheapest_overall['supplier_name']} delivers {cheapest_overall['projected_delivery_date']}, "
                    f"missing due date {due_date.isoformat() if due_date else 'target'}."
                )
            else:
                explanation = (
                    f"Chose {recommended['supplier_name']} (INR {recommended['total_cost']}, "
                    f"{recommended['lead_time_days']}d lead, reliability {recommended['reliability_score']}/5, "
                    f"score {recommended['score']}) over cheaper {cheapest_overall['supplier_name']} "
                    f"(INR {cheapest_overall['total_cost']}, {cheapest_overall['lead_time_days']}d lead, "
                    f"reliability {cheapest_overall['reliability_score']}/5, score {cheapest_overall['score']})."
                )
        else:
            explanation = (
                f"Chose {recommended['supplier_name']}: lowest total cost INR {recommended['total_cost']} "
                f"for {_fmt_qty(recommended['_purchase_qty'])} {mat_unit}, "
                f"{recommended['lead_time_days']}d lead, arrives {recommended['arrival_date']} "
                f"(score {recommended['score']})."
            )

        # Strip private Decimal/date keys before saving JSON
        clean_options = [
            {k: v for k, v in c.items() if not k.startswith("_")}
            for c in candidates
        ]
        material_comparisons.append(
            {
                "raw_material_id": mat_id,
                "code": mat_code,
                "name": mat_name,
                "unit": mat_unit,
                "shortage": f"{shortage:.4f}",
                "options": clean_options,
                "recommended_supplier_id": recommended["supplier_id"] if recommended else None,
                "selected_supplier_id": selected["supplier_id"],
                "is_override": is_override,
                "explanation": explanation,
            }
        )

    # Combined arrival: production starts ONLY after ALL short materials have arrived!
    total_purchase_cost = sum(
        (c["_total_cost"] for c in selected_by_code.values()), start=Decimal("0.00")
    ).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

    if selected_by_code:
        all_arrival_date: date | None = max(c["_arrival_date"] for c in selected_by_code.values())
        combined_sim = simulate_production_and_delivery(
            db=db,
            items_to_produce=items_to_produce,
            start_date=all_arrival_date,
            delivery_city=delivery_city,
            due_date=due_date,
            today=today,
            exclude_order_id=order.id,
        )
        new_completion_date: date | None = combined_sim["earliest_completion_date"]
        new_delivery_date: date | None = combined_sim["expected_delivery_date"]
        new_timeline = combined_sim["timeline"]
    else:
        all_arrival_date = None
        new_completion_date = None
        new_delivery_date = None
        new_timeline = []

    # Earliest possible delivery date using the fastest supplier for each short material
    if fastest_by_code:
        fastest_arrival = max(c["_arrival_date"] for c in fastest_by_code.values())
        fastest_sim = simulate_production_and_delivery(
            db=db,
            items_to_produce=items_to_produce,
            start_date=fastest_arrival,
            delivery_city=delivery_city,
            due_date=due_date,
            today=today,
            exclude_order_id=order.id,
        )
        earliest_possible_delivery: date | None = fastest_sim["expected_delivery_date"]
    else:
        earliest_possible_delivery = None

    has_late_selected = any(c["is_rejected"] for c in selected_by_code.values())
    meets_due_date = bool(
        not any_missing_in_time
        and not has_late_selected
        and new_delivery_date is not None
        and (due_date is None or new_delivery_date <= due_date)
    )
    if due_date is not None and new_delivery_date is not None and new_delivery_date > due_date:
        meets_due_date = False

    fastest_meets_due_date = bool(
        not any_missing_in_time
        and earliest_possible_delivery is not None
        and (due_date is None or earliest_possible_delivery <= due_date)
    )

    if valid_overrides_kept:
        status = "OVERRIDDEN"
    elif meets_due_date:
        status = "RECOMMENDED"
    else:
        status = "NO_SUPPLIER_IN_TIME"

    if meets_due_date:
        suggested_due_date = None
        suggestion_text = None
    elif not fastest_meets_due_date:
        suggested_due_date = earliest_possible_delivery
        suggestion_text = (
            f"Earliest possible delivery with fastest suppliers is {earliest_possible_delivery.isoformat()}; "
            f"consider proposing {earliest_possible_delivery.isoformat()} as the revised due date."
            if earliest_possible_delivery is not None
            else "No supplier combination can meet the due date; please review machine availability and propose a revised due date."
        )
    else:
        suggested_due_date = None
        suggestion_text = "Reset to Recommended to meet the due date."

    details: dict[str, Any] = {
        "reference_date": today.isoformat(),
        "weights": {
            "cost": f"{w_cost:.2f}",
            "lead_time": f"{w_lead:.2f}",
            "reliability": f"{w_rel:.2f}",
        },
        "materials": material_comparisons,
        "new_timeline": new_timeline,
        "warnings": warnings,
        "suggestion": suggestion_text,
    }

    rec = OrderSupplierRecommendation(
        order_id=order.id,
        feasibility_check_id=check.id,
        status=status,
        total_purchase_cost=total_purchase_cost,
        all_materials_arrival_date=all_arrival_date,
        new_completion_date=new_completion_date,
        new_expected_delivery_date=new_delivery_date,
        earliest_possible_delivery_date=earliest_possible_delivery,
        suggested_due_date=suggested_due_date,
        meets_due_date=meets_due_date,
        overrides_json=valid_overrides_kept,
        details_json=details,
        computed_at=datetime.now(timezone.utc),
    )
    db.add(rec)
    db.commit()
    db.refresh(rec)

    # Keep any existing draft/send_failed quotation in sync when supplier choice changes
    try:
        from app.services.quotations import regenerate_draft_quotation_if_exists

        regenerate_draft_quotation_if_exists(db, order.id, settings=cfg, reference_date=today)
    except Exception:
        db.rollback()
        db.refresh(rec)

    return rec
