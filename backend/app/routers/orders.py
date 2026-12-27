from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload, selectinload

from app.database import get_db
from app.models import Order, OrderItem, OrderStatus
from app.schemas import CustomerSummary, OrderItemRead, OrderRead

router = APIRouter(prefix="/api/orders", tags=["orders"])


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

    return [
        OrderRead(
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
        )
        for order in orders
    ]
