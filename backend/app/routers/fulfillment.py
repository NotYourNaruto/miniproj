from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.database import get_db
from app.services.fulfillment import (
    FulfillmentConflictError,
    approve_and_send_invoice,
    approve_and_send_po,
    cancel_order_and_release,
    dispatch_order_and_create_tax_invoice,
    execute_order_fulfillment,
    get_order_fulfillment_summary,
    receive_po_and_recheck,
    render_invoice_pdf_bytes,
    render_po_pdf_bytes,
)

router = APIRouter(tags=["fulfillment"])

NO_CACHE_HEADERS = {
    "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
    "Pragma": "no-cache",
    "Expires": "0",
}


def _serialize_dates(obj):
    if isinstance(obj, dict):
        return {k: _serialize_dates(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_serialize_dates(v) for v in obj]
    if hasattr(obj, "isoformat"):
        iso = obj.isoformat()
        if "+" in iso and iso.endswith("+00:00"):
            return iso.replace("+00:00", "Z")
        if "T" in iso and not iso.endswith("Z") and "+" not in iso[10:]:
            return f"{iso}Z"
        return iso
    if obj.__class__.__name__ == "Decimal":
        return f"{obj:.2f}"
    return obj


@router.get("/api/orders/{order_id}/fulfillment")
def get_fulfillment(order_id: int, db: Session = Depends(get_db)):
    try:
        return _serialize_dates(get_order_fulfillment_summary(db, order_id))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/api/orders/{order_id}/fulfillment/run")
def run_fulfillment(order_id: int, db: Session = Depends(get_db)):
    try:
        return _serialize_dates(execute_order_fulfillment(db, order_id))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except FulfillmentConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/api/orders/{order_id}/dispatch")
def dispatch_order(order_id: int, db: Session = Depends(get_db)):
    try:
        tax_inv = dispatch_order_and_create_tax_invoice(db, order_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except FulfillmentConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _serialize_dates(
        {
            "invoice_id": tax_inv.id,
            "invoice_number": tax_inv.invoice_number,
            "fulfillment": get_order_fulfillment_summary(db, order_id),
        }
    )


@router.post("/api/orders/{order_id}/cancel")
def cancel_order(order_id: int, db: Session = Depends(get_db)):
    try:
        return _serialize_dates(cancel_order_and_release(db, order_id))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except FulfillmentConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/api/purchase-orders/{po_id}/pdf")
def preview_po_pdf(po_id: int, db: Session = Depends(get_db)) -> Response:
    try:
        po, pdf_bytes = render_po_pdf_bytes(db, po_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    headers = dict(NO_CACHE_HEADERS)
    headers["Content-Disposition"] = f'inline; filename="{po.po_number}.pdf"'
    return Response(content=pdf_bytes, media_type="application/pdf", headers=headers)


@router.post("/api/purchase-orders/{po_id}/approve")
def approve_po(po_id: int, db: Session = Depends(get_db)):
    try:
        po = approve_and_send_po(db, po_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except FulfillmentConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _serialize_dates(get_order_fulfillment_summary(db, po.order_id))


@router.post("/api/purchase-orders/{po_id}/receive")
def receive_po_material(po_id: int, db: Session = Depends(get_db)):
    try:
        po, post = receive_po_and_recheck(db, po_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except FulfillmentConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    summary = get_order_fulfillment_summary(db, po.order_id)
    summary["reserved_allocations"] = post["reserved_allocations"]
    summary["rechecked_orders"] = post["rechecked_orders"]
    summary["updated_pos"] = post["updated_pos"]
    summary["warnings"] = post["warnings"]
    return _serialize_dates(summary)


@router.get("/api/invoices/{invoice_id}/pdf")
def preview_invoice_pdf(invoice_id: int, db: Session = Depends(get_db)) -> Response:
    try:
        inv, pdf_bytes = render_invoice_pdf_bytes(db, invoice_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    headers = dict(NO_CACHE_HEADERS)
    headers["Content-Disposition"] = f'inline; filename="{inv.invoice_number}.pdf"'
    return Response(content=pdf_bytes, media_type="application/pdf", headers=headers)


@router.post("/api/invoices/{invoice_id}/approve")
def approve_invoice(invoice_id: int, db: Session = Depends(get_db)):
    try:
        inv = approve_and_send_invoice(db, invoice_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except FulfillmentConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _serialize_dates(get_order_fulfillment_summary(db, inv.order_id))
