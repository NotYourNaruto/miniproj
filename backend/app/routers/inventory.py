from __future__ import annotations

from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.database import get_db
from app.services.inventory import (
    add_stock,
    adjust_stock,
    get_inventory_summary,
    list_inventory_items,
    list_stock_movements,
    list_supplier_materials,
)

router = APIRouter(prefix="/api/inventory", tags=["inventory"])


class AddStockRequest(BaseModel):
    quantity: Decimal = Field(..., description="Positive quantity to add")
    reason: str = Field(..., min_length=1, max_length=500)
    reference: str | None = Field(default=None, max_length=100)


class AdjustStockRequest(BaseModel):
    new_on_hand: Decimal | None = Field(default=None)
    delta: Decimal | None = Field(default=None)
    reason: str = Field(..., min_length=1, max_length=500)
    reference: str | None = Field(default=None, max_length=100)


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
        return f"{obj:.4f}"
    return obj


@router.get("/summary")
def inventory_summary(db: Session = Depends(get_db)):
    return _serialize_payload(get_inventory_summary(db))


@router.get("")
def list_inventory(
    item_type: Literal["raw_material", "product"] | None = Query(default=None),
    db: Session = Depends(get_db),
):
    return _serialize_payload(list_inventory_items(db, item_type=item_type))


@router.get("/suppliers")
def list_suppliers(db: Session = Depends(get_db)):
    return _serialize_payload(list_supplier_materials(db))


@router.get("/movements")
def list_movements(
    limit: int = Query(default=100, ge=1, le=500),
    inventory_id: int | None = Query(default=None, ge=1),
    movement_type: Literal["manual_add", "manual_adjust", "po_received", "dispatch"] | None = Query(
        default=None
    ),
    db: Session = Depends(get_db),
):
    return _serialize_payload(
        list_stock_movements(
            db,
            limit=limit,
            inventory_id=inventory_id,
            movement_type=movement_type,
        )
    )


@router.post("/{inventory_id}/add")
def add_inventory_stock(
    inventory_id: int,
    payload: AddStockRequest,
    db: Session = Depends(get_db),
):
    try:
        res = add_stock(
            db,
            inventory_id=inventory_id,
            quantity=payload.quantity,
            reason=payload.reason,
            reference=payload.reference,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _serialize_payload(res)


@router.post("/{inventory_id}/adjust")
def adjust_inventory_stock(
    inventory_id: int,
    payload: AdjustStockRequest,
    db: Session = Depends(get_db),
):
    try:
        res = adjust_stock(
            db,
            inventory_id=inventory_id,
            new_on_hand=payload.new_on_hand,
            delta=payload.delta,
            reason=payload.reason,
            reference=payload.reference,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _serialize_payload(res)
