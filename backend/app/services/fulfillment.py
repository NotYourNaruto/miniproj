from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from email.utils import make_msgid
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import Session, joinedload, selectinload

from app.config import Settings, get_settings
from app.models import (
    BillOfMaterial,
    Inventory,
    InventoryReservation,
    Invoice,
    MachineBooking,
    Order,
    OrderFeasibilityCheck,
    OrderItem,
    OrderStatus,
    OrderSupplierRecommendation,
    Product,
    ProductRouting,
    ProductionRequest,
    PurchaseOrder,
    Quotation,
    RawMaterial,
    Supplier,
)
from app.services.document_pdfs import (
    generate_invoice_pdf_bytes,
    generate_purchase_order_pdf_bytes,
)
from app.services.email_client import (
    is_example_address,
    sanitize_error,
    send_threaded_reply,
)
from app.services.email_templates import (
    render_invoice_email,
    render_purchase_order_email,
)
from app.services.feasibility import (
    get_today_ist,
    run_feasibility_check,
    simulate_production_and_delivery,
)

logger = logging.getLogger(__name__)

MONEY_QUANT = Decimal("0.01")
QTY_QUANT = Decimal("0.0001")
ADVANCE_PERCENT = Decimal("50.00")


class FulfillmentConflictError(RuntimeError):
    """Raised on duplicate or illegal fulfillment transitions (mapped to HTTP 409)."""


def _next_doc_number(db: Session, model_cls, field_name: str, prefix_code: str, ref_date: date) -> str:
    prefix = f"{prefix_code}-{ref_date.year}-"
    col = getattr(model_cls, field_name)
    existing = db.scalars(select(col).where(col.like(f"{prefix}%"))).all()
    max_seq = 1000
    for number in existing:
        tail = number.removeprefix(prefix)
        if tail.isdigit():
            max_seq = max(max_seq, int(tail))
    return f"{prefix}{max_seq + 1}"


def _load_order(db: Session, order_id: int) -> Order:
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
            selectinload(Order.feasibility_checks),
            selectinload(Order.supplier_recommendations),
            selectinload(Order.quotations),
            selectinload(Order.inventory_reservations),
            selectinload(Order.purchase_orders).joinedload(PurchaseOrder.supplier),
            selectinload(Order.invoices),
            selectinload(Order.machine_bookings),
        )
        .where(Order.id == order_id)
    ).unique().one_or_none()
    if order is None:
        raise LookupError(f"Order {order_id} not found.")
    return order


def _pick_invoice_source_quotation(order: Order) -> Quotation | None:
    accepted = [q for q in order.quotations if q.status == "accepted"]
    if accepted:
        return accepted[0]
    if order.quotations:
        return order.quotations[0]
    return None


def _compute_invoice_figures_from_snapshot(
    order: Order,
    cfg: Settings,
) -> tuple[Quotation | None, dict[str, Any]]:
    """Build invoice figures from accepted quotation snapshot (never current product prices)."""
    qtn = _pick_invoice_source_quotation(order)
    if qtn is not None:
        subtotal = qtn.subtotal.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
        gst_rate = qtn.gst_rate.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
        gst_amount = qtn.gst_amount.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
        total_amount = qtn.total_amount.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
        items_json = list(qtn.items_json)
        hsn_code = qtn.hsn_code
    else:
        items_json = []
        subtotal = Decimal("0.00")
        for oi in order.items:
            unit_p = oi.unit_price.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
            line_t = (unit_p * Decimal(oi.quantity)).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
            subtotal += line_t
            items_json.append(
                {
                    "product_id": oi.product_id,
                    "product_sku": oi.product.sku,
                    "product_name": oi.product.name,
                    "hsn_code": oi.product.hsn_code,
                    "quantity": oi.quantity,
                    "unit_price": f"{unit_p:.2f}",
                    "line_total": f"{line_t:.2f}",
                }
            )
        distinct_hsns = sorted({str(it.get("hsn_code") or "") for it in items_json if it.get("hsn_code")})
        hsn_code = distinct_hsns[0] if len(distinct_hsns) == 1 else ("Multiple" if len(distinct_hsns) > 1 else cfg.quotation_hsn_code)
        gst_rate = cfg.quotation_gst_rate.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
        gst_amount = (subtotal * gst_rate / Decimal("100")).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
        total_amount = (subtotal + gst_amount).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

    advance_amount = (total_amount * ADVANCE_PERCENT / Decimal("100")).quantize(
        MONEY_QUANT, rounding=ROUND_HALF_UP
    )
    balance_amount = (total_amount - advance_amount).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

    return qtn, {
        "hsn_code": hsn_code,
        "items_json": items_json,
        "subtotal": subtotal,
        "gst_rate": gst_rate,
        "gst_amount": gst_amount,
        "total_amount": total_amount,
        "advance_percent": ADVANCE_PERCENT,
        "advance_amount": advance_amount,
        "balance_amount": balance_amount,
    }


