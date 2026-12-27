# AI Order-Fulfillment System (Corrugated Box Manufacturer)

Stack: **FastAPI**, **SQLite + SQLAlchemy 2.x**, **React (Vite)**.

Task 1 provides the project structure, database schema (13 tables), realistic idempotent seed data, and the `GET /api/orders` endpoint.

---

## Project Structure

- `backend/app/database.py` — SQLite engine (`PRAGMA foreign_keys=ON`), session factory, `DeclarativeBase`
- `backend/app/models.py` — SQLAlchemy models for `customers`, `products`, `raw_materials`, `bill_of_materials`, `inventory`, `suppliers`, `supplier_materials`, `machines`, `product_routing`, `orders`, `order_items`, `order_messages`, `machine_bookings`
- `backend/app/schemas.py` — Pydantic v2 schemas (using `Decimal` for monetary fields)
- `backend/app/seed.py` — Idempotent seed script (5 box types, 6 raw materials, 3 suppliers per raw material, calculated BOMs, inventory for raw materials & finished goods, machines, routing, bookings, customers, orders, and order messages)
- `backend/app/routers/orders.py` — `GET /api/orders`
- `backend/app/main.py` — FastAPI app entry point
- `frontend/` — Minimal React (Vite) scaffold with `/api` proxy to `http://127.0.0.1:8000`

---

## Money Precision

All monetary columns use SQLAlchemy `Numeric(12, 2, asdecimal=True)` (never `Float`) and Python `Decimal`:

- `products.unit_price`
- `supplier_materials.unit_cost`
- `orders.total_amount`
- `order_items.unit_price`
- `order_items.line_total`

---

## Order Statuses

Allowed values on `orders.status` (enforced by DB check constraint and API enum):

`received`, `needs_clarification`, `awaiting_approval`, `quoted`, `accepted`, `in_production`, `shipped`, `delivered`, `rejected`, `cancelled`

---

## BOM Paper Quantity Formula

Paper quantities (`bill_of_materials.quantity_per_unit`, stored in `kg` net theoretical weight per box, rounded to 4 decimals) are computed from internal box dimensions $L \times W \times H$ (mm), ply structure, GSM ($g/m^2$), and flute take-up factor. Waste/scrap allowance is stored separately in `waste_factor_pct` (not double-counted inside `quantity_per_unit`).

### 1. Flat Blank Area ($m^2$)

| Blank Style | Blank Length $B_L$ (mm) | Blank Width $B_W$ (mm) |
|---|---|---|
| `rsc_3ply` | $2(L + W) + 35 + 10$ | $H + W + 10$ |
| `rsc_5ply` | $2(L + W) + 40 + 15$ | $H + W + 15$ |
| `rsc_7ply` | $2(L + W) + 50 + 20$ | $H + W + 20$ |
| `die_cut_mailer` | $L + 4H + 40$ | $2W + 3H + 30$ |
| `die_cut_pizza` | $L + 4H + 25$ | $2W + 3H + 25$ |

*(For RSC styles, the added constants are glue/stitch tab allowance and sheet trim allowance.)*

$$A = \frac{B_L \times B_W}{1\,000\,000}$$

### 2. Flute Take-Up Factors

| Flute | Take-Up Factor(s) | Sum $\sum f_j$ |
|---|---|---|
| `A` | 1.56 | 1.56 |
| `B` | 1.36 | 1.36 |
| `C` | 1.45 | 1.45 |
| `E` | 1.27 | 1.27 |
| `BC` (5-ply double wall) | 1.36, 1.45 | 2.81 |
| `BCB` (7-ply triple wall) | 1.36, 1.45, 1.36 | 4.17 |

### 3. Liner & Fluting Medium Weight (kg per box)

- **Flat Liner Paper** (for each liner material with $n$ plies and weight $\text{GSM}$):
  $$\text{Weight}_{\text{liner}} = \frac{A \times \text{GSM} \times n}{1000}$$
- **Fluted Medium Paper**:
  $$\text{Weight}_{\text{flute}} = \frac{A \times \text{GSM} \times \sum f_j}{1000}$$
- **Gross Material Requirement** (when planning production/purchasing):
  $$\text{Gross Qty} = \text{quantity\_per\_unit} \times \left(1 + \frac{\text{waste\_factor\_pct}}{100}\right)$$

### Worked Example: `BOX-RSC-3P` (400 × 300 × 300 mm, 3-ply, C-flute)

- $B_L = 2(400 + 300) + 35 + 10 = 1445\text{ mm}$
- $B_W = 300 + 300 + 10 = 610\text{ mm}$
- $A = (1445 \times 610) / 1\,000\,000 = 0.88145\text{ m}^2$
- Kraft Liner 150 GSM (2 plies): $0.88145 \times 150 \times 2 / 1000 = 0.2644\text{ kg}$
- Fluting Medium 120 GSM (C-flute, $f = 1.45$): $0.88145 \times 120 \times 1.45 / 1000 = 0.1534\text{ kg}$
- Total net paper weight: $0.4178\text{ kg}$ per box (plus `5.00%` waste allowance)

---

## Setup & Run

### Backend (FastAPI + SQLite)

```powershell
cd backend
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m app.seed
.\.venv\Scripts\uvicorn.exe app.main:app --reload
```

API endpoint:
- `GET http://127.0.0.1:8000/api/orders` (optional query params: `status`, `customer_id`, `limit`, `offset`)

### Frontend (React + Vite)

```powershell
cd frontend
npm install
npm run dev
```
