from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload, selectinload

from app.config import Settings, get_settings
from app.models import (
    CustomerDelayNotification,
    DisruptionSimulation,
    Invoice,
    Order,
    OrderMessage,
    OrderStatus,
    PurchaseOrder,
    Quotation,
    StockMovement,
    Supplier,
)
from app.services.feasibility import get_today_ist
from app.services.inventory import get_inventory_summary

CLOSED_ORDER_STATUSES = {
    OrderStatus.SHIPPED.value,
    OrderStatus.DELIVERED.value,
    OrderStatus.REJECTED.value,
    OrderStatus.CANCELLED.value,
}


def _target_delivery_date(order: Order) -> date | None:
    accepted_or_sent = next(
        (q for q in order.quotations if q.status in {"accepted", "sent"}),
        None,
    )
    if accepted_or_sent is not None and accepted_or_sent.quoted_delivery_date is not None:
        return accepted_or_sent.quoted_delivery_date
    return order.due_date


def _expected_delivery_date(order: Order) -> date | None:
    pr = order.production_request
    if pr is not None and pr.status != "cancelled" and pr.expected_delivery_date is not None:
        return pr.expected_delivery_date
    latest_check = order.feasibility_checks[0] if order.feasibility_checks else None
    latest_rec = order.supplier_recommendations[0] if order.supplier_recommendations else None
    if latest_check is not None:
        if latest_check.result == "MATERIAL_SHORTAGE" and latest_rec is not None:
            if latest_rec.status == "OVERRIDDEN" and latest_rec.new_expected_delivery_date:
                return latest_rec.new_expected_delivery_date
            if latest_rec.new_expected_delivery_date:
                return latest_rec.new_expected_delivery_date
            if latest_rec.earliest_possible_delivery_date:
                return latest_rec.earliest_possible_delivery_date
        raw = (latest_check.details_json or {}).get("expected_delivery_date")
        if raw:
            return date.fromisoformat(raw)
    return None


def _min_supplier_reliability(db: Session, order: Order) -> tuple[Decimal | None, str | None]:
    sup_scores: list[tuple[Decimal, str]] = []
    for po in order.purchase_orders:
        if po.status in {"cancelled", "received"}:
            continue
        sup = po.supplier or db.get(Supplier, po.supplier_id)
        if sup is not None:
            sup_scores.append((sup.reliability_score, sup.name))

    if not sup_scores and order.supplier_recommendations:
        rec = order.supplier_recommendations[0]
        for mat in (rec.details_json or {}).get("materials") or []:
            selected = next((o for o in mat.get("options") or [] if o.get("is_selected")), None)
            if selected is not None and selected.get("reliability_score") is not None:
                sup_scores.append(
                    (
                        Decimal(str(selected["reliability_score"])),
                        str(selected.get("supplier_name") or "Supplier"),
                    )
                )

    if not sup_scores:
        return None, None
    sup_scores.sort(key=lambda pair: (pair[0], pair[1]))
    return sup_scores[0]


