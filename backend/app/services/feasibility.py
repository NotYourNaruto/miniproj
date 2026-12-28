from __future__ import annotations

import logging
import math
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload, selectinload

from app.config import get_settings
from app.models import (
    BillOfMaterial,
    Inventory,
    InventoryReservation,
    Machine,
    MachineBooking,
    Order,
    OrderFeasibilityCheck,
    OrderItem,
    Product,
    ProductRouting,
)

logger = logging.getLogger(__name__)

QTY_QUANT = Decimal("0.0001")
SHIFT_MINUTES_PER_DAY = Decimal("480")
MAX_SCHEDULE_HORIZON_DAYS = 120
DEFAULT_TRANSIT_DAYS = 3

TRANSIT_DAYS_BY_CITY: dict[str, int] = {
    "pune": 1,
    "mumbai": 1,
    "thane": 1,
    "nashik": 2,
    "ahmedabad": 2,
    "hyderabad": 2,
    "bengaluru": 3,
    "bangalore": 3,
    "chennai": 3,
    "delhi": 3,
    "gurugram": 3,
    "gurgaon": 3,
    "noida": 3,
}


def get_today_ist(tz_name: str | None = None) -> date:
    zone = tz_name or get_settings().timezone or "Asia/Kolkata"
    return datetime.now(ZoneInfo(zone)).date()


def lookup_transit_days(city: str | None) -> tuple[int, str]:
    if not city:
        return DEFAULT_TRANSIT_DAYS, "default"
    normalized = city.strip().lower()
    if normalized in TRANSIT_DAYS_BY_CITY:
        return TRANSIT_DAYS_BY_CITY[normalized], "table"
    return DEFAULT_TRANSIT_DAYS, "default"


def _fmt_qty(val: Decimal) -> str:
    return f"{val.quantize(QTY_QUANT, rounding=ROUND_HALF_UP):.4f}"


def _fmt_qty_short(val: Decimal) -> str:
    s = f"{val.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):.2f}"
    return s.rstrip("0").rstrip(".") if "." in s else s


def _add_unique(target: list[str], value: str) -> None:
    if value not in target:
        target.append(value)


