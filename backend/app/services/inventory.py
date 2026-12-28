from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload, selectinload

from app.config import Settings, get_settings
from app.models import (
    BillOfMaterial,
    Inventory,
    InventoryReservation,
    Order,
    OrderFeasibilityCheck,
    OrderItem,
    OrderStatus,
    Product,
    ProductRouting,
    ProductionRequest,
    PurchaseOrder,
    RawMaterial,
    StockMovement,
    SupplierMaterial,
)
from app.services.feasibility import (
    get_today_ist,
    run_feasibility_check,
    simulate_production_and_delivery,
)

logger = logging.getLogger(__name__)

QTY_QUANT = Decimal("0.0001")
MONEY_QUANT = Decimal("0.01")

OPEN_FOR_RECHECK_STATUSES = {
    OrderStatus.RECEIVED.value,
    OrderStatus.NEEDS_CLARIFICATION.value,
    OrderStatus.AWAITING_APPROVAL.value,
    OrderStatus.QUOTED.value,
    OrderStatus.ACCEPTED.value,
    OrderStatus.IN_PRODUCTION.value,
}
RESERVABLE_ORDER_STATUSES = {
    OrderStatus.ACCEPTED.value,
    OrderStatus.IN_PRODUCTION.value,
}


def _to_qty(value: Decimal | int | str) -> Decimal:
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError(f"Invalid quantity value: {value!r}") from exc
    if not dec.is_finite():
        raise ValueError("Quantity must be a finite number.")
    return dec.quantize(QTY_QUANT, rounding=ROUND_HALF_UP)


def _stock_status(available: Decimal, reorder_level: Decimal) -> str:
    if available <= Decimal("0"):
        return "out_of_stock"
    if available <= reorder_level:
        return "low_stock"
    return "in_stock"


def _fmt_qty(val: Decimal) -> str:
    return f"{val.quantize(QTY_QUANT, rounding=ROUND_HALF_UP):.4f}"


def record_stock_movement(
    db: Session,
    *,
    inventory: Inventory,
    movement_type: str,
    quantity_before: Decimal,
    quantity_after: Decimal,
    reason: str,
    order_id: int | None = None,
    po_id: int | None = None,
    reference: str | None = None,
    created_at: datetime | None = None,
) -> StockMovement:
    before = quantity_before.quantize(QTY_QUANT, rounding=ROUND_HALF_UP)
    after = quantity_after.quantize(QTY_QUANT, rounding=ROUND_HALF_UP)
    change = (after - before).quantize(QTY_QUANT, rounding=ROUND_HALF_UP)
    movement = StockMovement(
        inventory_id=inventory.id,
        item_type=inventory.item_type,
        raw_material_id=inventory.raw_material_id,
        product_id=inventory.product_id,
        movement_type=movement_type,
        quantity_change=change,
        quantity_before=before,
        quantity_after=after,
        reason=reason.strip(),
        order_id=order_id,
        po_id=po_id,
        reference=reference.strip() if reference and reference.strip() else None,
        created_at=created_at or datetime.now(timezone.utc),
    )
    db.add(movement)
    return movement


def serialize_inventory_item(inv: Inventory) -> dict[str, Any]:
    on_hand = inv.quantity_on_hand.quantize(QTY_QUANT, rounding=ROUND_HALF_UP)
    reserved = inv.quantity_reserved.quantize(QTY_QUANT, rounding=ROUND_HALF_UP)
    available = max(Decimal("0"), on_hand - reserved).quantize(QTY_QUANT, rounding=ROUND_HALF_UP)
    reorder = inv.reorder_level.quantize(QTY_QUANT, rounding=ROUND_HALF_UP)

    if inv.item_type == "raw_material" and inv.raw_material is not None:
        code = inv.raw_material.code
        name = inv.raw_material.name
        category_or_type = inv.raw_material.category
        unit = inv.raw_material.unit
    elif inv.item_type == "product" and inv.product is not None:
        code = inv.product.sku
        name = inv.product.name
        category_or_type = inv.product.category
        unit = "units"
    else:
        code = f"INV-{inv.id}"
        name = "Unknown Item"
        category_or_type = ""
        unit = "units"

    return {
        "id": inv.id,
        "item_type": inv.item_type,
        "raw_material_id": inv.raw_material_id,
        "product_id": inv.product_id,
        "code": code,
        "name": name,
        "category_or_type": category_or_type,
        "unit": unit,
        "quantity_on_hand": _fmt_qty(on_hand),
        "quantity_reserved": _fmt_qty(reserved),
        "quantity_available": _fmt_qty(available),
        "reorder_level": _fmt_qty(reorder),
        "warehouse_location": inv.warehouse_location,
        "status": _stock_status(available, reorder),
        "updated_at": inv.updated_at,
    }


