from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from email.utils import make_msgid
from typing import Any, Callable

from sqlalchemy import select, update
from sqlalchemy.orm import Session, joinedload, selectinload

from app.config import Settings, get_settings
from app.models import (
    CustomerDelayNotification,
    DisruptionSimulation,
    Order,
    OrderItem,
    OrderSupplierRecommendation,
    Product,
    ProductRouting,
    PurchaseOrder,
    Supplier,
    SupplierMaterial,
)
from app.services.email_client import is_example_address, sanitize_error, send_threaded_reply
from app.services.email_templates import render_customer_delay_email
from app.services.feasibility import get_today_ist, simulate_production_and_delivery
from app.services.fulfillment import _next_doc_number
from app.services.supplier_selection import run_supplier_selection

MONEY_QUANT = Decimal("0.01")
QTY_QUANT = Decimal("0.0001")


class DisruptionConflictError(Exception):
    """Raised on duplicate apply/reset/send or invalid state transitions (maps to HTTP 409)."""


def _fmt_money(val: Decimal) -> str:
    return f"{val.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP):.2f}"


def _fmt_qty(val: Decimal) -> str:
    return f"{val.quantize(QTY_QUANT, rounding=ROUND_HALF_UP):.4f}"


def _load_order_full(db: Session, order_id: int) -> Order:
    order = db.scalars(
        select(Order)
        .options(
            joinedload(Order.customer),
            selectinload(Order.items)
            .joinedload(OrderItem.product)
            .selectinload(Product.routing_steps)
            .joinedload(ProductRouting.machine),
            selectinload(Order.feasibility_checks),
            selectinload(Order.supplier_recommendations),
            selectinload(Order.quotations),
            selectinload(Order.production_request),
            selectinload(Order.purchase_orders).joinedload(PurchaseOrder.supplier),
        )
        .where(Order.id == order_id)
    ).unique().one_or_none()
    if order is None:
        raise LookupError(f"Order {order_id} not found.")
    return order


def _target_date_for_order(order: Order) -> date | None:
    qtn = next((q for q in order.quotations if q.status in {"accepted", "sent"}), None)
    if qtn is not None and qtn.quoted_delivery_date is not None:
        return qtn.quoted_delivery_date
    return order.due_date


def _items_to_produce_for_order(order: Order) -> list[tuple[Product, int]]:
    pr = order.production_request
    items_by_sku = {oi.product.sku: oi.product for oi in order.items}
    if pr is not None and pr.items_json:
        pairs = []
        for it in pr.items_json:
            qty = int(it.get("qty_to_produce") or 0)
            prod = items_by_sku.get(it.get("product_sku"))
            if prod is not None and qty > 0:
                pairs.append((prod, qty))
        if pairs:
            return pairs
    latest_check = order.feasibility_checks[0] if order.feasibility_checks else None
    if latest_check is not None:
        pairs = []
        for it in latest_check.details_json.get("items") or []:
            qty = int(it.get("qty_to_produce") or 0)
            prod = items_by_sku.get(it.get("product_sku"))
            if prod is not None and qty > 0:
                pairs.append((prod, qty))
        if pairs:
            return pairs
    return [(oi.product, oi.quantity) for oi in order.items]


def _serialize_sim(sim: DisruptionSimulation) -> dict[str, Any]:
    return {
        "id": sim.id,
        "order_id": sim.order_id,
        "po_id": sim.po_id,
        "po_number": sim.purchase_order.po_number if sim.purchase_order else None,
        "extra_delay_days": sim.extra_delay_days,
        "status": sim.status,
        "old_plan": sim.old_plan_json,
        "new_plan": sim.new_plan_json,
        "recommendation_text": sim.recommendation_text,
        "applied_at": sim.applied_at,
        "reset_at": sim.reset_at,
        "created_at": sim.created_at,
    }


def _serialize_delay_notif(dn: CustomerDelayNotification) -> dict[str, Any]:
    return {
        "id": dn.id,
        "order_id": dn.order_id,
        "simulation_id": dn.simulation_id,
        "status": dn.status,
        "recipient_email": dn.recipient_email,
        "subject": dn.subject,
        "quoted_delivery_date": dn.quoted_delivery_date,
        "revised_delivery_date": dn.revised_delivery_date,
        "delay_days": dn.delay_days,
        "reason": dn.reason,
        "approved_at": dn.approved_at,
        "sent_at": dn.sent_at,
        "send_error": dn.send_error,
        "created_at": dn.created_at,
    }