def _reserve_stock(
    db: Session,
    order: Order,
    check: OrderFeasibilityCheck,
) -> None:
    existing_by_inv = {
        res.inventory_id: res for res in order.inventory_reservations
    }

    # 1. Finished goods reservations
    fg_by_prod = {
        inv.product_id: inv
        for inv in db.scalars(select(Inventory).where(Inventory.item_type == "product")).all()
        if inv.product_id is not None
    }
    for item_info in check.details_json.get("items") or []:
        prod_id = int(item_info["product_id"])
        want = Decimal(str(item_info.get("stock_used") or 0)).quantize(QTY_QUANT, rounding=ROUND_HALF_UP)
        inv = fg_by_prod.get(prod_id)
        if inv is None or want <= 0 or inv.id in existing_by_inv:
            continue
        avail = max(Decimal("0"), inv.quantity_on_hand - inv.quantity_reserved).quantize(QTY_QUANT)
        reserve_qty = min(want, avail).quantize(QTY_QUANT, rounding=ROUND_HALF_UP)
        if reserve_qty <= 0:
            continue
        inv.quantity_reserved = (inv.quantity_reserved + reserve_qty).quantize(QTY_QUANT)
        res = InventoryReservation(
            order_id=order.id,
            inventory_id=inv.id,
            item_type="product",
            product_id=prod_id,
            raw_material_id=None,
            quantity=reserve_qty,
            status="active",
        )
        db.add(res)
        existing_by_inv[inv.id] = res

    # 2. Available raw material reservations (only what is on hand & unreserved)
    rm_by_id = {
        inv.raw_material_id: inv
        for inv in db.scalars(select(Inventory).where(Inventory.item_type == "raw_material")).all()
        if inv.raw_material_id is not None
    }
    for mat_info in check.details_json.get("materials") or []:
        rm_id = int(mat_info["raw_material_id"])
        needed = Decimal(str(mat_info.get("needed") or 0)).quantize(QTY_QUANT, rounding=ROUND_HALF_UP)
        inv = rm_by_id.get(rm_id)
        if inv is None or needed <= 0 or inv.id in existing_by_inv:
            continue
        avail = max(Decimal("0"), inv.quantity_on_hand - inv.quantity_reserved).quantize(QTY_QUANT)
        reserve_qty = min(needed, avail).quantize(QTY_QUANT, rounding=ROUND_HALF_UP)
        if reserve_qty <= 0:
            continue
        inv.quantity_reserved = (inv.quantity_reserved + reserve_qty).quantize(QTY_QUANT)
        res = InventoryReservation(
            order_id=order.id,
            inventory_id=inv.id,
            item_type="raw_material",
            product_id=None,
            raw_material_id=rm_id,
            quantity=reserve_qty,
            status="active",
        )
        db.add(res)
        existing_by_inv[inv.id] = res