def serialize_movement(mv: StockMovement) -> dict[str, Any]:
    if mv.item_type == "raw_material" and mv.raw_material is not None:
        code = mv.raw_material.code
        name = mv.raw_material.name
        unit = mv.raw_material.unit
    elif mv.item_type == "product" and mv.product is not None:
        code = mv.product.sku
        name = mv.product.name
        unit = "units"
    else:
        code = f"INV-{mv.inventory_id}"
        name = "Unknown Item"
        unit = "units"

    return {
        "id": mv.id,
        "inventory_id": mv.inventory_id,
        "item_type": mv.item_type,
        "item_code": code,
        "item_name": name,
        "unit": unit,
        "movement_type": mv.movement_type,
        "quantity_change": _fmt_qty(mv.quantity_change),
        "quantity_before": _fmt_qty(mv.quantity_before),
        "quantity_after": _fmt_qty(mv.quantity_after),
        "reason": mv.reason,
        "order_id": mv.order_id,
        "order_number": mv.order.order_number if mv.order else None,
        "po_id": mv.po_id,
        "po_number": mv.purchase_order.po_number if mv.purchase_order else None,
        "reference": mv.reference,
        "created_at": mv.created_at,
    }


def list_inventory_items(db: Session, item_type: str | None = None) -> list[dict[str, Any]]:
    stmt = select(Inventory).options(
        joinedload(Inventory.raw_material),
        joinedload(Inventory.product),
    )
    if item_type in {"raw_material", "product"}:
        stmt = stmt.where(Inventory.item_type == item_type)
    rows = db.scalars(stmt).unique().all()
    items = [serialize_inventory_item(r) for r in rows]
    items.sort(key=lambda x: (x["item_type"], x["code"]))
    return items


def get_inventory_summary(db: Session) -> dict[str, Any]:
    items = list_inventory_items(db)
    raw = [i for i in items if i["item_type"] == "raw_material"]
    fg = [i for i in items if i["item_type"] == "product"]
    suppliers_count = len(db.scalars(select(SupplierMaterial.supplier_id).distinct()).all())

    return {
        "out_of_stock_count": sum(1 for i in items if i["status"] == "out_of_stock"),
        "low_stock_count": sum(1 for i in items if i["status"] == "low_stock"),
        "in_stock_count": sum(1 for i in items if i["status"] == "in_stock"),
        "raw_materials_count": len(raw),
        "raw_materials_out_of_stock": sum(1 for i in raw if i["status"] == "out_of_stock"),
        "raw_materials_low_stock": sum(1 for i in raw if i["status"] == "low_stock"),
        "finished_boxes_count": len(fg),
        "finished_boxes_out_of_stock": sum(1 for i in fg if i["status"] == "out_of_stock"),
        "finished_boxes_low_stock": sum(1 for i in fg if i["status"] == "low_stock"),
        "suppliers_count": suppliers_count,
    }


def list_supplier_materials(db: Session) -> list[dict[str, Any]]:
    rows = db.scalars(
        select(SupplierMaterial).options(
            joinedload(SupplierMaterial.supplier),
            joinedload(SupplierMaterial.raw_material),
        )
    ).unique().all()

    result = [
        {
            "id": sm.id,
            "supplier_id": sm.supplier_id,
            "supplier_name": sm.supplier.name,
            "supplier_city": sm.supplier.city,
            "supplier_email": sm.supplier.email,
            "reliability_score": f"{sm.supplier.reliability_score:.2f}",
            "payment_terms": sm.supplier.payment_terms,
            "raw_material_id": sm.raw_material_id,
            "material_code": sm.raw_material.code,
            "material_name": sm.raw_material.name,
            "unit": sm.raw_material.unit,
            "unit_cost": f"{sm.unit_cost:.2f}",
            "lead_time_days": sm.lead_time_days,
            "min_order_qty": _fmt_qty(sm.min_order_qty),
            "is_preferred": sm.is_preferred,
        }
        for sm in rows
    ]
    result.sort(key=lambda r: (r["material_code"], Decimal(r["unit_cost"]), r["supplier_name"]))
    return result