def simulate_po_delay(
    db: Session,
    po_id: int,
    extra_delay_days: int,
    *,
    settings: Settings | None = None,
    reference_date: date | None = None,
) -> dict[str, Any]:
    """Read-only supplier delay simulation. Saves DisruptionSimulation(status='preview').

    Rule: If the delayed supplier STILL meets the quoted/due date, recommend keeping it
    even if another supplier is cheaper.
    """
    if extra_delay_days <= 0:
        raise ValueError("Extra delay days must be greater than 0.")

    cfg = settings or get_settings()
    today = reference_date or get_today_ist(cfg.timezone)

    po = db.scalars(
        select(PurchaseOrder)
        .options(joinedload(PurchaseOrder.supplier))
        .where(PurchaseOrder.id == po_id)
    ).unique().one_or_none()
    if po is None:
        raise LookupError(f"Purchase order {po_id} not found.")
    if po.status in {"received", "cancelled"}:
        raise DisruptionConflictError(f"PO {po.po_number} is '{po.status}' and cannot be delayed.")

    order = _load_order_full(db, po.order_id)
    target_date = _target_date_for_order(order)
    prod_pairs = _items_to_produce_for_order(order)
    delivery_city = order.delivery_city or (order.customer.city if order.customer else None)

    other_po_arrivals = [
        p.expected_arrival_date
        for p in order.purchase_orders
        if p.id != po.id
        and p.status not in {"cancelled", "received"}
        and p.expected_arrival_date is not None
    ]

    old_po_arrival = po.expected_arrival_date or today
    old_all_arrival = max([old_po_arrival, *other_po_arrivals])
    old_sim = simulate_production_and_delivery(
        db=db,
        items_to_produce=prod_pairs,
        start_date=old_all_arrival,
        delivery_city=delivery_city,
        due_date=target_date,
        today=today,
        exclude_order_id=order.id,
    )
    old_completion = old_sim["earliest_completion_date"]
    old_delivery = old_sim["expected_delivery_date"]
    old_cost = po.total_amount.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

    old_plan = {
        "po_number": po.po_number,
        "po_status": po.status,
        "supplier_id": po.supplier_id,
        "supplier_name": po.supplier.name,
        "arrival_date": old_po_arrival.isoformat(),
        "all_materials_arrival_date": old_all_arrival.isoformat(),
        "po_cost": _fmt_money(old_cost),
        "completion_date": old_completion.isoformat() if old_completion else None,
        "expected_delivery_date": old_delivery.isoformat() if old_delivery else None,
        "quoted_delivery_date": target_date.isoformat() if target_date else None,
        "meets_quoted_date": bool(target_date is None or (old_delivery and old_delivery <= target_date)),
    }

    # Evaluate keeping the delayed supplier
    delayed_arrival = max(today, old_po_arrival) + timedelta(days=extra_delay_days)
    keep_all_arrival = max([delayed_arrival, *other_po_arrivals])
    keep_sim = simulate_production_and_delivery(
        db=db,
        items_to_produce=prod_pairs,
        start_date=keep_all_arrival,
        delivery_city=delivery_city,
        due_date=target_date,
        today=today,
        exclude_order_id=order.id,
    )
    keep_delivery = keep_sim["expected_delivery_date"]
    keep_completion = keep_sim["earliest_completion_date"]
    keep_meets_target = bool(target_date is None or (keep_delivery and keep_delivery <= target_date))

    # Evaluate alternative suppliers for each material on this PO
    material_plans: list[dict[str, Any]] = []
    any_switched = False
    new_total_cost = Decimal("0.00")
    material_arrivals: list[date] = []

    for it in po.items_json or []:
        rm_id = int(it["raw_material_id"])
        code = str(it["code"])
        name = str(it.get("name") or code)
        unit = str(it.get("unit") or "units")
        shortage_qty = Decimal(str(it.get("shortage_qty") or it.get("purchase_qty") or "0")).quantize(
            QTY_QUANT, rounding=ROUND_HALF_UP
        )
        old_line_cost = Decimal(str(it.get("line_total") or "0")).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

        alternatives: list[dict[str, Any]] = []
        sm_rows = db.scalars(
            select(SupplierMaterial)
            .options(joinedload(SupplierMaterial.supplier))
            .where(
                SupplierMaterial.raw_material_id == rm_id,
                SupplierMaterial.supplier_id != po.supplier_id,
            )
            .order_by(SupplierMaterial.supplier_id.asc())
        ).all()

        for sm in sm_rows:
            alt_qty = max(shortage_qty, sm.min_order_qty).quantize(QTY_QUANT, rounding=ROUND_HALF_UP)
            alt_cost = (alt_qty * sm.unit_cost).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
            alt_arrival = today + timedelta(days=sm.lead_time_days)
            alt_all_arr = max([alt_arrival, *other_po_arrivals])
            alt_sim = simulate_production_and_delivery(
                db=db,
                items_to_produce=prod_pairs,
                start_date=alt_all_arr,
                delivery_city=delivery_city,
                due_date=target_date,
                today=today,
                exclude_order_id=order.id,
            )
            alt_del = alt_sim["expected_delivery_date"]
            alt_meets = bool(target_date is None or (alt_del and alt_del <= target_date))
            alternatives.append(
                {
                    "supplier_id": sm.supplier_id,
                    "supplier_name": sm.supplier.name,
                    "reliability_score": f"{sm.supplier.reliability_score:.2f}",
                    "payment_terms": sm.supplier.payment_terms,
                    "lead_time_days": sm.lead_time_days,
                    "moq": _fmt_qty(sm.min_order_qty),
                    "unit_cost": _fmt_money(sm.unit_cost),
                    "purchase_qty": _fmt_qty(alt_qty),
                    "total_cost": _fmt_money(alt_cost),
                    "cost_diff": _fmt_money(alt_cost - old_line_cost),
                    "arrival_date": alt_arrival.isoformat(),
                    "expected_delivery_date": alt_del.isoformat() if alt_del else None,
                    "meets_quoted_date": alt_meets,
                    "_sort_cost": alt_cost,
                    "_sort_rel": sm.supplier.reliability_score,
                    "_sort_del": alt_del or date.max,
                }
            )

        # Decision rule (Change #2):
        # If delayed supplier STILL meets quoted date -> ALWAYS recommend keeping it!
        chosen_alt: dict[str, Any] | None = None
        if not keep_meets_target and alternatives:
            # Prefer meeting target date first, then earliest delivery, lowest cost, highest reliability
            better_alts = [
                a for a in alternatives if a["meets_quoted_date"] or (keep_delivery and a["_sort_del"] < keep_delivery)
            ]
            if better_alts:
                better_alts.sort(
                    key=lambda a: (
                        0 if a["meets_quoted_date"] else 1,
                        a["_sort_del"],
                        a["_sort_cost"],
                        -a["_sort_rel"],
                    )
                )
                chosen_alt = better_alts[0]

        # Strip private sort keys before persisting JSON
        clean_alts = [{k: v for k, v in a.items() if not k.startswith("_")} for a in alternatives]

        if chosen_alt is not None:
            any_switched = True
            new_total_cost = (new_total_cost + chosen_alt["_sort_cost"]).quantize(MONEY_QUANT)
            material_arrivals.append(date.fromisoformat(chosen_alt["arrival_date"]))
            material_plans.append(
                {
                    "raw_material_id": rm_id,
                    "code": code,
                    "name": name,
                    "unit": unit,
                    "shortage_qty": _fmt_qty(shortage_qty),
                    "action": "switch",
                    "old_supplier_id": po.supplier_id,
                    "old_supplier_name": po.supplier.name,
                    "old_arrival_date": delayed_arrival.isoformat(),
                    "old_line_cost": _fmt_money(old_line_cost),
                    "chosen_supplier_id": chosen_alt["supplier_id"],
                    "chosen_supplier_name": chosen_alt["supplier_name"],
                    "chosen_arrival_date": chosen_alt["arrival_date"],
                    "chosen_moq": chosen_alt["moq"],
                    "chosen_unit_cost": chosen_alt["unit_cost"],
                    "chosen_purchase_qty": chosen_alt["purchase_qty"],
                    "chosen_line_cost": chosen_alt["total_cost"],
                    "cost_diff": chosen_alt["cost_diff"],
                    "expected_delivery_date": chosen_alt["expected_delivery_date"],
                    "meets_quoted_date": chosen_alt["meets_quoted_date"],
                    "alternatives": clean_alts,
                }
            )
        else:
            new_total_cost = (new_total_cost + old_line_cost).quantize(MONEY_QUANT)
            material_arrivals.append(delayed_arrival)
            material_plans.append(
                {
                    "raw_material_id": rm_id,
                    "code": code,
                    "name": name,
                    "unit": unit,
                    "shortage_qty": _fmt_qty(shortage_qty),
                    "action": "keep_delayed",
                    "old_supplier_id": po.supplier_id,
                    "old_supplier_name": po.supplier.name,
                    "old_arrival_date": delayed_arrival.isoformat(),
                    "old_line_cost": _fmt_money(old_line_cost),
                    "chosen_supplier_id": po.supplier_id,
                    "chosen_supplier_name": po.supplier.name,
                    "chosen_arrival_date": delayed_arrival.isoformat(),
                    "chosen_moq": str(it.get("moq") or "0"),
                    "chosen_unit_cost": str(it.get("unit_cost") or "0"),
                    "chosen_purchase_qty": str(it.get("purchase_qty") or "0"),
                    "chosen_line_cost": _fmt_money(old_line_cost),
                    "cost_diff": "0.00",
                    "expected_delivery_date": keep_delivery.isoformat() if keep_delivery else None,
                    "meets_quoted_date": keep_meets_target,
                    "alternatives": clean_alts,
                }
            )

    new_all_arrival = max([*material_arrivals, *other_po_arrivals]) if material_arrivals else keep_all_arrival
    new_sim = simulate_production_and_delivery(
        db=db,
        items_to_produce=prod_pairs,
        start_date=new_all_arrival,
        delivery_city=delivery_city,
        due_date=target_date,
        today=today,
        exclude_order_id=order.id,
    )
    new_completion = new_sim["earliest_completion_date"]
    new_delivery = new_sim["expected_delivery_date"]
    new_meets_target = bool(target_date is None or (new_delivery and new_delivery <= target_date))

    cost_diff = (new_total_cost - old_cost).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    delivery_diff_days = (new_delivery - old_delivery).days if (new_delivery and old_delivery) else 0
    late_by_days = (new_delivery - target_date).days if (new_delivery and target_date and new_delivery > target_date) else 0

    if keep_meets_target:
        rec_text = (
            f"Keep {po.supplier.name} despite +{extra_delay_days} day(s) delay — "
            f"it still meets the quoted delivery date ({target_date.isoformat() if target_date else 'N/A'})."
        )
    elif any_switched:
        switched_names = ", ".join(
            f"{m['code']} → {m['chosen_supplier_name']}" for m in material_plans if m["action"] == "switch"
        )
        cost_note = (
            f"+INR {cost_diff:.2f}" if cost_diff > 0 else f"-INR {abs(cost_diff):.2f}" if cost_diff < 0 else "same cost"
        )
        if new_meets_target:
            rec_text = (
                f"Switch {switched_names} ({cost_note}) to deliver {new_delivery.isoformat() if new_delivery else 'N/A'} "
                f"and meet the quoted date ({target_date.isoformat() if target_date else 'N/A'})."
            )
        else:
            rec_text = (
                f"Switch {switched_names} ({cost_note}) for the earliest possible delivery "
                f"({new_delivery.isoformat() if new_delivery else 'N/A'}, still {late_by_days} day(s) late). "
                f"Prepare customer delay notification."
            )
    else:
        rec_text = (
            f"No faster alternative supplier available. Keep {po.supplier.name}; "
            f"revised delivery is {new_delivery.isoformat() if new_delivery else 'N/A'} "
            f"({late_by_days} day(s) late). Prepare customer delay notification."
        )

    new_plan = {
        "strategy": "switch" if any_switched else "keep_delayed",
        "po_action_preview": (
            ("Mark cancellation_needed & create replacement draft PO" if po.status in {"sent", "simulated"} else "Cancel draft PO & create replacement draft PO")
            if any_switched
            else ("Keep existing PO; update schedule & prepare customer delay mail if late" if po.status in {"sent", "simulated"} else "Update draft PO arrival date")
        ),
        "all_materials_arrival_date": new_all_arrival.isoformat(),
        "po_cost": _fmt_money(new_total_cost),
        "cost_diff": _fmt_money(cost_diff),
        "completion_date": new_completion.isoformat() if new_completion else None,
        "expected_delivery_date": new_delivery.isoformat() if new_delivery else None,
        "delivery_diff_days": delivery_diff_days,
        "quoted_delivery_date": target_date.isoformat() if target_date else None,
        "meets_quoted_date": new_meets_target,
        "late_by_days": late_by_days,
        "keep_delayed_delivery_date": keep_delivery.isoformat() if keep_delivery else None,
        "keep_delayed_meets_quoted_date": keep_meets_target,
        "materials": material_plans,
    }

    sim = DisruptionSimulation(
        order_id=order.id,
        po_id=po.id,
        extra_delay_days=extra_delay_days,
        status="preview",
        old_plan_json=old_plan,
        new_plan_json=new_plan,
        recommendation_text=rec_text,
    )
    db.add(sim)
    db.commit()
    db.refresh(sim)
    return _serialize_sim(sim)


