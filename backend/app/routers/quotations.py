from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Quotation
from app.schemas import QuotationRead
from app.services.quotations import (
    QuotationConflictError,
    approve_and_send_quotation,
    create_or_refresh_draft_quotation,
    reject_quotation,
    render_current_quotation_pdf_bytes,
)

router = APIRouter(tags=["quotations"])


@router.get("/api/orders/{order_id}/quotation", response_model=QuotationRead | None)
def get_order_quotation(order_id: int, db: Session = Depends(get_db)) -> QuotationRead | None:
    qtn = db.scalars(
        select(Quotation)
        .where(Quotation.order_id == order_id)
        .order_by(Quotation.id.desc())
    ).first()
    if qtn is None:
        return None
    return QuotationRead.model_validate(qtn)


@router.post("/api/orders/{order_id}/quotation/draft", response_model=QuotationRead)
def generate_draft_quotation(order_id: int, db: Session = Depends(get_db)) -> QuotationRead:
    try:
        qtn = create_or_refresh_draft_quotation(db, order_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except QuotationConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return QuotationRead.model_validate(qtn)


@router.get("/api/quotations/{quotation_id}/pdf")
def preview_quotation_pdf(quotation_id: int, db: Session = Depends(get_db)) -> Response:
    """Generate PDF directly from the current DB record with browser caching disabled."""
    try:
        qtn, pdf_bytes = render_current_quotation_pdf_bytes(db, quotation_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'inline; filename="{qtn.quotation_number}.pdf"',
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@router.post("/api/quotations/{quotation_id}/approve", response_model=QuotationRead)
def approve_quotation(quotation_id: int, db: Session = Depends(get_db)) -> QuotationRead:
    try:
        qtn = approve_and_send_quotation(db, quotation_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except QuotationConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return QuotationRead.model_validate(qtn)


@router.post("/api/quotations/{quotation_id}/reject", response_model=QuotationRead)
def reject_order_quotation(quotation_id: int, db: Session = Depends(get_db)) -> QuotationRead:
    try:
        qtn = reject_quotation(db, quotation_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except QuotationConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return QuotationRead.model_validate(qtn)