def simulate_production_and_delivery(
    db: Session,
    items_to_produce: list[tuple[Product, int]],
    start_date: date,
    delivery_city: str | None,
    due_date: date | None,
    today: date | None = None,
    exclude_order_id: int | None = None,
) -> dict[str, Any]:
    """Read-only sequential production + transit simulator reused by Tasks 3, 4, and 6.

    When exclude_order_id is set, ignores that order's own existing machine_bookings.
    Never writes to machine_bookings or inventory.
    """
    ref_today = today or start_date
    total_to_produce = sum(qty for _prod, qty in items_to_produce)

    bk_stmt = select(MachineBooking).where(MachineBooking.date >= start_date)
    if exclude_order_id is not None:
        bk_stmt = bk_stmt.where(MachineBooking.order_id != exclude_order_id)
    existing_bookings = db.scalars(bk_stmt).all()
    booked_units_map: dict[tuple[int, date], int] = {}
    for bk in existing_bookings:
        key = (bk.machine_id, bk.date)
        booked_units_map[key] = booked_units_map.get(key, 0) + bk.booked_units

    virtual_minutes_used: dict[tuple[int, date], Decimal] = {}
    daily_allocations: list[dict[str, Any]] = []
    timeline: list[dict[str, Any]] = []
    machine_issues: list[str] = []
    reasons: list[str] = []
    cause_phrases: list[str] = []
    has_capacity_issue = False
    offline_detected = False
    horizon_exceeded = False
    completion_dates: list[date] = []

    if items_to_produce:
        for product, to_produce in items_to_produce:
            routing_steps = sorted(product.routing_steps, key=lambda r: r.sequence)
            if not routing_steps:
                has_capacity_issue = True
                _add_unique(reasons, "missing_routing")
                msg = f"{product.sku} has no production routing configured"
                machine_issues.append(msg)
                cause_phrases.append(msg)
                continue

            step_earliest_start = start_date
            product_failed = False

            for step in routing_steps:
                machine: Machine = step.machine
                if machine.status != "operational":
                    has_capacity_issue = True
                    offline_detected = True
                    product_failed = True
                    _add_unique(reasons, "machine_offline")
                    issue = f"{machine.code} ({machine.name}) is {machine.status}"
                    machine_issues.append(issue)
                    cause_phrases.append(issue)
                    timeline.append(
                        {
                            "product_sku": product.sku,
                            "product_name": product.name,
                            "sequence": step.sequence,
                            "machine_code": machine.code,
                            "machine_name": machine.name,
                            "machine_status": machine.status,
                            "setup_time_minutes": machine.setup_time_minutes,
                            "units": to_produce,
                            "start_date": None,
                            "end_date": None,
                            "days_used": 0,
                            "blocked_reason": f"Machine is {machine.status}",
                        }
                    )
                    break

                daily_cap = Decimal(machine.daily_capacity_units)
                setup_mins = Decimal(machine.setup_time_minutes)
                if setup_mins >= SHIFT_MINUTES_PER_DAY or daily_cap <= 0:
                    has_capacity_issue = True
                    horizon_exceeded = True
                    product_failed = True
                    _add_unique(reasons, "capacity_full")
                    issue = f"{machine.code} ({machine.name}) has zero usable daily shift capacity"
                    machine_issues.append(issue)
                    cause_phrases.append(issue)
                    break

                remaining = to_produce
                step_start: date | None = None
                step_end: date | None = None
                days_used = 0

                for offset in range(MAX_SCHEDULE_HORIZON_DAYS):
                    if remaining <= 0:
                        break
                    cur_day = step_earliest_start + timedelta(days=offset)
                    key = (machine.id, cur_day)
                    existing_units = Decimal(booked_units_map.get(key, 0))
                    existing_mins = (existing_units / daily_cap) * SHIFT_MINUTES_PER_DAY
                    extra_mins = virtual_minutes_used.get(key, Decimal("0"))
                    free_mins = SHIFT_MINUTES_PER_DAY - existing_mins - extra_mins - setup_mins
                    if free_mins <= 0:
                        continue
                    free_units = int(math.floor(float((free_mins * daily_cap) / SHIFT_MINUTES_PER_DAY)))
                    if free_units <= 0:
                        continue

                    alloc = min(remaining, free_units)
                    run_mins = (Decimal(alloc) / daily_cap) * SHIFT_MINUTES_PER_DAY
                    virtual_minutes_used[key] = extra_mins + setup_mins + run_mins
                    daily_allocations.append(
                        {
                            "machine_id": machine.id,
                            "date": cur_day,
                            "booked_units": alloc,
                        }
                    )
                    remaining -= alloc
                    days_used += 1
                    if step_start is None:
                        step_start = cur_day
                    step_end = cur_day

                if remaining > 0 or step_end is None:
                    has_capacity_issue = True
                    horizon_exceeded = True
                    product_failed = True
                    _add_unique(reasons, "capacity_full")
                    issue = (
                        f"{machine.code} ({machine.name}) capacity is full over the next "
                        f"{MAX_SCHEDULE_HORIZON_DAYS} days"
                    )
                    machine_issues.append(issue)
                    cause_phrases.append(issue)
                    timeline.append(
                        {
                            "product_sku": product.sku,
                            "product_name": product.name,
                            "sequence": step.sequence,
                            "machine_code": machine.code,
                            "machine_name": machine.name,
                            "machine_status": machine.status,
                            "setup_time_minutes": machine.setup_time_minutes,
                            "units": to_produce,
                            "start_date": step_start.isoformat() if step_start else None,
                            "end_date": None,
                            "days_used": days_used,
                            "blocked_reason": "Daily machine capacity full",
                        }
                    )
                    break

                timeline.append(
                    {
                        "product_sku": product.sku,
                        "product_name": product.name,
                        "sequence": step.sequence,
                        "machine_code": machine.code,
                        "machine_name": machine.name,
                        "machine_status": machine.status,
                        "setup_time_minutes": machine.setup_time_minutes,
                        "units": to_produce,
                        "start_date": step_start.isoformat() if step_start else None,
                        "end_date": step_end.isoformat(),
                        "days_used": days_used,
                        "blocked_reason": None,
                    }
                )
                step_earliest_start = step_end + timedelta(days=1)

            if not product_failed:
                completion_dates.append(step_earliest_start - timedelta(days=1))

    if total_to_produce == 0:
        earliest_completion_date: date | None = start_date
    elif completion_dates and not offline_detected and not horizon_exceeded:
        earliest_completion_date = max(completion_dates)
    else:
        earliest_completion_date = None

    transit_days, transit_source = lookup_transit_days(delivery_city)
    expected_delivery_date = (
        earliest_completion_date + timedelta(days=transit_days)
        if earliest_completion_date is not None
        else None
    )

    is_past_due = bool(due_date is not None and due_date < ref_today)
    if is_past_due:
        has_capacity_issue = True
        _add_unique(reasons, "due_date_in_past")
        cause_phrases.append(f"due date {due_date.isoformat()} is already in the past (today is {ref_today.isoformat()})")
    elif due_date is not None and expected_delivery_date is not None and expected_delivery_date > due_date:
        has_capacity_issue = True
        city_label = delivery_city or "destination"
        if earliest_completion_date is not None and earliest_completion_date <= due_date:
            _add_unique(reasons, "transit_time_exceeds_due_date")
            cause_phrases.append(
                f"transit time ({transit_days} day(s) to {city_label}) pushes expected delivery "
                f"to {expected_delivery_date.isoformat()}, past due date {due_date.isoformat()}"
            )
        else:
            _add_unique(reasons, "schedule_exceeds_due_date")
            cause_phrases.append(
                f"capacity full / schedule finishes {earliest_completion_date.isoformat()} "
                f"(delivery {expected_delivery_date.isoformat()}), past due date {due_date.isoformat()}"
            )

    return {
        "timeline": timeline,
        "daily_allocations": daily_allocations,
        "machine_issues": machine_issues,
        "reasons": reasons,
        "cause_phrases": cause_phrases,
        "has_capacity_issue": has_capacity_issue,
        "offline_detected": offline_detected,
        "horizon_exceeded": horizon_exceeded,
        "earliest_completion_date": earliest_completion_date,
        "transit_days": transit_days,
        "transit_source": transit_source,
        "expected_delivery_date": expected_delivery_date,
        "is_past_due": is_past_due,
    }