def compute_order_risk(
    db: Session,
    order: Order,
    *,
    today: date | None = None,
    settings: Settings | None = None,
    pending_simulations: list[DisruptionSimulation] | None = None,
) -> dict[str, Any]:
    """Deterministic risk level (Low | Medium | High) with clear one-line explanation."""
    cfg = settings or get_settings()
    ref_today = today or get_today_ist(cfg.timezone)

    if order.status in CLOSED_ORDER_STATUSES:
        return {
            "level": "Low",
            "reasons": [],
            "summary": f"Order is {order.status.replace('_', ' ')}.",
            "buffer_days": None,
            "target_date": None,
            "expected_delivery_date": None,
            "min_supplier_reliability": None,
            "has_material_shortage": False,
            "has_pending_simulation": False,
        }

    latest_check = order.feasibility_checks[0] if order.feasibility_checks else None
    latest_rec = order.supplier_recommendations[0] if order.supplier_recommendations else None
    target_date = _target_delivery_date(order)
    expected_date = _expected_delivery_date(order)

    if target_date is not None and expected_date is not None:
        buffer_days: int | None = (target_date - expected_date).days
    elif target_date is not None:
        buffer_days = (target_date - ref_today).days
    else:
        buffer_days = None

    has_material_shortage = bool(
        latest_check is not None
        and (
            latest_check.result == "MATERIAL_SHORTAGE"
            or "MATERIAL_SHORTAGE" in (latest_check.reasons or [])
        )
    )
    has_capacity_shortage = bool(
        latest_check is not None
        and (
            latest_check.result == "CAPACITY_SHORTAGE"
            or "CAPACITY_SHORTAGE" in (latest_check.reasons or [])
        )
    )
    min_rel, weakest_sup = _min_supplier_reliability(db, order)

    if pending_simulations is None:
        pending_sims = db.scalars(
            select(DisruptionSimulation).where(
                DisruptionSimulation.order_id == order.id,
                DisruptionSimulation.status == "preview",
            )
        ).all()
    else:
        pending_sims = pending_simulations

    level = "Low"
    reasons: list[str] = []

    def _bump(new_level: str, reason: str) -> None:
        nonlocal level
        rank = {"Low": 0, "Medium": 1, "High": 2}
        if rank[new_level] > rank[level]:
            level = new_level
        reasons.append(reason)

    # High risk checks
    if target_date is not None and target_date < ref_today:
        _bump("High", f"Past target delivery date ({target_date.isoformat()}).")
    elif expected_date is not None and target_date is not None and expected_date > target_date:
        late_by = (expected_date - target_date).days
        _bump(
            "High",
            f"Expected delivery {expected_date.isoformat()} misses target {target_date.isoformat()} by {late_by} day(s).",
        )

    if latest_rec is not None and latest_rec.status == "NO_SUPPLIER_IN_TIME":
        _bump("High", "No supplier can deliver short material in time.")

    if has_capacity_shortage and (expected_date is None or (latest_check and latest_check.details_json.get("machine_issues"))):
        _bump("High", "Production capacity or machine availability issue.")

    cancel_needed_pos = [po.po_number for po in order.purchase_orders if po.status == "cancellation_needed"]
    if cancel_needed_pos:
        _bump("High", f"PO {', '.join(cancel_needed_pos)} marked cancellation needed.")

    if buffer_days == 0 and (has_material_shortage or has_capacity_shortage):
        _bump("High", "Zero days of buffer with active shortage.")

    # Pending simulated delay (unapplied) -> ALWAYS mark order at risk!
    if pending_sims:
        sim = pending_sims[0]
        new_del_raw = (sim.new_plan_json or {}).get("expected_delivery_date")
        new_del_dt = date.fromisoformat(new_del_raw) if new_del_raw else None
        sim_misses = bool(new_del_dt and target_date and new_del_dt > target_date)
        sim_level = "High" if sim_misses else "Medium"
        po_num = sim.purchase_order.po_number if sim.purchase_order else f"PO#{sim.po_id}"
        _bump(
            sim_level,
            f"Pending simulated delay (+{sim.extra_delay_days}d on {po_num}) — review plan before applying.",
        )

    # Medium risk checks
    if buffer_days is not None and 0 <= buffer_days <= cfg.risk_medium_buffer_days:
        _bump("Medium", f"Tight delivery buffer: only {buffer_days} day(s) before target date.")

    if has_material_shortage:
        _bump("Medium", "Active raw material shortage.")

    if min_rel is not None and min_rel < cfg.risk_low_reliability_threshold:
        _bump(
            "Medium",
            f"Low supplier reliability ({min_rel:.2f}/5 from {weakest_sup}).",
        )

    if not reasons:
        if buffer_days is not None:
            summary = f"On track with {buffer_days} day(s) buffer before {target_date.isoformat()}."
        else:
            summary = "No delivery or supplier risks detected."
    else:
        summary = reasons[0]

    return {
        "level": level,
        "reasons": reasons,
        "summary": summary,
        "buffer_days": buffer_days,
        "target_date": target_date.isoformat() if target_date else None,
        "expected_delivery_date": expected_date.isoformat() if expected_date else None,
        "min_supplier_reliability": f"{min_rel:.2f}" if min_rel is not None else None,
        "has_material_shortage": has_material_shortage,
        "has_pending_simulation": bool(pending_sims),
    }