def execute_order_fulfillment(
    db: Session,
    order_id: int,
    settings: Settings | None = None,
    reference_date: date | None = None,
) -> dict[str, Any]:
    """Idempotent execution on quotation acceptance. Running twice creates zero duplicates."""
    cfg = settings or get_settings()
    today = reference_date or get_today_ist(cfg.timezone)
    order = _load_order(db, order_id)

    if order.status == OrderStatus.CANCELLED.value:
        raise FulfillmentConflictError(f"Order {order.order_number} is cancelled.")

    # Capture the quoted plan BEFORE re-running fresh feasibility at fulfillment time
    qtn = _pick_invoice_source_quotation(order)
    quoted_check = db.get(OrderFeasibilityCheck, qtn.feasibility_check_id) if (qtn and qtn.feasibility_check_id) else (
        order.feasibility_checks[0] if order.feasibility_checks else None
    )
    quoted_stock_used = (
        int(quoted_check.details_json.get("total_stock_used") or 0) if quoted_check else None
    )
    quoted_to_produce = (
        int(quoted_check.details_json.get("total_to_produce") or 0) if quoted_check else None
    )

    # Always run fresh feasibility at fulfillment time (unless already fulfilled with PR/reservations)
    # so stale stock snapshots from quote time can NEVER under-produce boxes!
    already_fulfilled = order.production_request is not None or bool(order.inventory_reservations)
    if not already_fulfilled:
        check = run_feasibility_check(db, order.id, reference_date=today)
        order = _load_order(db, order_id)
    else:
        check = order.feasibility_checks[0] if order.feasibility_checks else run_feasibility_check(db, order.id, reference_date=today)
        order = _load_order(db, order_id)

    stock_changed_note: str | None = None
    if not already_fulfilled and quoted_stock_used is not None:
        fresh_stock_used = int(check.details_json.get("total_stock_used") or 0)
        fresh_to_produce = int(check.details_json.get("total_to_produce") or 0)
        if fresh_stock_used != quoted_stock_used or fresh_to_produce != quoted_to_produce:
            stock_changed_note = (
                f"Available finished stock changed since quotation "
                f"(quoted: {quoted_stock_used} from stock / {quoted_to_produce} produce; "
                f"actual: {fresh_stock_used} from stock / {fresh_to_produce} produce). "
                f"Production and shortages recalculated."
            )

    latest_rec = order.supplier_recommendations[0] if order.supplier_recommendations else None
    qtn = _pick_invoice_source_quotation(order)

    # 1. Reserve finished stock & available raw material (idempotent via unique constraint)
    _reserve_stock(db, order, check)

    # 2. Machine bookings & Production Request (idempotent)
    pr = order.production_request
    items_to_produce_info = [
        it for it in (check.details_json.get("items") or []) if int(it.get("qty_to_produce") or 0) > 0
    ]
    if items_to_produce_info and pr is None:
        items_by_sku = {oi.product.sku: oi.product for oi in order.items}
        prod_pairs = [
            (items_by_sku[it["product_sku"]], int(it["qty_to_produce"]))
            for it in items_to_produce_info
            if it["product_sku"] in items_by_sku
        ]
        sched_start = (
            latest_rec.all_materials_arrival_date
            if check.result == "MATERIAL_SHORTAGE"
            and latest_rec is not None
            and latest_rec.all_materials_arrival_date is not None
            else today
        )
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

        # Do NOT duplicate bookings if the order already has bookings (e.g. seeded ORD-2026-1004)
        if not order.machine_bookings:
            for alloc in sim["daily_allocations"]:
                db.add(
                    MachineBooking(
                        machine_id=alloc["machine_id"],
                        order_id=order.id,
                        date=alloc["date"],
                        booked_units=alloc["booked_units"],
                    )
                )

        # Rule 5: warn if stock changed and/or newly booked delivery misses quoted delivery date
        warnings_list: list[str] = []
        if stock_changed_note:
            warnings_list.append(stock_changed_note)
        quoted_del = qtn.quoted_delivery_date if qtn else order.due_date
        booked_del: date | None = sim["expected_delivery_date"]
        if quoted_del is not None and booked_del is not None and booked_del > quoted_del:
            warnings_list.append(
                f"Booked production expects delivery on {booked_del.isoformat()}, "
                f"which misses quoted delivery date {quoted_del.isoformat()}."
            )
        elif sim["offline_detected"] or sim["horizon_exceeded"]:
            warnings_list.append(
                "; ".join(sim["machine_issues"]) or "Production booking blocked by machine availability."
            )
        delivery_warning: str | None = " ".join(warnings_list) if warnings_list else None

        pr = ProductionRequest(
            pr_number=_next_doc_number(db, ProductionRequest, "pr_number", "PR", today),
            order_id=order.id,
            status="pending",
            items_json=items_to_produce_info,
            timeline_json=sim["timeline"],
            start_date=sched_start,
            completion_date=sim["earliest_completion_date"],
            expected_delivery_date=booked_del,
            delivery_warning=delivery_warning,
        )
        db.add(pr)

    # 3. One draft Purchase Order per chosen supplier (grouping multiple short materials!)
    existing_po_supplier_ids = {po.supplier_id for po in order.purchase_orders}
    if check.result == "MATERIAL_SHORTAGE" and latest_rec is not None:
        grouped: dict[int, dict[str, Any]] = {}
        for mat in latest_rec.details_json.get("materials") or []:
            selected = next((o for o in mat.get("options") or [] if o.get("is_selected")), None)
            if selected is None:
                continue
            sup_id = int(selected["supplier_id"])
            if sup_id in existing_po_supplier_ids:
                continue
            line_cost = Decimal(str(selected["total_cost"])).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
            arrival = date.fromisoformat(selected["arrival_date"]) if selected.get("arrival_date") else None
            bucket = grouped.setdefault(
                sup_id,
                {
                    "items": [],
                    "total": Decimal("0.00"),
                    "arrival": arrival,
                    "payment_terms": selected.get("payment_terms"),
                },
            )
            bucket["items"].append(
                {
                    "raw_material_id": int(mat["raw_material_id"]),
                    "code": str(mat["code"]),
                    "name": str(mat["name"]),
                    "unit": str(mat["unit"]),
                    "shortage_qty": str(mat["shortage"]),
                    "moq": str(selected["moq"]),
                    "purchase_qty": str(selected["purchase_qty"]),
                    "unit_cost": str(selected["unit_cost"]),
                    "line_total": f"{line_cost:.2f}",
                }
            )
            bucket["total"] = (bucket["total"] + line_cost).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
            if arrival is not None and (bucket["arrival"] is None or arrival > bucket["arrival"]):
                bucket["arrival"] = arrival

        for sup_id, bucket in sorted(grouped.items()):
            po_num = _next_doc_number(db, PurchaseOrder, "po_number", "PO", today)
            po = PurchaseOrder(
                po_number=po_num,
                order_id=order.id,
                supplier_id=sup_id,
                status="draft",
                items_json=bucket["items"],
                subtotal=bucket["total"],
                total_amount=bucket["total"],
                expected_arrival_date=bucket["arrival"],
                payment_terms=bucket["payment_terms"],
            )
            db.add(po)
            db.flush()

    # 4. Proforma invoice for 50% advance (built from accepted quotation snapshot!)
    existing_proforma = next((inv for inv in order.invoices if inv.invoice_type == "proforma"), None)
    if existing_proforma is None and order.items:
        src_qtn, figs = _compute_invoice_figures_from_snapshot(order, cfg)
        pi = Invoice(
            invoice_number=_next_doc_number(db, Invoice, "invoice_number", "PI", today),
            order_id=order.id,
            quotation_id=src_qtn.id if src_qtn else None,
            invoice_type="proforma",
            status="draft",
            hsn_code=figs["hsn_code"],
            items_json=figs["items_json"],
            subtotal=figs["subtotal"],
            gst_rate=figs["gst_rate"],
            gst_amount=figs["gst_amount"],
            total_amount=figs["total_amount"],
            advance_percent=figs["advance_percent"],
            advance_amount=figs["advance_amount"],
            balance_amount=figs["balance_amount"],
            amount_due_now=figs["advance_amount"],
        )
        db.add(pi)

    db.commit()
    return get_order_fulfillment_summary(db, order.id)


