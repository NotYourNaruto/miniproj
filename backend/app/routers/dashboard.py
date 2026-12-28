from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload, selectinload

from app.database import get_db
from app.models import Order, PurchaseOrder
from app.services.dashboard import compute_order_risk, get_dashboard_data
from app.services.disruption import (
    DisruptionConflictError,
    apply_simulation,
    approve_and_send_delay_notification,
    list_order_simulations,
    reset_simulation,
    simulate_po_delay,
)

router = APIRouter(tags=["dashboard"])


class SimulateDelayRequest(BaseModel):
    extra_delay_days: int = Field(..., ge=1, le=180)


def _serialize_payload(obj):
    if isinstance(obj, dict):
        return {k: _serialize_payload(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_serialize_payload(v) for v in obj]
    if hasattr(obj, "isoformat"):
        iso = obj.isoformat()
        if iso.endswith("+00:00"):
            return iso.replace("+00:00", "Z")
        if "T" in iso and not iso.endswith("Z") and "+" not in iso[10:]:
            return f"{iso}Z"
        return iso
    if obj.__class__.__name__ == "Decimal":
        return f"{obj:.2f}"
    return obj


@router.get("/api/dashboard")
def get_dashboard(db: Session = Depends(get_db)):
    return _serialize_payload(get_dashboard_data(db))


@router.get("/api/orders/{order_id}/risk")
def get_order_risk(order_id: int, db: Session = Depends(get_db)):
    order = db.scalars(
        select(Order)
        .options(
            joinedload(Order.customer),
            selectinload(Order.feasibility_checks),
            selectinload(Order.supplier_recommendations),
            selectinload(Order.quotations),
            selectinload(Order.production_request),
            selectinload(Order.purchase_orders).joinedload(PurchaseOrder.supplier),
        )
        .where(Order.id == order_id)
    ).unique().one_or_none()
    if order is None:
        raise HTTPException(status_code=404, detail=f"Order {order_id} not found.")
    return _serialize_payload(compute_order_risk(db, order))


@router.post("/api/purchase-orders/{po_id}/simulate-delay")
def simulate_delay(
    po_id: int,
    payload: SimulateDelayRequest,
    db: Session = Depends(get_db),
):
    try:
        return _serialize_payload(simulate_po_delay(db, po_id, payload.extra_delay_days))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except DisruptionConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/orders/{order_id}/simulations")
def get_order_simulations(order_id: int, db: Session = Depends(get_db)):
    return _serialize_payload(list_order_simulations(db, order_id))


@router.post("/api/simulations/{sim_id}/apply")
def apply_delay_simulation(sim_id: int, db: Session = Depends(get_db)):
    try:
        return _serialize_payload(apply_simulation(db, sim_id))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except DisruptionConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/api/simulations/{sim_id}/reset")
def reset_delay_simulation(sim_id: int, db: Session = Depends(get_db)):
    try:
        return _serialize_payload(reset_simulation(db, sim_id))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except DisruptionConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/api/delay-notifications/{notif_id}/approve")
def approve_delay_mail(notif_id: int, db: Session = Depends(get_db)):
    try:
        return _serialize_payload(approve_and_send_delay_notification(db, notif_id))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except DisruptionConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