def apply_simulation(
    db: Session,
    sim_id: int,
    *,
    settings: Settings | None = None,
    reference_date: date | None = None,
) -> dict[str, Any]:
    """Apply a previewed delay simulation with atomic double-click protection."""
    cfg = settings or get_settings()
    today = reference_date or get_today_ist(cfg.timezone)
    now_utc = datetime.now(timezone.utc)

    lock = db.execute(
        update(DisruptionSimulation)
        .where(DisruptionSimulation.id == sim_id, DisruptionSimulation.status == "preview")
        .values(status="applied", applied_at=now_utc)
    )
    db.commit()
    if lock.rowcount != 1:
        existing = db.get(DisruptionSimulation, sim_id)
        if existing is None:
            raise LookupError(f"Simulation {sim_id} not found.")
        raise DisruptionConflictError(
            f"Simulation #{sim_id} cannot be applied in status '{existing.status}'."
        )

    sim = db.scalars(
        select(DisruptionSimulation)
        .options(joinedload(DisruptionSimulation.purchase_order))
        .where(DisruptionSimulation.id == sim_id)
    ).unique().one()
    order = _load_order_full(db, sim.order_id)
    orig_po = db.get(PurchaseOrder, sim.po_id)
    assert orig_po is not None

    prev_rec = order.supplier_recommendations[0] if order.supplier_recommendations else None
    prev_overrides = dict(prev_rec.overrides_json) if (prev_rec and prev_rec.overrides_json) else {}

    snapshot: dict[str, Any] = {
        "previous_overrides_json": prev_overrides,
        "po_snapshots": {},
        "created_po_ids": [],
        "pr_snapshot": None,
    }

    def _snap_po(p: PurchaseOrder) -> None:
        key = str(p.id)
        if key in snapshot["po_snapshots"]:
            return
        snapshot["po_snapshots"][key] = {
            "status": p.status,
            "notes": p.notes,
            "expected_arrival_date": p.expected_arrival_date.isoformat() if p.expected_arrival_date else None,
            "items_json": p.items_json,
            "subtotal": _fmt_money(p.subtotal),
            "total_amount": _fmt_money(p.total_amount),
        }

    new_plan = sim.new_plan_json or {}
    mat_plans = new_plan.get("materials") or []
    switched_mats = [m for m in mat_plans if m.get("action") == "switch"]
    kept_mats = [m for m in mat_plans if m.get("action") != "switch"]

    new_overrides = dict(prev_overrides)
    if switched_mats:
        _snap_po(orig_po)
        # Group switched materials by new supplier
        by_new_sup: dict[int, list[dict[str, Any]]] = {}
        for m in switched_mats:
            sup_id = int(m["chosen_supplier_id"])
            new_overrides[str(m["code"])] = sup_id
            by_new_sup.setdefault(sup_id, []).append(m)

        if not kept_mats:
            if orig_po.status in {"sent", "simulated"}:
                orig_po.status = "cancellation_needed"
                orig_po.notes = f"Supplier delay (+{sim.extra_delay_days}d) simulation #{sim.id} applied — manual supplier cancellation needed."
            elif orig_po.status in {"draft", "send_failed"}:
                orig_po.status = "cancelled"
                orig_po.notes = f"Replaced after delay simulation #{sim.id}."
        else:
            # Partial switch: keep remaining items on draft PO, or mark sent/simulated cancellation_needed
            if orig_po.status in {"draft", "send_failed"}:
                kept_items = []
                kept_total = Decimal("0.00")
                for m in kept_mats:
                    lc = Decimal(str(m["chosen_line_cost"])).quantize(MONEY_QUANT)
                    kept_total = (kept_total + lc).quantize(MONEY_QUANT)
                    kept_items.append(
                        {
                            "raw_material_id": int(m["raw_material_id"]),
                            "code": m["code"],
                            "name": m["name"],
                            "unit": m["unit"],
                            "shortage_qty": m["shortage_qty"],
                            "moq": m["chosen_moq"],
                            "purchase_qty": m["chosen_purchase_qty"],
                            "unit_cost": m["chosen_unit_cost"],
                            "line_total": _fmt_money(lc),
                        }
                    )
                orig_po.items_json = kept_items
                orig_po.subtotal = kept_total
                orig_po.total_amount = kept_total
                orig_po.expected_arrival_date = max(
                    date.fromisoformat(m["chosen_arrival_date"]) for m in kept_mats
                )
                orig_po.notes = f"Partially switched after delay simulation #{sim.id}."
            elif orig_po.status in {"sent", "simulated"}:
                orig_po.status = "cancellation_needed"
                orig_po.notes = f"Partial supplier switch after delay simulation #{sim.id} — manual adjustment/cancellation needed."

        # Create or update replacement draft PO per chosen supplier (respect uq_po_order_supplier!)
        for sup_id, mats in sorted(by_new_sup.items()):
            sup = db.get(Supplier, sup_id)
            assert sup is not None
            new_items = []
            add_total = Decimal("0.00")
            max_arr = None
            for m in mats:
                lc = Decimal(str(m["chosen_line_cost"])).quantize(MONEY_QUANT)
                add_total = (add_total + lc).quantize(MONEY_QUANT)
                arr = date.fromisoformat(m["chosen_arrival_date"])
                if max_arr is None or arr > max_arr:
                    max_arr = arr
                new_items.append(
                    {
                        "raw_material_id": int(m["raw_material_id"]),
                        "code": m["code"],
                        "name": m["name"],
                        "unit": m["unit"],
                        "shortage_qty": m["shortage_qty"],
                        "moq": m["chosen_moq"],
                        "purchase_qty": m["chosen_purchase_qty"],
                        "unit_cost": m["chosen_unit_cost"],
                        "line_total": _fmt_money(lc),
                    }
                )

            existing_po = db.scalars(
                select(PurchaseOrder).where(
                    PurchaseOrder.order_id == order.id,
                    PurchaseOrder.supplier_id == sup_id,
                )
            ).first()
            if existing_po is not None:
                _snap_po(existing_po)
                merged = list(existing_po.items_json or []) if existing_po.status != "cancelled" else []
                existing_rm_ids = {int(x["raw_material_id"]) for x in merged}
                for ni in new_items:
                    if int(ni["raw_material_id"]) in existing_rm_ids:
                        merged = [ni if int(x["raw_material_id"]) == int(ni["raw_material_id"]) else x for x in merged]
                    else:
                        merged.append(ni)
                merged_total = sum(
                    (Decimal(str(x["line_total"])) for x in merged), start=Decimal("0.00")
                ).quantize(MONEY_QUANT)
                existing_po.items_json = merged
                existing_po.subtotal = merged_total
                existing_po.total_amount = merged_total
                if existing_po.status == "cancelled":
                    existing_po.status = "draft"
                if max_arr is not None and (
                    existing_po.expected_arrival_date is None or max_arr > existing_po.expected_arrival_date
                ):
                    existing_po.expected_arrival_date = max_arr
                existing_po.notes = f"Updated as replacement supplier for delay simulation #{sim.id}."
            else:
                po_num = _next_doc_number(db, PurchaseOrder, "po_number", "PO", today)
                repl_po = PurchaseOrder(
                    po_number=po_num,
                    order_id=order.id,
                    supplier_id=sup_id,
                    status="draft",
                    items_json=new_items,
                    subtotal=add_total,
                    total_amount=add_total,
                    expected_arrival_date=max_arr,
                    payment_terms=sup.payment_terms,
                    notes=f"Replacement draft PO for {orig_po.po_number} (delay simulation #{sim.id}).",
                )
                db.add(repl_po)
                db.flush()
                snapshot["created_po_ids"].append(repl_po.id)
    else:
        # Kept delayed supplier: update arrival date on draft PO only (never mutate sent/simulated PO status)
        if orig_po.status in {"draft", "send_failed"}:
            _snap_po(orig_po)
            if mat_plans:
                new_arr = max(date.fromisoformat(m["chosen_arrival_date"]) for m in mat_plans)
                orig_po.expected_arrival_date = new_arr
            orig_po.notes = f"Arrival delayed by +{sim.extra_delay_days} day(s) (simulation #{sim.id})."

    # Persist the new supplier override so Re-check / stock updates / fulfillment never revert it!
    if switched_mats and order.feasibility_checks:
        try:
            run_supplier_selection(
                db=db,
                order_id=order.id,
                overrides=new_overrides,
                settings=cfg,
                reference_date=today,
            )
        except Exception:
            if prev_rec is not None:
                prev_rec.overrides_json = new_overrides

    # Update pending ProductionRequest dates
    pr = order.production_request
    if pr is not None and pr.status == "pending":
        snapshot["pr_snapshot"] = {
            "start_date": pr.start_date.isoformat() if pr.start_date else None,
            "completion_date": pr.completion_date.isoformat() if pr.completion_date else None,
            "expected_delivery_date": pr.expected_delivery_date.isoformat() if pr.expected_delivery_date else None,
            "delivery_warning": pr.delivery_warning,
            "notes": pr.notes,
        }
        new_arr_str = new_plan.get("all_materials_arrival_date")
        new_comp_str = new_plan.get("completion_date")
        new_del_str = new_plan.get("expected_delivery_date")
        if new_arr_str:
            pr.start_date = date.fromisoformat(new_arr_str)
        if new_comp_str:
            pr.completion_date = date.fromisoformat(new_comp_str)
        if new_del_str:
            pr.expected_delivery_date = date.fromisoformat(new_del_str)
        if not new_plan.get("meets_quoted_date"):
            pr.delivery_warning = (
                f"After delay simulation #{sim.id}, expected delivery {new_del_str} "
                f"misses quoted date {new_plan.get('quoted_delivery_date')} by {new_plan.get('late_by_days')} day(s)."
            )
        else:
            pr.delivery_warning = None
        pr.notes = f"Production schedule updated by delay simulation #{sim.id}."

    # Create draft customer delay notification if revised delivery misses quoted date (NEVER send automatically!)
    delay_notif: CustomerDelayNotification | None = None
    target_date = _target_date_for_order(order)
    new_del_str = new_plan.get("expected_delivery_date")
    new_del = date.fromisoformat(new_del_str) if new_del_str else None
    if target_date is not None and new_del is not None and new_del > target_date:
        late_days = (new_del - target_date).days
        delay_notif = CustomerDelayNotification(
            order_id=order.id,
            simulation_id=sim.id,
            status="draft",
            recipient_email=order.customer.email,
            subject=f"Delivery Schedule Update — {order.order_number}",
            quoted_delivery_date=target_date,
            revised_delivery_date=new_del,
            delay_days=late_days,
            reason=(
                f"Raw material supplier delay on {orig_po.po_number} (+{sim.extra_delay_days} day(s)). "
                f"{sim.recommendation_text}"
            ),
        )
        db.add(delay_notif)

    sim.snapshot_json = snapshot
    db.commit()
    db.refresh(sim)
    if delay_notif is not None:
        db.refresh(delay_notif)

    return {
        "simulation": _serialize_sim(sim),
        "delay_notification": _serialize_delay_notif(delay_notif) if delay_notif else None,
    }