def mark_po_material_received(db: Session, po_id: int) -> PurchaseOrder:
    """Add PO purchased quantities to raw material on_hand inventory and log movements."""
    po, _post = receive_po_and_recheck(db, po_id)
    return po


def receive_po_and_recheck(
    db: Session,
    po_id: int,
    settings: Settings | None = None,
    reference_date: date | None = None,
) -> tuple[PurchaseOrder, dict[str, Any]]:
    """Add PO purchased quantities to raw material stock, log stock_movements, and
    allocate/re-check short orders (prioritizing this PO's order first)."""
    from app.services.inventory import allocate_and_recheck_after_stock_added, record_stock_movement

    po = db.scalars(
        select(PurchaseOrder)
        .options(joinedload(PurchaseOrder.supplier))
        .where(PurchaseOrder.id == po_id)
    ).unique().one_or_none()
    if po is None:
        raise LookupError(f"Purchase order {po_id} not found.")
    if po.status in {"received", "cancelled"}:
        raise FulfillmentConflictError(f"PO {po.po_number} is already '{po.status}'.")

    added_rm_ids: set[int] = set()
    now_utc = datetime.now(timezone.utc)
    for it in po.items_json:
        rm_id = int(it["raw_material_id"])
        added_rm_ids.add(rm_id)
        qty = Decimal(str(it["purchase_qty"])).quantize(QTY_QUANT, rounding=ROUND_HALF_UP)
        inv = db.scalars(
            select(Inventory).where(
                Inventory.item_type == "raw_material",
                Inventory.raw_material_id == rm_id,
            )
        ).first()
        if inv is None:
            before = Decimal("0.0000")
            after = qty
            inv = Inventory(
                item_type="raw_material",
                raw_material_id=rm_id,
                quantity_on_hand=after,
                quantity_reserved=Decimal("0"),
                reorder_level=Decimal("0"),
                warehouse_location="RM-RECEIVING",
            )
            db.add(inv)
            db.flush()
        else:
            before = inv.quantity_on_hand.quantize(QTY_QUANT, rounding=ROUND_HALF_UP)
            after = (before + qty).quantize(QTY_QUANT, rounding=ROUND_HALF_UP)
            inv.quantity_on_hand = after

        record_stock_movement(
            db,
            inventory=inv,
            movement_type="po_received",
            quantity_before=before,
            quantity_after=after,
            reason=f"Material received from {po.supplier.name} ({po.po_number})",
            order_id=po.order_id,
            po_id=po.id,
            reference=po.po_number,
            created_at=now_utc,
        )

    po.status = "received"
    po.received_at = now_utc
    db.commit()
    db.refresh(po)

    try:
        post = allocate_and_recheck_after_stock_added(
            db,
            added_raw_material_ids=added_rm_ids,
            priority_order_id=po.order_id,
            settings=settings,
            reference_date=reference_date,
        )
    except Exception as exc:
        logger.warning("Post-PO-receipt allocation/recheck failed for %s: %s", po.po_number, exc)
        db.rollback()
        post = {
            "reserved_allocations": [],
            "rechecked_orders": [],
            "updated_pos": [],
            "warnings": [f"Post-receipt re-check failed: {exc}"],
        }

    db.refresh(po)
    return po, post