def list_stock_movements(
    db: Session,
    *,
    limit: int = 100,
    inventory_id: int | None = None,
    movement_type: str | None = None,
) -> list[dict[str, Any]]:
    stmt = (
        select(StockMovement)
        .options(
            joinedload(StockMovement.raw_material),
            joinedload(StockMovement.product),
            joinedload(StockMovement.order),
            joinedload(StockMovement.purchase_order),
        )
        .order_by(StockMovement.created_at.desc(), StockMovement.id.desc())
        .limit(limit)
    )
    if inventory_id is not None:
        stmt = stmt.where(StockMovement.inventory_id == inventory_id)
    if movement_type:
        stmt = stmt.where(StockMovement.movement_type == movement_type)
    rows = db.scalars(stmt).unique().all()
    return [serialize_movement(r) for r in rows]


def _load_order_for_allocation(db: Session, order_id: int) -> Order | None:
    return db.scalars(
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
            selectinload(Order.inventory_reservations),
            selectinload(Order.feasibility_checks),
            selectinload(Order.supplier_recommendations),
            selectinload(Order.purchase_orders).joinedload(PurchaseOrder.supplier),
            selectinload(Order.quotations),
            selectinload(Order.production_request),
            selectinload(Order.machine_bookings),
        )
        .where(Order.id == order_id)
    ).unique().one_or_none()


def _order_needs_item(
    order: Order,
    added_rm_ids: set[int],
    added_prod_ids: set[int],
) -> bool:
    latest_check = order.feasibility_checks[0] if order.feasibility_checks else None
    if latest_check is not None:
        details = latest_check.details_json or {}
        if added_rm_ids:
            for mat in details.get("materials") or []:
                rm_id = int(mat["raw_material_id"])
                short = Decimal(str(mat.get("short") or 0))
                if rm_id in added_rm_ids and short > 0:
                    return True
        if added_prod_ids:
            for it in details.get("items") or []:
                prod_id = int(it["product_id"])
                to_prod = int(it.get("qty_to_produce") or 0)
                if prod_id in added_prod_ids and to_prod > 0:
                    return True
        # Also catch accepted/in_production orders whose active raw material reservation is below needed
        if order.status in RESERVABLE_ORDER_STATUSES:
            if added_rm_ids:
                for mat in details.get("materials") or []:
                    rm_id = int(mat["raw_material_id"])
                    if rm_id in added_rm_ids:
                        needed = Decimal(str(mat.get("needed") or 0))
                        # Check if active reservation is strictly less than needed
                        matched_res = next(
                            (
                                r.quantity
                                for r in order.inventory_reservations
                                if r.status == "active"
                                and r.item_type == "raw_material"
                                and r.raw_material_id == rm_id
                            ),
                            Decimal("0"),
                        )
                        if matched_res < needed:
                            return True
        return False

    # Fallback if an order has no feasibility check yet: check BOM / items
    if added_prod_ids and any(oi.product_id in added_prod_ids for oi in order.items):
        return True
    if added_rm_ids:
        for oi in order.items:
            if any(b.raw_material_id in added_rm_ids for b in oi.product.bom_items):
                return True
    return False


