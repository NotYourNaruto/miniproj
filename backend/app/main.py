from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import get_settings
from app.database import Base, engine
from app.routers.dashboard import router as dashboard_router
from app.routers.fulfillment import router as fulfillment_router
from app.routers.inbox import router as inbox_router
from app.routers.inventory import router as inventory_router
from app.routers.orders import router as orders_router
from app.routers.quotations import router as quotations_router
from app.services.email_poller import start_poller, stop_poller


@asynccontextmanager
async def lifespan(_app: FastAPI):
    Base.metadata.create_all(bind=engine)
    start_poller()
    try:
        yield
    finally:
        await stop_poller()


settings = get_settings()

app = FastAPI(
    title="GreenLeaf Wellness Order Fulfillment API",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(orders_router)
app.include_router(inbox_router)
app.include_router(quotations_router)
app.include_router(fulfillment_router)
app.include_router(inventory_router)
app.include_router(dashboard_router)