def dispatch_order_and_create_tax_invoice(
    db: Session,
    order_id: int,
    settings: Settings | None = None,
    reference_date: date | None = None,
) -> Invoice:
    """Mark order dispatched, reduce on_hand & reserved stock, close reservations, issue Tax Invoice.

    Blocks dispatch with ValueError if stock + received material cannot cover the order.
    """
    cfg = settings or get_settings()
    today = reference_date or get_today_ist(cfg.timezone)
    order = _load_order(db, order_id)

    if order.status == OrderStatus.CANCELLED.value:
        raise FulfillmentConflictError(f"Cancelled order {order.order_number} cannot be dispatched.")
    if order.status in {OrderStatus.SHIPPED.value, OrderStatus.DELIVERED.value}:
        existing_tax = next((i for i in order.invoices if i.invoice_type == "tax"), None)
        if existing_tax is not None:
            return existing_tax

    if order.status not in {OrderStatus.ACCEPTED.value, OrderStatus.IN_PRODUCTION.value}:
        raise FulfillmentConflictError(
            f"Order {order.order_number} must be accepted or in production before dispatch (current: {order.status})."
        )

    # Calculate active reservations owned by THIS order
    active_res_by_inv: dict[int, InventoryReservation] = {
        res.inventory_id: res
        for res in order.inventory_reservations
        if res.status == "active"
    }

    # Verify stock covers finished goods used + raw materials needed for qty_to_produce
    fg_by_prod = {
        inv.product_id: inv
        for inv in db.scalars(select(Inventory).where(Inventory.item_type == "product")).all()
        if inv.product_id is not None
    }
    rm_by_id = {
        inv.raw_material_id: inv
        for inv in db.scalars(select(Inventory).where(Inventory.item_type == "raw_material")).all()
        if inv.raw_material_id is not None
    }

    fg_to_deduct: dict[int, Decimal] = {}
    rm_needed: dict[int, tuple[str, Decimal]] = {}
    for oi in order.items:
        inv = fg_by_prod.get(oi.product_id)
        own_res = active_res_by_inv[inv.id].quantity if (inv and inv.id in active_res_by_inv) else Decimal("0")
        other_res = max(Decimal("0"), (inv.quantity_reserved if inv else Decimal("0")) - own_res)
        usable_fg = max(Decimal("0"), (inv.quantity_on_hand if inv else Decimal("0")) - other_res)
        fg_use = min(Decimal(oi.quantity), usable_fg.to_integral_value(rounding="ROUND_FLOOR"))
        if inv is not None and fg_use > 0:
            fg_to_deduct[inv.id] = fg_to_deduct.get(inv.id, Decimal("0")) + fg_use
        to_make = oi.quantity - int(fg_use)
        if to_make > 0:
            for bom in oi.product.bom_items:
                gross = (
                    Decimal(to_make)
                    * bom.quantity_per_unit
                    * (Decimal("1") + bom.waste_factor_pct / Decimal("100"))
                ).quantize(QTY_QUANT, rounding=ROUND_HALF_UP)
                rm = bom.raw_material
                prev_code, prev_qty = rm_needed.get(rm.id, (rm.code, Decimal("0")))
                rm_needed[rm.id] = (prev_code, prev_qty + gross)

    # Check raw material coverage (on_hand minus OTHER orders' reservations)
    shortages: list[str] = []
    rm_to_deduct: dict[int, Decimal] = {}
    for rm_id, (rm_code, need_qty) in sorted(rm_needed.items(), key=lambda x: x[1][0]):
        inv = rm_by_id.get(rm_id)
        if inv is None:
            shortages.append(f"{rm_code} short {need_qty:.2f}")
            continue
        own_res = active_res_by_inv[inv.id].quantity if inv.id in active_res_by_inv else Decimal("0")
        other_res = max(Decimal("0"), inv.quantity_reserved - own_res)
        usable = max(Decimal("0"), inv.quantity_on_hand - other_res).quantize(QTY_QUANT)
        if usable < need_qty:
            short = (need_qty - usable).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            shortages.append(f"{rm_code} short {short:.2f}")
        else:
            rm_to_deduct[inv.id] = need_qty

    if shortages:
        open_pos = [
            po.po_number for po in order.purchase_orders if po.status not in {"received", "cancelled"}
        ]
        po_hint = (
            f" Open PO(s): {', '.join(open_pos)}. Click 'Mark material received' once stock arrives."
            if open_pos
            else ""
        )
        raise ValueError(
            f"Cannot dispatch {order.order_number}: insufficient stock/received material "
            f"({'; '.join(shortages)}).{po_hint}"
        )

    now_utc = datetime.now(timezone.utc)

    # Deduct on_hand and reserved stock, and close reservations as 'consumed'
    all_invs = {inv.id: inv for inv in list(fg_by_prod.values()) + list(rm_by_id.values())}
    for inv_id, res in active_res_by_inv.items():
        inv = all_invs[inv_id]
        inv.quantity_reserved = max(Decimal("0"), inv.quantity_reserved - res.quantity).quantize(QTY_QUANT)
        res.status = "consumed"
        res.consumed_at = now_utc

    from app.services.inventory import record_stock_movement

    for inv_id, qty in fg_to_deduct.items():
        inv = all_invs[inv_id]
        before = inv.quantity_on_hand.quantize(QTY_QUANT, rounding=ROUND_HALF_UP)
        after = max(Decimal("0"), before - qty).quantize(QTY_QUANT, rounding=ROUND_HALF_UP)
        inv.quantity_on_hand = after
        record_stock_movement(
            db,
            inventory=inv,
            movement_type="dispatch",
            quantity_before=before,
            quantity_after=after,
            reason=f"Dispatched order {order.order_number}",
            order_id=order.id,
            reference=order.order_number,
            created_at=now_utc,
        )
    for inv_id, qty in rm_to_deduct.items():
        inv = all_invs[inv_id]
        before = inv.quantity_on_hand.quantize(QTY_QUANT, rounding=ROUND_HALF_UP)
        after = max(Decimal("0"), before - qty).quantize(QTY_QUANT, rounding=ROUND_HALF_UP)
        inv.quantity_on_hand = after
        record_stock_movement(
            db,
            inventory=inv,
            movement_type="dispatch",
            quantity_before=before,
            quantity_after=after,
            reason=f"Consumed for dispatched order {order.order_number}",
            order_id=order.id,
            reference=order.order_number,
            created_at=now_utc,
        )

    order.status = OrderStatus.SHIPPED.value
    if order.production_request is not None:
        order.production_request.status = "completed"

    # Issue Tax Invoice (idempotent) from accepted quotation snapshot
    existing_tax = next((i for i in order.invoices if i.invoice_type == "tax"), None)
    if existing_tax is None:
        src_qtn, figs = _compute_invoice_figures_from_snapshot(order, cfg)
        tax_inv = Invoice(
            invoice_number=_next_doc_number(db, Invoice, "invoice_number", "INV", today),
            order_id=order.id,
            quotation_id=src_qtn.id if src_qtn else None,
            invoice_type="tax",
            status="issued",
            hsn_code=figs["hsn_code"],
            items_json=figs["items_json"],
            subtotal=figs["subtotal"],
            gst_rate=figs["gst_rate"],
            gst_amount=figs["gst_amount"],
            total_amount=figs["total_amount"],
            advance_percent=figs["advance_percent"],
            advance_amount=figs["advance_amount"],
            balance_amount=figs["balance_amount"],
            amount_due_now=figs["balance_amount"],
            dispatched_at=now_utc,
        )
        db.add(tax_inv)
        db.commit()
        db.refresh(tax_inv)
        return tax_inv

    db.commit()
    db.refresh(existing_tax)
    return existing_tax