def _load_orders_with_context(db: Session) -> list[Order]:
    return db.scalars(
        select(Order)
        .options(
            joinedload(Order.customer),
            selectinload(Order.feasibility_checks),
            selectinload(Order.supplier_recommendations),
            selectinload(Order.quotations),
            selectinload(Order.production_request),
            selectinload(Order.purchase_orders).joinedload(PurchaseOrder.supplier),
            selectinload(Order.invoices),
        )
        .order_by(Order.created_at.desc(), Order.id.desc())
    ).unique().all()


def get_dashboard_data(
    db: Session,
    *,
    settings: Settings | None = None,
    reference_date: date | None = None,
) -> dict[str, Any]:
    cfg = settings or get_settings()
    today = reference_date or get_today_ist(cfg.timezone)

    orders = _load_orders_with_context(db)
    open_orders = [o for o in orders if o.status not in CLOSED_ORDER_STATUSES]

    all_preview_sims = db.scalars(
        select(DisruptionSimulation)
        .options(joinedload(DisruptionSimulation.order), joinedload(DisruptionSimulation.purchase_order))
        .where(DisruptionSimulation.status == "preview")
        .order_by(DisruptionSimulation.created_at.desc(), DisruptionSimulation.id.desc())
    ).unique().all()
    sims_by_order: dict[int, list[DisruptionSimulation]] = {}
    for sim in all_preview_sims:
        sims_by_order.setdefault(sim.order_id, []).append(sim)

    risk_by_order: dict[int, dict[str, Any]] = {}
    orders_at_risk: list[dict[str, Any]] = []
    for ord_obj in open_orders:
        risk = compute_order_risk(
            db,
            ord_obj,
            today=today,
            settings=cfg,
            pending_simulations=sims_by_order.get(ord_obj.id, []),
        )
        risk_by_order[ord_obj.id] = risk
        if risk["level"] in {"High", "Medium"}:
            orders_at_risk.append(
                {
                    "order_id": ord_obj.id,
                    "order_number": ord_obj.order_number,
                    "customer_name": ord_obj.customer.name if ord_obj.customer else "Unknown",
                    "order_status": ord_obj.status,
                    "risk_level": risk["level"],
                    "reason": risk["summary"],
                    "reasons": risk["reasons"],
                    "buffer_days": risk["buffer_days"],
                    "target_date": risk["target_date"],
                    "expected_delivery_date": risk["expected_delivery_date"],
                    "has_pending_simulation": risk["has_pending_simulation"],
                    "link": f"/orders?order={ord_obj.id}",
                }
            )
    risk_rank = {"High": 0, "Medium": 1, "Low": 2}
    orders_at_risk.sort(key=lambda r: (risk_rank.get(r["risk_level"], 3), r["buffer_days"] if r["buffer_days"] is not None else 9999))

    # Needs your action items
    needs_action: list[dict[str, Any]] = []

    # 1. Pending delay simulations (alert!)
    for sim in all_preview_sims:
        ord_num = sim.order.order_number if sim.order else f"Order#{sim.order_id}"
        po_num = sim.purchase_order.po_number if sim.purchase_order else f"PO#{sim.po_id}"
        needs_action.append(
            {
                "kind": "simulation_preview",
                "severity": "high",
                "title": f"Review simulated delay on {po_num} ({ord_num})",
                "detail": f"+{sim.extra_delay_days} day(s) delay simulated — {sim.recommendation_text}",
                "action_label": "Review plan",
                "link": f"/orders?order={sim.order_id}",
                "created_at": sim.created_at,
            }
        )

    # 2. Quotations awaiting approval / failed send
    pending_qtns = db.scalars(
        select(Quotation)
        .options(joinedload(Quotation.order))
        .where(Quotation.status.in_(("draft", "send_failed", "needs_human_review")))
        .order_by(Quotation.created_at.desc())
    ).unique().all()
    for q in pending_qtns:
        ord_num = q.order.order_number if q.order else ""
        needs_action.append(
            {
                "kind": "quotation",
                "severity": "medium" if q.status == "draft" else "high",
                "title": f"Quotation {q.quotation_number} ({ord_num}) — {q.status.replace('_', ' ')}",
                "detail": f"Total INR {q.total_amount:.2f}",
                "action_label": "Review & Approve",
                "link": f"/orders?order={q.order_id}",
                "created_at": q.created_at,
            }
        )

    # 3. POs awaiting approval / failed / cancellation needed
    pending_pos = db.scalars(
        select(PurchaseOrder)
        .options(joinedload(PurchaseOrder.order), joinedload(PurchaseOrder.supplier))
        .where(PurchaseOrder.status.in_(("draft", "send_failed", "cancellation_needed")))
        .order_by(PurchaseOrder.created_at.desc())
    ).unique().all()
    for po in pending_pos:
        ord_num = po.order.order_number if po.order else ""
        sup_name = po.supplier.name if po.supplier else ""
        needs_action.append(
            {
                "kind": "purchase_order",
                "severity": "high" if po.status in {"send_failed", "cancellation_needed"} else "medium",
                "title": f"PO {po.po_number} ({ord_num}) — {po.status.replace('_', ' ')}",
                "detail": f"{sup_name} • INR {po.total_amount:.2f}",
                "action_label": "Open PO",
                "link": f"/orders?order={po.order_id}",
                "created_at": po.created_at,
            }
        )

    # 4. Invoices awaiting send / failed
    pending_invs = db.scalars(
        select(Invoice)
        .options(joinedload(Invoice.order))
        .where(Invoice.status.in_(("draft", "issued", "send_failed")))
        .order_by(Invoice.created_at.desc())
    ).unique().all()
    for inv in pending_invs:
        ord_num = inv.order.order_number if inv.order else ""
        needs_action.append(
            {
                "kind": "invoice",
                "severity": "high" if inv.status == "send_failed" else "medium",
                "title": f"{inv.invoice_type.title()} Invoice {inv.invoice_number} ({ord_num}) — {inv.status.replace('_', ' ')}",
                "detail": f"Due now INR {inv.amount_due_now:.2f}",
                "action_label": "Approve & Send",
                "link": f"/orders?order={inv.order_id}",
                "created_at": inv.created_at,
            }
        )

    # 5. Customer delay notification mails awaiting approval
    pending_delays = db.scalars(
        select(CustomerDelayNotification)
        .options(joinedload(CustomerDelayNotification.order))
        .where(CustomerDelayNotification.status.in_(("draft", "send_failed")))
        .order_by(CustomerDelayNotification.created_at.desc())
    ).unique().all()
    for dn in pending_delays:
        ord_num = dn.order.order_number if dn.order else ""
        needs_action.append(
            {
                "kind": "delay_notification",
                "severity": "high",
                "title": f"Delay email pending for {ord_num} (+{dn.delay_days}d)",
                "detail": f"To: {dn.recipient_email} • Revised: {dn.revised_delivery_date or 'TBD'}",
                "action_label": "Approve & Send",
                "link": f"/orders?order={dn.order_id}",
                "created_at": dn.created_at,
            }
        )

    # 6. Human review / escalated / failed inbox messages
    review_msgs = db.scalars(
        select(OrderMessage)
        .where(
            OrderMessage.status.in_(
                ("needs_human_review", "escalated", "extraction_failed", "reply_failed")
            )
        )
        .order_by(OrderMessage.created_at.desc())
        .limit(20)
    ).all()
    for msg in review_msgs:
        needs_action.append(
            {
                "kind": "inbox_review",
                "severity": "high",
                "title": f"Inbox: {msg.subject or '(No Subject)'}",
                "detail": f"From {msg.sender_email or 'unknown'} • {msg.status.replace('_', ' ')}",
                "action_label": "Review mail",
                "link": f"/inbox?status={msg.status}",
                "created_at": msg.created_at,
            }
        )

    inv_summary = get_inventory_summary(db)

    cards = {
        "new_orders": sum(1 for o in orders if o.status == OrderStatus.RECEIVED.value),
        "pending_approvals": len(pending_qtns) + len(pending_pos) + len(pending_invs) + len(pending_delays),
        "in_production": sum(1 for o in orders if o.status == OrderStatus.IN_PRODUCTION.value),
        "at_risk": len(orders_at_risk),
        "at_risk_high": sum(1 for r in orders_at_risk if r["risk_level"] == "High"),
        "at_risk_medium": sum(1 for r in orders_at_risk if r["risk_level"] == "Medium"),
        "low_stock": inv_summary["low_stock_count"],
        "out_of_stock": inv_summary["out_of_stock_count"],
    }

    # Recent activity feed (merged & sorted newest first)
    activity: list[dict[str, Any]] = []
    for msg in db.scalars(select(OrderMessage).order_by(OrderMessage.created_at.desc()).limit(6)).all():
        activity.append(
            {
                "kind": "message",
                "title": f"Email {msg.status.replace('_', ' ')}: {msg.subject or '(No Subject)'}",
                "detail": msg.sender_email or msg.channel,
                "link": "/inbox",
                "timestamp": msg.received_at or msg.created_at,
            }
        )
    for ord_obj in orders[:6]:
        activity.append(
            {
                "kind": "order",
                "title": f"Order {ord_obj.order_number} ({ord_obj.status.replace('_', ' ')})",
                "detail": f"{ord_obj.customer.name if ord_obj.customer else ''} • INR {ord_obj.total_amount:.2f}",
                "link": f"/orders?order={ord_obj.id}",
                "timestamp": ord_obj.created_at,
            }
        )
    for mv in db.scalars(
        select(StockMovement)
        .options(joinedload(StockMovement.raw_material), joinedload(StockMovement.product))
        .order_by(StockMovement.created_at.desc())
        .limit(6)
    ).unique().all():
        name = mv.raw_material.name if mv.raw_material else (mv.product.name if mv.product else f"Item #{mv.inventory_id}")
        sign = "+" if mv.quantity_change > 0 else ""
        activity.append(
            {
                "kind": "stock",
                "title": f"Stock {mv.movement_type.replace('_', ' ')}: {name} ({sign}{mv.quantity_change:.2f})",
                "detail": mv.reason,
                "link": "/inventory",
                "timestamp": mv.created_at,
            }
        )
    for sim in db.scalars(
        select(DisruptionSimulation)
        .options(joinedload(DisruptionSimulation.order), joinedload(DisruptionSimulation.purchase_order))
        .order_by(DisruptionSimulation.created_at.desc())
        .limit(6)
    ).unique().all():
        ord_num = sim.order.order_number if sim.order else ""
        po_num = sim.purchase_order.po_number if sim.purchase_order else ""
        activity.append(
            {
                "kind": "simulation",
                "title": f"Delay simulation ({sim.status}): {po_num} +{sim.extra_delay_days}d",
                "detail": ord_num,
                "link": f"/orders?order={sim.order_id}",
                "timestamp": sim.applied_at or sim.reset_at or sim.created_at,
            }
        )

    def _ts_key(item: dict[str, Any]) -> float:
        ts: datetime | None = item.get("timestamp")
        return ts.timestamp() if ts is not None else 0.0

    activity.sort(key=_ts_key, reverse=True)

    active_simulations = [
        {
            "id": sim.id,
            "order_id": sim.order_id,
            "order_number": sim.order.order_number if sim.order else "",
            "po_id": sim.po_id,
            "po_number": sim.purchase_order.po_number if sim.purchase_order else "",
            "extra_delay_days": sim.extra_delay_days,
            "recommendation_text": sim.recommendation_text,
            "old_delivery_date": (sim.old_plan_json or {}).get("expected_delivery_date"),
            "new_delivery_date": (sim.new_plan_json or {}).get("expected_delivery_date"),
            "cost_diff": (sim.new_plan_json or {}).get("cost_diff"),
            "link": f"/orders?order={sim.order_id}",
            "created_at": sim.created_at,
        }
        for sim in all_preview_sims
    ]

    return {
        "cards": cards,
        "active_simulations": active_simulations,
        "needs_action": needs_action,
        "orders_at_risk": orders_at_risk,
        "recent_activity": activity[:15],
    }