def _order_raw_material_needs(order: Order) -> dict[int, Decimal]:
    """Compute total raw material needed for an order based on remaining qty to produce."""
    active_fg_by_prod = {
        r.product_id: r.quantity
        for r in order.inventory_reservations
        if r.status == "active" and r.item_type == "product" and r.product_id is not None
    }
    needs: dict[int, Decimal] = {}
    for oi in order.items:
        reserved_fg = int(
            active_fg_by_prod.get(oi.product_id, Decimal("0")).to_integral_value(rounding="ROUND_FLOOR")
        )
        to_produce = max(0, oi.quantity - reserved_fg)
        if to_produce <= 0:
            continue
        for bom in oi.product.bom_items:
            gross = (
                Decimal(to_produce)
                * bom.quantity_per_unit
                * (Decimal("1") + bom.waste_factor_pct / Decimal("100"))
            ).quantize(QTY_QUANT, rounding=ROUND_HALF_UP)
            needs[bom.raw_material_id] = (needs.get(bom.raw_material_id, Decimal("0")) + gross).quantize(
                QTY_QUANT, rounding=ROUND_HALF_UP
            )
    return needs


def _top_up_order_reservations(
    db: Session,
    order: Order,
    added_rm_ids: set[int],
    added_prod_ids: set[int],
) -> list[dict[str, Any]]:
    """Reserve newly available stock for an accepted/in_production order without double-reserving."""
    allocations: list[dict[str, Any]] = []
    existing_by_inv: dict[int, InventoryReservation] = {
        r.inventory_id: r for r in order.inventory_reservations
    }

    # 1. Finished boxes (only if order still needs finished goods and has not dispatched)
    if added_prod_ids:
        fg_by_prod = {
            inv.product_id: inv
            for inv in db.scalars(select(Inventory).where(Inventory.item_type == "product")).all()
            if inv.product_id in added_prod_ids
        }
        for oi in order.items:
            if oi.product_id not in added_prod_ids:
                continue
            inv = fg_by_prod.get(oi.product_id)
            if inv is None:
                continue
            existing = existing_by_inv.get(inv.id)
            if existing is not None and existing.status == "consumed":
                continue
            own_active = existing.quantity if (existing and existing.status == "active") else Decimal("0")
            want_more = max(Decimal("0"), Decimal(oi.quantity) - own_active)
            if want_more <= 0:
                continue
            avail = max(Decimal("0"), inv.quantity_on_hand - inv.quantity_reserved).quantize(QTY_QUANT)
            add_qty = min(want_more, avail).to_integral_value(rounding="ROUND_FLOOR")
            if add_qty <= 0:
                continue
            inv.quantity_reserved = (inv.quantity_reserved + add_qty).quantize(QTY_QUANT)
            if existing is None:
                res = InventoryReservation(
                    order_id=order.id,
                    inventory_id=inv.id,
                    item_type="product",
                    product_id=oi.product_id,
                    raw_material_id=None,
                    quantity=add_qty,
                    status="active",
                )
                db.add(res)
                existing_by_inv[inv.id] = res
            else:
                existing.status = "active"
                existing.released_at = None
                existing.quantity = (own_active + add_qty).quantize(QTY_QUANT)
            allocations.append(
                {
                    "order_id": order.id,
                    "order_number": order.order_number,
                    "code": oi.product.sku,
                    "name": oi.product.name,
                    "item_type": "product",
                    "reserved_added": _fmt_qty(add_qty),
                }
            )

    # 2. Raw materials (based on remaining qty to produce after active FG reservations)
    if added_rm_ids:
        rm_needs = _order_raw_material_needs(order)
        rm_by_id = {
            inv.raw_material_id: inv
            for inv in db.scalars(
                select(Inventory)
                .options(joinedload(Inventory.raw_material))
                .where(Inventory.item_type == "raw_material")
            ).unique().all()
            if inv.raw_material_id in added_rm_ids
        }
        for rm_id in sorted(added_rm_ids):
            needed = rm_needs.get(rm_id, Decimal("0"))
            inv = rm_by_id.get(rm_id)
            if inv is None or needed <= 0:
                continue
            existing = existing_by_inv.get(inv.id)
            if existing is not None and existing.status == "consumed":
                continue
            own_active = existing.quantity if (existing and existing.status == "active") else Decimal("0")
            short_qty = max(Decimal("0"), needed - own_active).quantize(QTY_QUANT)
            if short_qty <= 0:
                continue
            avail = max(Decimal("0"), inv.quantity_on_hand - inv.quantity_reserved).quantize(QTY_QUANT)
            add_qty = min(short_qty, avail).quantize(QTY_QUANT, rounding=ROUND_HALF_UP)
            if add_qty <= 0:
                continue
            inv.quantity_reserved = (inv.quantity_reserved + add_qty).quantize(QTY_QUANT)
            if existing is None:
                res = InventoryReservation(
                    order_id=order.id,
                    inventory_id=inv.id,
                    item_type="raw_material",
                    product_id=None,
                    raw_material_id=rm_id,
                    quantity=add_qty,
                    status="active",
                )
                db.add(res)
                existing_by_inv[inv.id] = res
            else:
                existing.status = "active"
                existing.released_at = None
                existing.quantity = (own_active + add_qty).quantize(QTY_QUANT)
            allocations.append(
                {
                    "order_id": order.id,
                    "order_number": order.order_number,
                    "code": inv.raw_material.code if inv.raw_material else f"RM-{rm_id}",
                    "name": inv.raw_material.name if inv.raw_material else f"Material #{rm_id}",
                    "item_type": "raw_material",
                    "reserved_added": _fmt_qty(add_qty),
                }
            )

    if allocations:
        db.commit()
    return allocations