def cancel_order_and_release(db: Session, order_id: int) -> dict[str, Any]:
    """Cancel order, release reservations & machine bookings, flag sent POs as cancellation_needed."""
    order = _load_order(db, order_id)

    if order.status in {OrderStatus.SHIPPED.value, OrderStatus.DELIVERED.value}:
        raise FulfillmentConflictError(
            f"Order {order.order_number} is already '{order.status}' and cannot be cancelled."
        )

    now_utc = datetime.now(timezone.utc)
    order.status = OrderStatus.CANCELLED.value

    # Release active inventory reservations
    released_count = 0
    for res in order.inventory_reservations:
        if res.status == "active":
            inv = db.get(Inventory, res.inventory_id)
            if inv is not None:
                inv.quantity_reserved = max(Decimal("0"), inv.quantity_reserved - res.quantity).quantize(
                    QTY_QUANT
                )
            res.status = "released"
            res.released_at = now_utc
            released_count += 1

    # Delete machine bookings for this order
    bookings_removed = 0
    for bk in list(order.machine_bookings):
        db.delete(bk)
        bookings_removed += 1

    if order.production_request is not None and order.production_request.status != "cancelled":
        order.production_request.status = "cancelled"
        order.production_request.cancelled_at = now_utc

    # Rule 4: Flag already-sent/simulated/received POs as 'cancellation_needed' instead of silently cancelling!
    flagged_pos: list[str] = []
    for po in order.purchase_orders:
        if po.status in {"draft", "send_failed"}:
            po.status = "cancelled"
        elif po.status in {"sent", "simulated", "received"}:
            po.status = "cancellation_needed"
            po.notes = "Order cancelled after PO was already sent/received — manual supplier cancellation needed."
            flagged_pos.append(po.po_number)

    for inv in order.invoices:
        if inv.status in {"draft", "send_failed"}:
            inv.status = "cancelled"

    db.commit()
    summary = get_order_fulfillment_summary(db, order.id)
    summary["released_reservations"] = released_count
    summary["removed_bookings"] = bookings_removed
    summary["flagged_pos"] = flagged_pos
    return summary


def render_po_pdf_bytes(db: Session, po_id: int, settings: Settings | None = None) -> tuple[PurchaseOrder, bytes]:
    cfg = settings or get_settings()
    po = db.scalars(
        select(PurchaseOrder)
        .options(joinedload(PurchaseOrder.supplier), joinedload(PurchaseOrder.order))
        .where(PurchaseOrder.id == po_id)
    ).unique().one_or_none()
    if po is None:
        raise LookupError(f"Purchase order {po_id} not found.")

    pdf_bytes = generate_purchase_order_pdf_bytes(
        po_number=po.po_number,
        order_number=po.order.order_number,
        po_date=po.created_at.date(),
        expected_arrival_date=po.expected_arrival_date,
        payment_terms=po.payment_terms,
        supplier_name=po.supplier.name,
        supplier_email=po.supplier.email,
        supplier_city=po.supplier.city,
        items=po.items_json,
        total_amount=po.total_amount,
        settings=cfg,
    )
    return po, pdf_bytes