def run_feasibility_check(
    db: Session,
    order_id: int,
    reference_date: date | None = None,
    tz_name: str | None = None,
    trigger_supplier_selection: bool = True,
) -> OrderFeasibilityCheck:
    """Run a pure-Python read-only stock and production feasibility check for an order.

    Does NOT reserve inventory, book machines, or guess supplier arrival dates.
    Saves and returns an OrderFeasibilityCheck snapshot with UTC checked_at timestamp.
    """
    today = reference_date or get_today_ist(tz_name)

    order = db.scalars(
        select(Order)
        .options(
            joinedload(Order.customer),
            selectinload(Order.items)
            .joinedload(OrderItem.product)
            .selectinload(Product.bom_items)
            .joinedload(BillOfMaterial.raw_material),
            selectinload(Order.items)
            .joinedload(OrderItem.product)
            .selectinload(Product.routing_steps)
            .joinedload(ProductRouting.machine),
        )
        .where(Order.id == order_id)
    ).unique().one_or_none()

    if order is None:
        raise LookupError(f"Order {order_id} not found.")

    fg_inventory: dict[int, Inventory] = {
        inv.product_id: inv
        for inv in db.scalars(select(Inventory).where(Inventory.item_type == "product")).all()
        if inv.product_id is not None
    }
    rm_inventory: dict[int, Inventory] = {
        inv.raw_material_id: inv
        for inv in db.scalars(select(Inventory).where(Inventory.item_type == "raw_material")).all()
        if inv.raw_material_id is not None
    }

    # Preload this order's own active reservations so feasibility excludes its own holds
    own_reserved_by_inv: dict[int, Decimal] = {}
    for res in db.scalars(
        select(InventoryReservation).where(
            InventoryReservation.order_id == order.id,
            InventoryReservation.status == "active",
        )
    ).all():
        own_reserved_by_inv[res.inventory_id] = (
            own_reserved_by_inv.get(res.inventory_id, Decimal("0")) + res.quantity
        )

    item_results: list[dict[str, Any]] = []
    material_needs: dict[int, dict[str, Any]] = {}
    items_to_produce: list[tuple[Product, int]] = []
    total_ordered = 0
    total_stock_used = 0
    total_to_produce = 0

    for item in order.items:
        total_ordered += item.quantity
        inv = fg_inventory.get(item.product_id)
        if inv is not None:
            on_hand = inv.quantity_on_hand
            own_res = own_reserved_by_inv.get(inv.id, Decimal("0"))
            reserved = max(Decimal("0"), inv.quantity_reserved - own_res)
            available_dec = max(Decimal("0"), on_hand - reserved)
        else:
            on_hand = Decimal("0")
            reserved = Decimal("0")
            available_dec = Decimal("0")

        available_units = int(available_dec.to_integral_value(rounding="ROUND_FLOOR"))
        stock_used = min(item.quantity, available_units)
        to_produce = item.quantity - stock_used

        total_stock_used += stock_used
        total_to_produce += to_produce

        item_results.append(
            {
                "product_id": item.product_id,
                "product_sku": item.product.sku,
                "product_name": item.product.name,
                "ordered_qty": item.quantity,
                "finished_on_hand": int(on_hand.to_integral_value(rounding="ROUND_FLOOR")),
                "finished_reserved": int(reserved.to_integral_value(rounding="ROUND_FLOOR")),
                "finished_available": available_units,
                "stock_used": stock_used,
                "qty_to_produce": to_produce,
            }
        )

        if to_produce > 0:
            items_to_produce.append((item.product, to_produce))
            for bom in item.product.bom_items:
                rm = bom.raw_material
                net_qty = (Decimal(to_produce) * bom.quantity_per_unit).quantize(
                    QTY_QUANT, rounding=ROUND_HALF_UP
                )
                waste_multiplier = Decimal("1") + (bom.waste_factor_pct / Decimal("100"))
                gross_qty = (net_qty * waste_multiplier).quantize(QTY_QUANT, rounding=ROUND_HALF_UP)

                entry = material_needs.get(rm.id)
                if entry is None:
                    rm_inv = rm_inventory.get(rm.id)
                    rm_on_hand = rm_inv.quantity_on_hand if rm_inv else Decimal("0")
                    own_rm_res = own_reserved_by_inv.get(rm_inv.id, Decimal("0")) if rm_inv else Decimal("0")
                    rm_reserved = (
                        max(Decimal("0"), rm_inv.quantity_reserved - own_rm_res)
                        if rm_inv
                        else Decimal("0")
                    )
                    rm_avail = max(Decimal("0"), rm_on_hand - rm_reserved).quantize(
                        QTY_QUANT, rounding=ROUND_HALF_UP
                    )
                    material_needs[rm.id] = {
                        "raw_material_id": rm.id,
                        "code": rm.code,
                        "name": rm.name,
                        "unit": bom.unit,
                        "net_needed": net_qty,
                        "waste_pct_max": bom.waste_factor_pct,
                        "needed": gross_qty,
                        "on_hand": rm_on_hand.quantize(QTY_QUANT, rounding=ROUND_HALF_UP),
                        "reserved": rm_reserved.quantize(QTY_QUANT, rounding=ROUND_HALF_UP),
                        "available": rm_avail,
                    }
                else:
                    entry["net_needed"] += net_qty
                    entry["needed"] += gross_qty
                    entry["waste_pct_max"] = max(entry["waste_pct_max"], bom.waste_factor_pct)

    material_table: list[dict[str, Any]] = []
    short_materials: list[dict[str, Any]] = []
    for entry in sorted(material_needs.values(), key=lambda x: x["code"]):
        needed = entry["needed"].quantize(QTY_QUANT, rounding=ROUND_HALF_UP)
        available = entry["available"].quantize(QTY_QUANT, rounding=ROUND_HALF_UP)
        short = max(Decimal("0"), needed - available).quantize(QTY_QUANT, rounding=ROUND_HALF_UP)
        row = {
            "raw_material_id": entry["raw_material_id"],
            "code": entry["code"],
            "name": entry["name"],
            "unit": entry["unit"],
            "net_needed": _fmt_qty(entry["net_needed"]),
            "waste_pct": f"{entry['waste_pct_max']:.2f}",
            "needed": _fmt_qty(needed),
            "available": _fmt_qty(available),
            "short": _fmt_qty(short),
            "is_short": short > 0,
        }
        material_table.append(row)
        if short > 0:
            short_materials.append(
                {
                    "raw_material_id": entry["raw_material_id"],
                    "code": entry["code"],
                    "name": entry["name"],
                    "short": short,
                    "unit": entry["unit"],
                }
            )

    has_material_shortage = len(short_materials) > 0
    delivery_city = order.delivery_city or (order.customer.city if order.customer else None)
    due_date = order.due_date

    sim = simulate_production_and_delivery(
        db=db,
        items_to_produce=items_to_produce,
        start_date=today,
        delivery_city=delivery_city,
        due_date=due_date,
        today=today,
        exclude_order_id=order.id,
    )

    earliest_completion_date: date | None = sim["earliest_completion_date"]
    expected_delivery_date: date | None = sim["expected_delivery_date"]
    has_capacity_issue: bool = sim["has_capacity_issue"]

    final_reasons: list[str] = []
    if has_material_shortage:
        _add_unique(final_reasons, "MATERIAL_SHORTAGE")
    if has_capacity_issue:
        _add_unique(final_reasons, "CAPACITY_SHORTAGE")
    for r in sim["reasons"]:
        _add_unique(final_reasons, r)

    if has_material_shortage:
        result = "MATERIAL_SHORTAGE"
    elif has_capacity_issue:
        result = "CAPACITY_SHORTAGE"
    elif total_to_produce > 0:
        result = "CAN_PRODUCE"
    else:
        result = "FROM_STOCK"

    dates_label = "assuming material is available" if has_material_shortage else None

    summary_parts: list[str] = []
    if has_material_shortage:
        ranked_shorts = sorted(short_materials, key=lambda x: x["short"], reverse=True)
        top = ranked_shorts[0]
        extra = f" and {len(ranked_shorts) - 1} more" if len(ranked_shorts) > 1 else ""
        summary_parts.append(
            f"Material shortage: {top['code']} ({top['name']}) short by "
            f"{_fmt_qty_short(top['short'])} {top['unit']}{extra}"
        )
    if sim["cause_phrases"]:
        summary_parts.extend(sim["cause_phrases"])

    if result == "FROM_STOCK":
        due_txt = f" (due {due_date.isoformat()})" if due_date else ""
        summary = (
            f"All {total_ordered} boxes available from finished stock; expected delivery "
            f"{expected_delivery_date.isoformat()}{due_txt} with {sim['transit_days']} day(s) transit."
        )
    elif result == "CAN_PRODUCE":
        due_txt = f" (due {due_date.isoformat()})" if due_date else ""
        stock_txt = f"using {total_stock_used} from stock and " if total_stock_used > 0 else ""
        summary = (
            f"Can fulfill by {stock_txt}producing {total_to_produce} boxes; finishes "
            f"{earliest_completion_date.isoformat()}, expected delivery "
            f"{expected_delivery_date.isoformat()}{due_txt}."
        )
    else:
        joined = "; ".join(summary_parts)
        summary = (joined[0].upper() + joined[1:] if joined else result) + "."
        if has_material_shortage and expected_delivery_date is not None:
            summary += (
                f" Production finishes {earliest_completion_date.isoformat()} and delivery "
                f"{expected_delivery_date.isoformat()} (assuming material is available)."
            )

    details: dict[str, Any] = {
        "reference_date": today.isoformat(),
        "total_ordered": total_ordered,
        "total_stock_used": total_stock_used,
        "total_to_produce": total_to_produce,
        "items": item_results,
        "materials": material_table,
        "timeline": sim["timeline"],
        "machine_issues": sim["machine_issues"],
        "earliest_completion_date": earliest_completion_date.isoformat() if earliest_completion_date else None,
        "delivery_city": delivery_city,
        "transit_days": sim["transit_days"],
        "transit_source": sim["transit_source"],
        "expected_delivery_date": expected_delivery_date.isoformat() if expected_delivery_date else None,
        "due_date": due_date.isoformat() if due_date else None,
        "is_past_due": sim["is_past_due"],
        "dates_note": dates_label,
    }

    check = OrderFeasibilityCheck(
        order_id=order.id,
        result=result,
        reasons=final_reasons,
        summary=summary,
        details_json=details,
        checked_at=datetime.now(timezone.utc),
    )
    db.add(check)
    db.commit()
    db.refresh(check)

    # Automatic Task 4 trigger when MATERIAL_SHORTAGE applies; never break feasibility or intake
    if trigger_supplier_selection and has_material_shortage:
        try:
            from app.services.supplier_selection import run_supplier_selection

            run_supplier_selection(
                db=db,
                order_id=order.id,
                feasibility_check_id=check.id,
                overrides=None,  # preserve existing manual overrides across Re-check!
                reference_date=today,
            )
        except Exception as exc:
            logger.warning("Automatic supplier selection failed for order %s: %s", order.order_number, exc)
            db.rollback()
            db.refresh(check)

    # Keep any existing draft/send_failed quotation in sync (never send a stale PDF)
    try:
        from app.services.quotations import regenerate_draft_quotation_if_exists

        regenerate_draft_quotation_if_exists(db, order.id, reference_date=today)
    except Exception as exc:
        logger.warning("Draft quotation regeneration failed for order %s: %s", order.order_number, exc)
        db.rollback()
        db.refresh(check)

    return check
