from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload, selectinload

from app.database import get_db
from app.models import (
    Order,
    OrderFeasibilityCheck,
    OrderItem,
    OrderStatus,
    OrderSupplierRecommendation,
    Quotation,
)
from app.schemas import (
    CustomerSummary,
    FeasibilityCheckRead,
    OrderItemRead,
    OrderRead,
    QuotationRead,
    SupplierOverrideRequest,
    SupplierRecommendationRead,
)
from app.services.feasibility import run_feasibility_check
from app.services.supplier_selection import run_supplier_selection

router = APIRouter(prefix="/api/orders", tags=["orders"])


def _to_order_read(
    order: Order,
    latest_check: OrderFeasibilityCheck | None = None,
    latest_rec: OrderSupplierRecommendation | None = None,
) -> OrderRead:
    if latest_check is None and order.feasibility_checks:
        latest_check = order.feasibility_checks[0]
    if latest_rec is None and order.supplier_recommendations:
        latest_rec = order.supplier_recommendations[0]
    latest_qtn: Quotation | None = order.quotations[0] if order.quotations else None
    return OrderRead(
        id=order.id,
        order_number=order.order_number,
        customer=CustomerSummary.model_validate(order.customer),
        order_date=order.order_date,
        due_date=order.due_date,
        delivery_city=order.delivery_city,
        delivery_city_source=order.delivery_city_source,
        clarification_count=order.clarification_count,
        status=OrderStatus(order.status),
        priority=order.priority,
        total_amount=order.total_amount,
        notes=order.notes,
        created_at=order.created_at,
        items=[
            OrderItemRead(
                id=item.id,
                product_id=item.product_id,
                product_sku=item.product.sku,
                product_name=item.product.name,
                quantity=item.quantity,
                unit_price=item.unit_price,
                line_total=item.line_total,
            )
            for item in order.items
        ],
        feasibility=FeasibilityCheckRead.model_validate(latest_check) if latest_check else None,
        supplier_recommendation=(
            SupplierRecommendationRead.model_validate(latest_rec) if latest_rec else None
        ),
        quotation=QuotationRead.model_validate(latest_qtn) if latest_qtn else None,
    )


@router.get("", response_model=list[OrderRead])
def list_orders(
    status: OrderStatus | None = Query(default=None),
    customer_id: int | None = Query(default=None, ge=1),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
) -> list[OrderRead]:
    stmt = (
        select(Order)
        .options(
            joinedload(Order.customer),
            selectinload(Order.items).joinedload(OrderItem.product),
            selectinload(Order.feasibility_checks),
            selectinload(Order.supplier_recommendations),
            selectinload(Order.quotations),
        )
        .order_by(Order.order_date.desc(), Order.id.desc())
        .offset(offset)
        .limit(limit)
    )

    if status is not None:
        stmt = stmt.where(Order.status == status.value)
    if customer_id is not None:
        stmt = stmt.where(Order.customer_id == customer_id)

    orders = db.scalars(stmt).all()
    return [_to_order_read(order) for order in orders]


@router.get("/{order_id}", response_model=OrderRead)
def get_order(order_id: int, db: Session = Depends(get_db)) -> OrderRead:
    order = db.scalars(
        select(Order)
        .options(
            joinedload(Order.customer),
            selectinload(Order.items).joinedload(OrderItem.product),
            selectinload(Order.feasibility_checks),
            selectinload(Order.supplier_recommendations),
            selectinload(Order.quotations),
        )
        .where(Order.id == order_id)
    ).unique().one_or_none()
    if order is None:
        raise HTTPException(status_code=404, detail=f"Order {order_id} not found.")
    return _to_order_read(order)


@router.post("/{order_id}/feasibility/check", response_model=FeasibilityCheckRead)
def recheck_order_feasibility(order_id: int, db: Session = Depends(get_db)) -> FeasibilityCheckRead:
    try:
        check = run_feasibility_check(db, order_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return FeasibilityCheckRead.model_validate(check)


@router.post("/{order_id}/suppliers/override", response_model=SupplierRecommendationRead)
def override_order_suppliers(
    order_id: int,
    payload: SupplierOverrideRequest,
    db: Session = Depends(get_db),
) -> SupplierRecommendationRead:
    try:
        rec = run_supplier_selection(
            db=db,
            order_id=order_id,
            overrides=payload.overrides,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return SupplierRecommendationRead.model_validate(rec)