def render_invoice_pdf_bytes(db: Session, invoice_id: int, settings: Settings | None = None) -> tuple[Invoice, bytes]:
    cfg = settings or get_settings()
    inv = db.scalars(
        select(Invoice)
        .options(joinedload(Invoice.order).joinedload(Order.customer))
        .where(Invoice.id == invoice_id)
    ).unique().one_or_none()
    if inv is None:
        raise LookupError(f"Invoice {invoice_id} not found.")

    pdf_bytes = generate_invoice_pdf_bytes(
        invoice_number=inv.invoice_number,
        invoice_type=inv.invoice_type,
        order_number=inv.order.order_number,
        invoice_date=inv.created_at.date(),
        customer_name=inv.order.customer.name,
        customer_email=inv.order.customer.email,
        delivery_city=inv.order.delivery_city or inv.order.customer.city,
        hsn_code=inv.hsn_code,
        items=inv.items_json,
        subtotal=inv.subtotal,
        gst_rate=inv.gst_rate,
        gst_amount=inv.gst_amount,
        total_amount=inv.total_amount,
        advance_percent=inv.advance_percent,
        advance_amount=inv.advance_amount,
        balance_amount=inv.balance_amount,
        amount_due_now=inv.amount_due_now,
        dispatched_date=inv.dispatched_at.date() if inv.dispatched_at else None,
        settings=cfg,
    )
    return inv, pdf_bytes


def approve_and_send_po(
    db: Session,
    po_id: int,
    settings: Settings | None = None,
    reply_fn: Callable = send_threaded_reply,
) -> PurchaseOrder:
    cfg = settings or get_settings()
    now_utc = datetime.now(timezone.utc)

    lock = db.execute(
        update(PurchaseOrder)
        .where(PurchaseOrder.id == po_id, PurchaseOrder.status.in_(("draft", "send_failed")))
        .values(status="sending", approved_at=now_utc, send_error=None)
    )
    db.commit()
    if lock.rowcount != 1:
        existing = db.get(PurchaseOrder, po_id)
        if existing is None:
            raise LookupError(f"Purchase order {po_id} not found.")
        raise FulfillmentConflictError(f"PO {existing.po_number} cannot be approved in status '{existing.status}'.")

    po, pdf_bytes = render_po_pdf_bytes(db, po_id, settings=cfg)
    plain_body, html_body = render_purchase_order_email(
        settings=cfg,
        supplier_name=po.supplier.name,
        po_number=po.po_number,
        order_number=po.order.order_number,
        expected_arrival_date=po.expected_arrival_date.isoformat() if po.expected_arrival_date else None,
        payment_terms=po.payment_terms,
        items=po.items_json,
        total_amount=po.total_amount,
    )
    outgoing_msg_id = make_msgid(domain="box-fulfillment.local")

    if reply_fn is send_threaded_reply and is_example_address(po.supplier.email):
        po.status = "simulated"
        po.sent_at = now_utc
        po.sent_message_id = outgoing_msg_id
        po.notes = "Demo .example supplier address — recorded as simulated (not emailed)."
        db.commit()
        db.refresh(po)
        return po

    try:
        reply_fn(
            cfg,
            po.supplier.email,
            f"Purchase Order {po.po_number} ({po.order.order_number})",
            plain_body,
            None,
            None,
            attachments=[(f"{po.po_number}.pdf", pdf_bytes, "application", "pdf")],
            message_id_override=outgoing_msg_id,
            html_body=html_body,
        )
    except Exception as exc:
        po.status = "send_failed"
        po.send_error = sanitize_error(exc, cfg)
        db.commit()
        db.refresh(po)
        return po

    po.status = "sent"
    po.sent_at = now_utc
    po.sent_message_id = outgoing_msg_id
    po.send_error = None
    db.commit()
    db.refresh(po)
    return po


def approve_and_send_invoice(
    db: Session,
    invoice_id: int,
    settings: Settings | None = None,
    reply_fn: Callable = send_threaded_reply,
) -> Invoice:
    """Approve & email either a proforma invoice or a tax invoice (atomic double-send lock)."""
    cfg = settings or get_settings()
    now_utc = datetime.now(timezone.utc)

    lock = db.execute(
        update(Invoice)
        .where(
            Invoice.id == invoice_id,
            Invoice.status.in_(("draft", "issued", "send_failed")),
        )
        .values(status="sending", approved_at=now_utc, send_error=None)
    )
    db.commit()
    if lock.rowcount != 1:
        existing = db.get(Invoice, invoice_id)
        if existing is None:
            raise LookupError(f"Invoice {invoice_id} not found.")
        raise FulfillmentConflictError(
            f"Invoice {existing.invoice_number} cannot be approved in status '{existing.status}'."
        )

    inv, pdf_bytes = render_invoice_pdf_bytes(db, invoice_id, settings=cfg)
    plain_body, html_body = render_invoice_email(
        settings=cfg,
        customer_name=inv.order.customer.name,
        invoice_number=inv.invoice_number,
        invoice_type=inv.invoice_type,
        order_number=inv.order.order_number,
        hsn_code=inv.hsn_code,
        subtotal=inv.subtotal,
        gst_rate=inv.gst_rate,
        gst_amount=inv.gst_amount,
        total_amount=inv.total_amount,
        advance_percent=inv.advance_percent,
        advance_amount=inv.advance_amount,
        balance_amount=inv.balance_amount,
        amount_due_now=inv.amount_due_now,
    )
    outgoing_msg_id = make_msgid(domain="box-fulfillment.local")
    email_subject = (
        f"Dispatched — Tax Invoice {inv.invoice_number} ({inv.order.order_number})"
        if inv.invoice_type == "tax"
        else f"Proforma Invoice {inv.invoice_number} ({inv.order.order_number})"
    )

    if reply_fn is send_threaded_reply and is_example_address(inv.order.customer.email):
        inv.status = "simulated"
        inv.sent_at = now_utc
        inv.sent_message_id = outgoing_msg_id
        db.commit()
        db.refresh(inv)
        return inv

    try:
        reply_fn(
            cfg,
            inv.order.customer.email,
            email_subject,
            plain_body,
            None,
            None,
            attachments=[(f"{inv.invoice_number}.pdf", pdf_bytes, "application", "pdf")],
            message_id_override=outgoing_msg_id,
            html_body=html_body,
        )
    except Exception as exc:
        inv.status = "send_failed"
        inv.send_error = sanitize_error(exc, cfg)
        db.commit()
        db.refresh(inv)
        return inv

    inv.status = "sent"
    inv.sent_at = now_utc
    inv.sent_message_id = outgoing_msg_id
    inv.send_error = None
    db.commit()
    db.refresh(inv)
    return inv