def _sync_draft_pos_and_warnings(
    db: Session,
    order: Order,
    check: OrderFeasibilityCheck,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Update/cancel draft POs that changed after stock addition; warn (never modify) sent/simulated POs."""
    updated_pos: list[dict[str, Any]] = []
    warnings: list[str] = []

    short_by_rm: dict[int, Decimal] = {}
    for mat in check.details_json.get("materials") or []:
        short = Decimal(str(mat.get("short") or 0)).quantize(QTY_QUANT, rounding=ROUND_HALF_UP)
        if short > 0:
            short_by_rm[int(mat["raw_material_id"])] = short

    for po in order.purchase_orders:
        if po.status in {"sent", "simulated", "cancellation_needed"}:
            warnings.append(
                f"Order {order.order_number} has {po.status} PO {po.po_number} "
                f"— not modified automatically. Review manually."
            )
            continue
        if po.status not in {"draft", "send_failed"}:
            continue

        new_items: list[dict[str, Any]] = []
        new_total = Decimal("0.00")
        changed = False

        for it in po.items_json or []:
            rm_id = int(it["raw_material_id"])
            rem_short = short_by_rm.get(rm_id, Decimal("0"))
            if rem_short <= 0:
                changed = True
                continue

            sm = db.scalars(
                select(SupplierMaterial).where(
                    SupplierMaterial.supplier_id == po.supplier_id,
                    SupplierMaterial.raw_material_id == rm_id,
                )
            ).first()
            moq = sm.min_order_qty if sm is not None else Decimal(str(it.get("moq") or "0"))
            unit_cost = sm.unit_cost if sm is not None else Decimal(str(it.get("unit_cost") or "0"))
            new_purchase_qty = max(rem_short, moq).quantize(QTY_QUANT, rounding=ROUND_HALF_UP)
            new_line_total = (new_purchase_qty * unit_cost).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

            old_qty = Decimal(str(it.get("purchase_qty") or "0")).quantize(QTY_QUANT, rounding=ROUND_HALF_UP)
            old_short = Decimal(str(it.get("shortage_qty") or "0")).quantize(QTY_QUANT, rounding=ROUND_HALF_UP)
            if new_purchase_qty != old_qty or rem_short != old_short:
                changed = True

            updated_it = dict(it)
            updated_it["shortage_qty"] = _fmt_qty(rem_short)
            updated_it["moq"] = _fmt_qty(moq)
            updated_it["purchase_qty"] = _fmt_qty(new_purchase_qty)
            updated_it["unit_cost"] = f"{unit_cost:.2f}"
            updated_it["line_total"] = f"{new_line_total:.2f}"
            new_items.append(updated_it)
            new_total = (new_total + new_line_total).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

        if not new_items:
            po.status = "cancelled"
            po.notes = "Cancelled automatically: material shortage cleared after stock addition."
            updated_pos.append(
                {
                    "po_id": po.id,
                    "po_number": po.po_number,
                    "order_number": order.order_number,
                    "action": "cancelled",
                }
            )
        elif changed:
            po.items_json = new_items
            po.subtotal = new_total
            po.total_amount = new_total
            po.notes = "Updated automatically after stock addition (remaining shortage recalculated)."
            updated_pos.append(
                {
                    "po_id": po.id,
                    "po_number": po.po_number,
                    "order_number": order.order_number,
                    "action": "updated",
                    "new_total": f"{new_total:.2f}",
                }
            )

    return updated_pos, warnings


def _sync_pending_production_request(
    db: Session,
    order: Order,
    check: OrderFeasibilityCheck,
    today: date,
) -> bool:
    """Update pending production request dates/items when stock changes."""
    pr: ProductionRequest | None = order.production_request
    if pr is None or pr.status != "pending":
        return False

    items_to_produce_info = [
        it for it in (check.details_json.get("items") or []) if int(it.get("qty_to_produce") or 0) > 0
    ]
    if not items_to_produce_info:
        old_items = pr.items_json or []
        if old_items:
            pr.items_json = []
            pr.timeline_json = []
            pr.start_date = None
            pr.completion_date = None
            pr.expected_delivery_date = check.details_json.get("expected_delivery_date") and date.fromisoformat(
                check.details_json["expected_delivery_date"]
            )
            pr.delivery_warning = None
            pr.notes = "Updated automatically: order can now be fulfilled from finished stock."
            return True
        return False

    latest_rec = order.supplier_recommendations[0] if order.supplier_recommendations else None
    sched_start = (
        latest_rec.all_materials_arrival_date
        if check.result == "MATERIAL_SHORTAGE"
        and latest_rec is not None
        and latest_rec.all_materials_arrival_date is not None
        else today
    )
    items_by_sku = {oi.product.sku: oi.product for oi in order.items}
    prod_pairs = [
        (items_by_sku[it["product_sku"]], int(it["qty_to_produce"]))
        for it in items_to_produce_info
        if it["product_sku"] in items_by_sku
    ]
    delivery_city = order.delivery_city or order.customer.city
    sim = simulate_production_and_delivery(
        db=db,
        items_to_produce=prod_pairs,
        start_date=sched_start,
        delivery_city=delivery_city,
        due_date=order.due_date,
        today=today,
        exclude_order_id=order.id,
    )

    new_comp = sim["earliest_completion_date"]
    new_del = sim["expected_delivery_date"]
    changed = (
        pr.start_date != sched_start
        or pr.completion_date != new_comp
        or pr.expected_delivery_date != new_del
        or pr.items_json != items_to_produce_info
    )
    if not changed:
        return False

    pr.items_json = items_to_produce_info
    pr.timeline_json = sim["timeline"]
    pr.start_date = sched_start
    pr.completion_date = new_comp
    pr.expected_delivery_date = new_del

    accepted_qtn = next(
        (q for q in order.quotations if q.status == "accepted"),
        order.quotations[0] if order.quotations else None,
    )
    quoted_del = accepted_qtn.quoted_delivery_date if accepted_qtn else order.due_date
    if quoted_del is not None and new_del is not None and new_del > quoted_del:
        pr.delivery_warning = (
            f"Updated production expects delivery on {new_del.isoformat()}, "
            f"which misses quoted delivery date {quoted_del.isoformat()}."
        )
    else:
        pr.delivery_warning = None
    pr.notes = "Production dates updated automatically after stock addition."
    return True


def allocate_and_recheck_after_stock_added(
    db: Session,
    *,
    added_raw_material_ids: set[int] | None = None,
    added_product_ids: set[int] | None = None,
    priority_order_id: int | None = None,
    settings: Settings | None = None,
    reference_date: date | None = None,
) -> dict[str, Any]:
    """After stock is added:
    1. Reserve newly available stock for accepted/in_production short orders
       (PO's order first if priority_order_id is set, then earliest due date first).
    2. Re-check affected open orders that are short of material.
    3. Update/cancel draft POs and pending production request dates.
    4. Never modify sent/simulated POs or sent/accepted quotations — emit warnings instead.
    """
    cfg = settings or get_settings()
    today = reference_date or get_today_ist(cfg.timezone)
    rm_ids = set(added_raw_material_ids or set())
    prod_ids = set(added_product_ids or set())

    result: dict[str, Any] = {
        "reserved_allocations": [],
        "rechecked_orders": [],
        "updated_pos": [],
        "warnings": [],
    }
    if not rm_ids and not prod_ids:
        return result

    candidate_ids = db.scalars(
        select(Order.id).where(Order.status.in_(tuple(OPEN_FOR_RECHECK_STATUSES)))
    ).all()

    candidates: list[Order] = []
    for oid in candidate_ids:
        order = _load_order_for_allocation(db, oid)
        if order is None:
            continue
        latest_check = order.feasibility_checks[0] if order.feasibility_checks else None
        is_short = (
            latest_check is not None
            and (
                latest_check.result == "MATERIAL_SHORTAGE"
                or "MATERIAL_SHORTAGE" in (latest_check.reasons or [])
            )
        )
        is_reservable_target = order.status in RESERVABLE_ORDER_STATUSES
        if (is_short or is_reservable_target or order.id == priority_order_id) and _order_needs_item(
            order, rm_ids, prod_ids
        ):
            candidates.append(order)

    # Sort: priority order (PO's order) first, then earliest due date first, then id
    candidates.sort(
        key=lambda o: (
            0 if (priority_order_id is not None and o.id == priority_order_id) else 1,
            1 if o.due_date is None else 0,
            o.due_date or date.max,
            o.id,
        )
    )

    # Phase 1: Reserve newly available stock for accepted/in_production orders in priority order
    for order in candidates:
        if order.status not in RESERVABLE_ORDER_STATUSES:
            continue
        try:
            allocs = _top_up_order_reservations(db, order, rm_ids, prod_ids)
            result["reserved_allocations"].extend(allocs)
        except Exception as exc:
            logger.warning("Auto-reservation failed for order %s: %s", order.order_number, exc)
            db.rollback()
            result["warnings"].append(
                f"Auto-reservation failed for order {order.order_number}: {exc}"
            )

    # Phase 2: Re-check feasibility, sync draft POs & pending PRs, and collect warnings
    for order in candidates:
        old_result = order.feasibility_checks[0].result if order.feasibility_checks else None
        try:
            new_check = run_feasibility_check(
                db,
                order.id,
                reference_date=today,
                trigger_supplier_selection=True,
            )
            reloaded = _load_order_for_allocation(db, order.id)
            if reloaded is None:
                continue

            updated_pos, po_warnings = _sync_draft_pos_and_warnings(db, reloaded, new_check)
            pr_updated = _sync_pending_production_request(db, reloaded, new_check, today)
            db.commit()

            result["updated_pos"].extend(updated_pos)
            result["warnings"].extend(po_warnings)

            # Never modify sent, accepted, or needs_human_review quotations — only warn
            latest_qtn = reloaded.quotations[0] if reloaded.quotations else None
            if latest_qtn is not None and latest_qtn.status in {
                "sent",
                "accepted",
                "needs_human_review",
            }:
                result["warnings"].append(
                    f"Order {reloaded.order_number} has {latest_qtn.status} quotation "
                    f"{latest_qtn.quotation_number} — not modified automatically. Review manually."
                )

            result["rechecked_orders"].append(
                {
                    "order_id": reloaded.id,
                    "order_number": reloaded.order_number,
                    "old_result": old_result,
                    "new_result": new_check.result,
                    "pr_updated": pr_updated,
                }
            )
        except Exception as exc:
            logger.warning("Post-stock re-check failed for order %s: %s", order.order_number, exc)
            db.rollback()
            result["warnings"].append(
                f"Re-check failed for order {order.order_number}: {exc}"
            )

    return result


def add_stock(
    db: Session,
    *,
    inventory_id: int,
    quantity: Decimal | int | str,
    reason: str,
    reference: str | None = None,
    settings: Settings | None = None,
    reference_date: date | None = None,
) -> dict[str, Any]:
    clean_reason = (reason or "").strip()
    if not clean_reason:
        raise ValueError("Reason is required when adding stock.")

    qty = _to_qty(quantity)
    if qty <= Decimal("0"):
        raise ValueError("Quantity to add must be greater than 0.")

    inv = db.scalars(
        select(Inventory)
        .options(joinedload(Inventory.raw_material), joinedload(Inventory.product))
        .where(Inventory.id == inventory_id)
    ).unique().one_or_none()
    if inv is None:
        raise LookupError(f"Inventory item {inventory_id} not found.")

    before = inv.quantity_on_hand.quantize(QTY_QUANT, rounding=ROUND_HALF_UP)
    after = (before + qty).quantize(QTY_QUANT, rounding=ROUND_HALF_UP)
    inv.quantity_on_hand = after

    mv = record_stock_movement(
        db,
        inventory=inv,
        movement_type="manual_add",
        quantity_before=before,
        quantity_after=after,
        reason=clean_reason,
        reference=reference,
    )
    db.commit()
    db.refresh(inv)
    db.refresh(mv)

    rm_ids = {inv.raw_material_id} if inv.raw_material_id is not None else set()
    prod_ids = {inv.product_id} if inv.product_id is not None else set()
    post = allocate_and_recheck_after_stock_added(
        db,
        added_raw_material_ids=rm_ids,
        added_product_ids=prod_ids,
        settings=settings,
        reference_date=reference_date,
    )

    db.refresh(inv)
    return {
        "item": serialize_inventory_item(inv),
        "movement": serialize_movement(mv),
        **post,
    }


def adjust_stock(
    db: Session,
    *,
    inventory_id: int,
    reason: str,
    new_on_hand: Decimal | int | str | None = None,
    delta: Decimal | int | str | None = None,
    reference: str | None = None,
    settings: Settings | None = None,
    reference_date: date | None = None,
) -> dict[str, Any]:
    clean_reason = (reason or "").strip()
    if not clean_reason:
        raise ValueError("Reason is required when adjusting stock.")

    if (new_on_hand is None) == (delta is None):
        raise ValueError("Provide either 'new_on_hand' or 'delta' (not both).")

    inv = db.scalars(
        select(Inventory)
        .options(joinedload(Inventory.raw_material), joinedload(Inventory.product))
        .where(Inventory.id == inventory_id)
    ).unique().one_or_none()
    if inv is None:
        raise LookupError(f"Inventory item {inventory_id} not found.")

    before = inv.quantity_on_hand.quantize(QTY_QUANT, rounding=ROUND_HALF_UP)
    reserved = inv.quantity_reserved.quantize(QTY_QUANT, rounding=ROUND_HALF_UP)

    if new_on_hand is not None:
        after = _to_qty(new_on_hand)
    else:
        after = (before + _to_qty(delta)).quantize(QTY_QUANT, rounding=ROUND_HALF_UP)

    if after < Decimal("0"):
        raise ValueError(f"Stock cannot be negative (attempted: {after:.4f}).")
    if after < reserved:
        raise ValueError(
            f"Stock cannot be lower than reserved quantity ({reserved:.4f}); attempted: {after:.4f}."
        )
    if after == before:
        raise ValueError("Adjusted quantity must differ from current on-hand stock.")

    inv.quantity_on_hand = after
    mv = record_stock_movement(
        db,
        inventory=inv,
        movement_type="manual_adjust",
        quantity_before=before,
        quantity_after=after,
        reason=clean_reason,
        reference=reference,
    )
    db.commit()
    db.refresh(inv)
    db.refresh(mv)

    post = {
        "reserved_allocations": [],
        "rechecked_orders": [],
        "updated_pos": [],
        "warnings": [],
    }
    if after > before:
        rm_ids = {inv.raw_material_id} if inv.raw_material_id is not None else set()
        prod_ids = {inv.product_id} if inv.product_id is not None else set()
        post = allocate_and_recheck_after_stock_added(
            db,
            added_raw_material_ids=rm_ids,
            added_product_ids=prod_ids,
            settings=settings,
            reference_date=reference_date,
        )

    db.refresh(inv)
    return {
        "item": serialize_inventory_item(inv),
        "movement": serialize_movement(mv),
        **post,
    }