def reset_simulation(
    db: Session,
    sim_id: int,
    *,
    settings: Settings | None = None,
    reference_date: date | None = None,
) -> dict[str, Any]:
    """Restore exact pre-apply state from snapshot_json. Warns if delay mail was already sent."""
    cfg = settings or get_settings()
    today = reference_date or get_today_ist(cfg.timezone)
    now_utc = datetime.now(timezone.utc)

    sim = db.scalars(
        select(DisruptionSimulation)
        .options(
            joinedload(DisruptionSimulation.purchase_order),
            selectinload(DisruptionSimulation.delay_notifications),
        )
        .where(DisruptionSimulation.id == sim_id)
    ).unique().one_or_none()
    if sim is None:
        raise LookupError(f"Simulation {sim_id} not found.")
    if sim.status != "applied":
        raise DisruptionConflictError(
            f"Simulation #{sim_id} cannot be reset in status '{sim.status}'."
        )

    snapshot = sim.snapshot_json or {}
    # Guard: refuse reset if a newly created replacement PO was already sent/received
    for created_id in snapshot.get("created_po_ids") or []:
        repl_po = db.get(PurchaseOrder, int(created_id))
        if repl_po is not None and repl_po.status in {"sent", "simulated", "received"}:
            raise DisruptionConflictError(
                f"Cannot reset simulation #{sim_id}: replacement PO {repl_po.po_number} is already '{repl_po.status}'."
            )

    lock = db.execute(
        update(DisruptionSimulation)
        .where(DisruptionSimulation.id == sim_id, DisruptionSimulation.status == "applied")
        .values(status="reset", reset_at=now_utc)
    )
    db.commit()
    if lock.rowcount != 1:
        raise DisruptionConflictError(f"Simulation #{sim_id} was already reset.")

    sim = db.scalars(
        select(DisruptionSimulation)
        .options(
            joinedload(DisruptionSimulation.purchase_order),
            selectinload(DisruptionSimulation.delay_notifications),
        )
        .where(DisruptionSimulation.id == sim_id)
    ).unique().one()

    # 1. Remove created replacement draft POs
    for created_id in snapshot.get("created_po_ids") or []:
        repl_po = db.get(PurchaseOrder, int(created_id))
        if repl_po is not None:
            db.delete(repl_po)

    # 2. Restore modified POs
    for po_id_str, snap in (snapshot.get("po_snapshots") or {}).items():
        po = db.get(PurchaseOrder, int(po_id_str))
        if po is None:
            continue
        po.status = snap["status"]
        po.notes = snap["notes"]
        po.expected_arrival_date = (
            date.fromisoformat(snap["expected_arrival_date"]) if snap.get("expected_arrival_date") else None
        )
        po.items_json = snap["items_json"]
        po.subtotal = Decimal(str(snap["subtotal"])).quantize(MONEY_QUANT)
        po.total_amount = Decimal(str(snap["total_amount"])).quantize(MONEY_QUANT)

    # 3. Restore pending PR
    pr_snap = snapshot.get("pr_snapshot")
    order = _load_order_full(db, sim.order_id)
    if pr_snap is not None and order.production_request is not None:
        pr = order.production_request
        pr.start_date = date.fromisoformat(pr_snap["start_date"]) if pr_snap.get("start_date") else None
        pr.completion_date = (
            date.fromisoformat(pr_snap["completion_date"]) if pr_snap.get("completion_date") else None
        )
        pr.expected_delivery_date = (
            date.fromisoformat(pr_snap["expected_delivery_date"])
            if pr_snap.get("expected_delivery_date")
            else None
        )
        pr.delivery_warning = pr_snap.get("delivery_warning")
        pr.notes = pr_snap.get("notes")

    # 4. Restore supplier overrides (Change #1)
    prev_overrides = snapshot.get("previous_overrides_json")
    if prev_overrides is not None and order.feasibility_checks:
        try:
            run_supplier_selection(
                db=db,
                order_id=order.id,
                overrides=prev_overrides,
                settings=cfg,
                reference_date=today,
            )
        except Exception:
            if order.supplier_recommendations:
                order.supplier_recommendations[0].overrides_json = prev_overrides

    # 5. Cancel unsent delay mails; WARN if already sent/simulated (Change #4!)
    warnings: list[str] = []
    for dn in sim.delay_notifications:
        if dn.status in {"draft", "send_failed"}:
            dn.status = "cancelled"
        elif dn.status in {"sent", "simulated"}:
            mode_note = " (simulated)" if dn.status == "simulated" else ""
            warnings.append(
                f"Customer delay email{mode_note} was already sent to {dn.recipient_email} "
                f"and cannot be taken back. Please send a follow-up update if the original schedule is restored."
            )

    db.commit()
    db.refresh(sim)
    return {
        "simulation": _serialize_sim(sim),
        "warnings": warnings,
    }