def approve_and_send_proforma(
    db: Session,
    invoice_id: int,
    settings: Settings | None = None,
    reply_fn: Callable = send_threaded_reply,
) -> Invoice:
    return approve_and_send_invoice(db, invoice_id, settings=settings, reply_fn=reply_fn)


def get_order_fulfillment_summary(db: Session, order_id: int) -> dict[str, Any]:
    order = db.scalars(
        select(Order)
        .options(
            selectinload(Order.inventory_reservations).joinedload(InventoryReservation.inventory),
            selectinload(Order.production_request),
            selectinload(Order.purchase_orders).joinedload(PurchaseOrder.supplier),
            selectinload(Order.invoices),
            selectinload(Order.machine_bookings),
        )
        .where(Order.id == order_id)
    ).unique().one_or_none()
    if order is None:
        raise LookupError(f"Order {order_id} not found.")

    prod_by_id = {p.id: (p.sku, p.name) for p in db.scalars(select(Product)).all()}
    rm_by_id = {rm.id: (rm.code, rm.name) for rm in db.scalars(select(RawMaterial)).all()}

    reservations = [
        {
            "id": r.id,
            "item_type": r.item_type,
            "code": (prod_by_id.get(r.product_id) or (None, None))[0] if r.item_type == "product" else (rm_by_id.get(r.raw_material_id) or (None, None))[0],
            "name": (prod_by_id.get(r.product_id) or (None, None))[1] if r.item_type == "product" else (rm_by_id.get(r.raw_material_id) or (None, None))[1],
            "quantity": f"{r.quantity:.4f}",
            "status": r.status,
            "created_at": r.created_at,
            "released_at": r.released_at,
            "consumed_at": r.consumed_at,
        }
        for r in order.inventory_reservations
    ]

    pr = order.production_request
    pr_data = (
        {
            "id": pr.id,
            "pr_number": pr.pr_number,
            "status": pr.status,
            "items_json": pr.items_json,
            "timeline_json": pr.timeline_json,
            "start_date": pr.start_date,
            "completion_date": pr.completion_date,
            "expected_delivery_date": pr.expected_delivery_date,
            "delivery_warning": pr.delivery_warning,
            "notes": pr.notes,
            "created_at": pr.created_at,
            "cancelled_at": pr.cancelled_at,
        }
        if pr
        else None
    )

    pos = [
        {
            "id": po.id,
            "po_number": po.po_number,
            "order_id": po.order_id,
            "supplier_id": po.supplier_id,
            "supplier_name": po.supplier.name,
            "supplier_email": po.supplier.email,
            "status": po.status,
            "items_json": po.items_json,
            "subtotal": po.subtotal,
            "total_amount": po.total_amount,
            "expected_arrival_date": po.expected_arrival_date,
            "payment_terms": po.payment_terms,
            "sent_at": po.sent_at,
            "received_at": po.received_at,
            "send_error": po.send_error,
            "notes": po.notes,
            "created_at": po.created_at,
        }
        for po in order.purchase_orders
    ]

    invoices = [
        {
            "id": inv.id,
            "invoice_number": inv.invoice_number,
            "order_id": inv.order_id,
            "quotation_id": inv.quotation_id,
            "invoice_type": inv.invoice_type,
            "status": inv.status,
            "hsn_code": inv.hsn_code,
            "items_json": inv.items_json,
            "subtotal": inv.subtotal,
            "gst_rate": inv.gst_rate,
            "gst_amount": inv.gst_amount,
            "total_amount": inv.total_amount,
            "advance_percent": inv.advance_percent,
            "advance_amount": inv.advance_amount,
            "balance_amount": inv.balance_amount,
            "amount_due_now": inv.amount_due_now,
            "dispatched_at": inv.dispatched_at,
            "sent_at": inv.sent_at,
            "send_error": inv.send_error,
            "created_at": inv.created_at,
        }
        for inv in order.invoices
    ]

    return {
        "order_id": order.id,
        "order_number": order.order_number,
        "order_status": order.status,
        "machine_bookings_count": len(order.machine_bookings),
        "reservations": reservations,
        "production_request": pr_data,
        "purchase_orders": pos,
        "invoices": invoices,
    }