def approve_and_send_delay_notification(
    db: Session,
    notif_id: int,
    *,
    settings: Settings | None = None,
    reply_fn: Callable = send_threaded_reply,
) -> dict[str, Any]:
    """Approve & send customer delay email with atomic lock and .example guard."""
    cfg = settings or get_settings()
    now_utc = datetime.now(timezone.utc)

    lock = db.execute(
        update(CustomerDelayNotification)
        .where(
            CustomerDelayNotification.id == notif_id,
            CustomerDelayNotification.status.in_(("draft", "send_failed")),
        )
        .values(status="sending", approved_at=now_utc, send_error=None)
    )
    db.commit()
    if lock.rowcount != 1:
        existing = db.get(CustomerDelayNotification, notif_id)
        if existing is None:
            raise LookupError(f"Delay notification {notif_id} not found.")
        raise DisruptionConflictError(
            f"Delay notification #{notif_id} cannot be sent in status '{existing.status}'."
        )

    dn = db.scalars(
        select(CustomerDelayNotification)
        .options(joinedload(CustomerDelayNotification.order).joinedload(Order.customer))
        .where(CustomerDelayNotification.id == notif_id)
    ).unique().one()

    plain_body, html_body = render_customer_delay_email(
        settings=cfg,
        customer_name=dn.order.customer.name,
        order_number=dn.order.order_number,
        quoted_delivery_date=dn.quoted_delivery_date.isoformat() if dn.quoted_delivery_date else None,
        revised_delivery_date=dn.revised_delivery_date.isoformat() if dn.revised_delivery_date else None,
        delay_days=dn.delay_days,
        reason=dn.reason,
    )
    outgoing_msg_id = make_msgid(domain="box-fulfillment.local")

    if reply_fn is send_threaded_reply and is_example_address(dn.recipient_email):
        dn.status = "simulated"
        dn.sent_at = now_utc
        dn.sent_message_id = outgoing_msg_id
        dn.send_error = None
        db.commit()
        db.refresh(dn)
        return _serialize_delay_notif(dn)

    try:
        reply_fn(
            cfg,
            dn.recipient_email,
            dn.subject,
            plain_body,
            None,
            None,
            message_id_override=outgoing_msg_id,
            html_body=html_body,
        )
    except Exception as exc:
        dn.status = "send_failed"
        dn.send_error = sanitize_error(exc, cfg)
        db.commit()
        db.refresh(dn)
        return _serialize_delay_notif(dn)

    dn.status = "sent"
    dn.sent_at = now_utc
    dn.sent_message_id = outgoing_msg_id
    dn.send_error = None
    db.commit()
    db.refresh(dn)
    return _serialize_delay_notif(dn)


def list_order_simulations(db: Session, order_id: int) -> dict[str, Any]:
    sims = db.scalars(
        select(DisruptionSimulation)
        .options(joinedload(DisruptionSimulation.purchase_order))
        .where(DisruptionSimulation.order_id == order_id)
        .order_by(DisruptionSimulation.id.desc())
    ).unique().all()
    notifs = db.scalars(
        select(CustomerDelayNotification)
        .where(CustomerDelayNotification.order_id == order_id)
        .order_by(CustomerDelayNotification.id.desc())
    ).all()
    return {
        "simulations": [_serialize_sim(s) for s in sims],
        "delay_notifications": [_serialize_delay_notif(n) for n in notifs],
    }
