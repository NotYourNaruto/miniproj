from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.database import Base, SessionLocal, engine
from app.services.feasibility import get_today_ist, run_feasibility_check
from app.models import (
    BillOfMaterial,
    Customer,
    Inventory,
    Machine,
    MachineBooking,
    Order,
    OrderItem,
    OrderMessage,
    OrderStatus,
    Product,
    ProductRouting,
    RawMaterial,
    Supplier,
    SupplierMaterial,
)

# Industry-standard flute take-up factors (ratio of fluted medium length to flat board length)
FLUTE_TAKE_UP_FACTORS: dict[str, tuple[Decimal, ...]] = {
    "A": (Decimal("1.56"),),
    "B": (Decimal("1.36"),),
    "C": (Decimal("1.45"),),
    "E": (Decimal("1.27"),),
    "BC": (Decimal("1.36"), Decimal("1.45")),
    "BCB": (Decimal("1.36"), Decimal("1.45"), Decimal("1.36")),
}

QTY_QUANT = Decimal("0.0001")
MONEY_QUANT = Decimal("0.01")


def calculate_blank_area_sqm(
    length_mm: int,
    width_mm: int,
    height_mm: int,
    blank_style: str,
) -> Decimal:
    """Calculate flat corrugated sheet blank area in square meters (m^2).

    Blank dimension formulas (in mm):
    - rsc_3ply:       B_L = 2*(L + W) + 35 (glue tab) + 10 (trim), B_W = H + W + 10 (trim)
    - rsc_5ply:       B_L = 2*(L + W) + 40 (glue/stitch tab) + 15 (trim), B_W = H + W + 15 (trim)
    - rsc_7ply:       B_L = 2*(L + W) + 50 (stitch tab) + 20 (trim), B_W = H + W + 20 (trim)
    - die_cut_mailer: B_L = L + 4*H + 40, B_W = 2*W + 3*H + 30
    - die_cut_pizza:  B_L = L + 4*H + 25, B_W = 2*W + 3*H + 25
    """
    L = Decimal(length_mm)
    W = Decimal(width_mm)
    H = Decimal(height_mm)

    if blank_style == "rsc_3ply":
        blank_len_mm = Decimal(2) * (L + W) + Decimal(35) + Decimal(10)
        blank_wid_mm = H + W + Decimal(10)
    elif blank_style == "rsc_5ply":
        blank_len_mm = Decimal(2) * (L + W) + Decimal(40) + Decimal(15)
        blank_wid_mm = H + W + Decimal(15)
    elif blank_style == "rsc_7ply":
        blank_len_mm = Decimal(2) * (L + W) + Decimal(50) + Decimal(20)
        blank_wid_mm = H + W + Decimal(20)
    elif blank_style == "die_cut_mailer":
        blank_len_mm = L + Decimal(4) * H + Decimal(40)
        blank_wid_mm = Decimal(2) * W + Decimal(3) * H + Decimal(30)
    elif blank_style == "die_cut_pizza":
        blank_len_mm = L + Decimal(4) * H + Decimal(25)
        blank_wid_mm = Decimal(2) * W + Decimal(3) * H + Decimal(25)
    else:
        raise ValueError(f"Unsupported blank style: {blank_style}")

    area_sqm = (blank_len_mm * blank_wid_mm) / Decimal("1000000")
    return area_sqm


def calculate_liner_weight_kg(area_sqm: Decimal, gsm: int, liner_plies: int) -> Decimal:
    """Net liner paper weight (kg) = area (m^2) * gsm * liner_plies / 1000."""
    weight = area_sqm * Decimal(gsm) * Decimal(liner_plies) / Decimal("1000")
    return weight.quantize(QTY_QUANT, rounding=ROUND_HALF_UP)


def calculate_flute_medium_weight_kg(
    area_sqm: Decimal,
    gsm: int,
    flute_type: str,
) -> Decimal:
    """Net fluting medium weight (kg) = area (m^2) * gsm * sum(take_up_factors) / 1000."""
    take_up_sum = sum(FLUTE_TAKE_UP_FACTORS[flute_type], start=Decimal("0"))
    weight = area_sqm * Decimal(gsm) * take_up_sum / Decimal("1000")
    return weight.quantize(QTY_QUANT, rounding=ROUND_HALF_UP)


def seed_database(db: Session) -> bool:
    """Populate the database with realistic initial data if empty.

    Returns True if seed data was inserted, False if data already existed.
    """
    existing_products = db.scalar(select(func.count(Product.id))) or 0
    if existing_products > 0:
        return False

    # 1. Raw materials (6 core corrugated box materials)
    materials_data = [
        RawMaterial(
            code="RM-KL150",
            name="Kraft Paper Liner 150 GSM",
            category="paper_liner",
            unit="kg",
            gsm=150,
            description="Virgin/semi-kraft liner reel used for 3-ply outer/inner plies and inner walls.",
            reorder_point=Decimal("800.0000"),
        ),
        RawMaterial(
            code="RM-KL230",
            name="Heavy Kraft Paper Liner 230 GSM",
            category="paper_liner",
            unit="kg",
            gsm=230,
            description="High-burst heavy kraft liner for 5-ply export and 7-ply industrial cartons.",
            reorder_point=Decimal("600.0000"),
        ),
        RawMaterial(
            code="RM-FM120",
            name="Fluting Medium Paper 120 GSM",
            category="paper_fluting",
            unit="kg",
            gsm=120,
            description="High-RCT corrugating medium formed into B, C, or E flutes.",
            reorder_point=Decimal("900.0000"),
        ),
        RawMaterial(
            code="RM-ADH-ST",
            name="Corn Starch Corrugation Adhesive",
            category="adhesive",
            unit="kg",
            gsm=None,
            description="Caustic-borax starch glue used on single-facer and double-backer glue lines.",
            reorder_point=Decimal("150.0000"),
        ),
        RawMaterial(
            code="RM-INK-WB",
            name="Water-Based Flexo Ink",
            category="ink",
            unit="liter",
            gsm=None,
            description="Low-VOC flexographic printing ink for branding and shipping symbols.",
            reorder_point=Decimal("40.0000"),
        ),
        RawMaterial(
            code="RM-WIR-CP",
            name="Copper-Coated Stitching Wire",
            category="fastener",
            unit="kg",
            gsm=None,
            description="Flat galvanized/copper-coated wire coils for heavy-duty carton stitching.",
            reorder_point=Decimal("60.0000"),
        ),
    ]
    db.add_all(materials_data)
    db.flush()
    materials = {m.code: m for m in materials_data}

    # 2. Products (5 box types)
    product_specs = [
        {
            "product": Product(
                sku="BOX-RSC-3P",
                name="3-Ply RSC Shipping Box",
                box_type="RSC",
                ply_count=3,
                flute_type="C",
                length_mm=400,
                width_mm=300,
                height_mm=300,
                unit_price=Decimal("32.50"),
                description="Standard single-wall regular slotted container for general e-commerce shipping.",
                is_active=True,
            ),
            "blank_style": "rsc_3ply",
            "liner_plies": {"RM-KL150": 2},
            "medium_code": "RM-FM120",
            "waste_pct": Decimal("5.00"),
            "ink_liters": Decimal("0.0060"),
            "wire_kg": None,
        },
        {
            "product": Product(
                sku="BOX-DW-5P",
                name="5-Ply Double-Wall Export Carton",
                box_type="Double-Wall RSC",
                ply_count=5,
                flute_type="BC",
                length_mm=600,
                width_mm=400,
                height_mm=400,
                unit_price=Decimal("98.00"),
                description="Heavy-duty BC-flute double-wall export carton for stacked palletized freight.",
                is_active=True,
            ),
            "blank_style": "rsc_5ply",
            "liner_plies": {"RM-KL230": 2, "RM-KL150": 1},
            "medium_code": "RM-FM120",
            "waste_pct": Decimal("6.00"),
            "ink_liters": Decimal("0.0100"),
            "wire_kg": Decimal("0.0120"),
        },
        {
            "product": Product(
                sku="BOX-MLR-E",
                name="E-Flute Die-Cut Mailer Box",
                box_type="Die-Cut Mailer",
                ply_count=3,
                flute_type="E",
                length_mm=250,
                width_mm=200,
                height_mm=80,
                unit_price=Decimal("24.75"),
                description="Self-locking roll-end front-tuck mailer box for D2C retail and electronics.",
                is_active=True,
            ),
            "blank_style": "die_cut_mailer",
            "liner_plies": {"RM-KL150": 2},
            "medium_code": "RM-FM120",
            "waste_pct": Decimal("8.00"),
            "ink_liters": Decimal("0.0090"),
            "wire_kg": None,
        },
        {
            "product": Product(
                sku="BOX-PZA-E",
                name="E-Flute Food-Grade Pizza Box",
                box_type="Die-Cut Pizza",
                ply_count=3,
                flute_type="E",
                length_mm=305,
                width_mm=305,
                height_mm=45,
                unit_price=Decimal("18.40"),
                description="12-inch ventilated hinged-lid pizza box made with grease-resistant kraft.",
                is_active=True,
            ),
            "blank_style": "die_cut_pizza",
            "liner_plies": {"RM-KL150": 2},
            "medium_code": "RM-FM120",
            "waste_pct": Decimal("8.00"),
            "ink_liters": Decimal("0.0075"),
            "wire_kg": None,
        },
        {
            "product": Product(
                sku="BOX-IND-7P",
                name="7-Ply Industrial Bulk Carton",
                box_type="Triple-Wall Bulk",
                ply_count=7,
                flute_type="BCB",
                length_mm=800,
                width_mm=600,
                height_mm=600,
                unit_price=Decimal("245.00"),
                description="Triple-wall BCB-flute heavy industrial carton for automotive and machinery parts.",
                is_active=True,
            ),
            "blank_style": "rsc_7ply",
            "liner_plies": {"RM-KL230": 2, "RM-KL150": 2},
            "medium_code": "RM-FM120",
            "waste_pct": Decimal("7.00"),
            "ink_liters": Decimal("0.0150"),
            "wire_kg": Decimal("0.0250"),
        },
    ]

    products_list = [spec["product"] for spec in product_specs]
    db.add_all(products_list)
    db.flush()
    products = {p.sku: p for p in products_list}

    # 3. Bill of Materials (paper quantities calculated from dimensions, ply, GSM, flute take-up)
    bom_rows: list[BillOfMaterial] = []
    for spec in product_specs:
        prod: Product = spec["product"]
        area_sqm = calculate_blank_area_sqm(
            prod.length_mm,
            prod.width_mm,
            prod.height_mm,
            spec["blank_style"],
        )
        waste_pct: Decimal = spec["waste_pct"]

        for liner_code, liner_ply_count in spec["liner_plies"].items():
            liner_mat = materials[liner_code]
            assert liner_mat.gsm is not None
            qty_kg = calculate_liner_weight_kg(area_sqm, liner_mat.gsm, liner_ply_count)
            bom_rows.append(
                BillOfMaterial(
                    product_id=prod.id,
                    raw_material_id=liner_mat.id,
                    quantity_per_unit=qty_kg,
                    unit=liner_mat.unit,
                    waste_factor_pct=waste_pct,
                )
            )

        medium_mat = materials[spec["medium_code"]]
        assert medium_mat.gsm is not None
        flute_qty_kg = calculate_flute_medium_weight_kg(area_sqm, medium_mat.gsm, prod.flute_type)
        bom_rows.append(
            BillOfMaterial(
                product_id=prod.id,
                raw_material_id=medium_mat.id,
                quantity_per_unit=flute_qty_kg,
                unit=medium_mat.unit,
                waste_factor_pct=waste_pct,
            )
        )

        # Starch adhesive scales with sheet area and number of glue lines (ply_count - 1)
        glue_lines = prod.ply_count - 1
        adhesive_kg = (area_sqm * Decimal("0.012") * Decimal(glue_lines)).quantize(
            QTY_QUANT, rounding=ROUND_HALF_UP
        )
        bom_rows.append(
            BillOfMaterial(
                product_id=prod.id,
                raw_material_id=materials["RM-ADH-ST"].id,
                quantity_per_unit=adhesive_kg,
                unit="kg",
                waste_factor_pct=Decimal("4.00"),
            )
        )

        bom_rows.append(
            BillOfMaterial(
                product_id=prod.id,
                raw_material_id=materials["RM-INK-WB"].id,
                quantity_per_unit=spec["ink_liters"],
                unit="liter",
                waste_factor_pct=Decimal("5.00"),
            )
        )

        if spec["wire_kg"] is not None:
            bom_rows.append(
                BillOfMaterial(
                    product_id=prod.id,
                    raw_material_id=materials["RM-WIR-CP"].id,
                    quantity_per_unit=spec["wire_kg"],
                    unit="kg",
                    waste_factor_pct=Decimal("3.00"),
                )
            )

    db.add_all(bom_rows)

    # 4. Suppliers (8 suppliers) & Supplier Materials (exact 3 suppliers per raw material = 18 rows)
    suppliers_data = [
        Supplier(
            name="Deccan Paper Mills",
            contact_name="Rajesh Kulkarni",
            email="sales@deccanpapermills.example",
            phone="+91-20-5550-1001",
            city="Pune",
            reliability_score=Decimal("4.75"),
            payment_terms="Net 30",
        ),
        Supplier(
            name="Sahyadri Kraft Co.",
            contact_name="Meera Deshmukh",
            email="orders@sahyadrikraft.example",
            phone="+91-22-5550-1002",
            city="Mumbai",
            reliability_score=Decimal("4.40"),
            payment_terms="Net 15",
        ),
        Supplier(
            name="Vapi Board & Reels",
            contact_name="Kiran Patel",
            email="supply@vapiboard.example",
            phone="+91-260-5550-1003",
            city="Vapi",
            reliability_score=Decimal("4.15"),
            payment_terms="Net 45",
        ),
        Supplier(
            name="Indus Paper Traders",
            contact_name="Vikram Rao",
            email="procurement@induspaper.example",
            phone="+91-40-5550-1004",
            city="Hyderabad",
            reliability_score=Decimal("4.60"),
            payment_terms="Net 30",
        ),
        Supplier(
            name="Navbharat Starch Works",
            contact_name="Ananya Sharma",
            email="sales@navbharatstarch.example",
            phone="+91-79-5550-1005",
            city="Ahmedabad",
            reliability_score=Decimal("4.80"),
            payment_terms="Net 30",
        ),
        Supplier(
            name="Western Agro Adhesives",
            contact_name="Sandeep Joshi",
            email="desk@westernagro.example",
            phone="+91-253-5550-1006",
            city="Nashik",
            reliability_score=Decimal("4.20"),
            payment_terms="Net 15",
        ),
        Supplier(
            name="ChromaFlex Inks Ltd.",
            contact_name="Priya Nair",
            email="orders@chromaflex.example",
            phone="+91-80-5550-1007",
            city="Bengaluru",
            reliability_score=Decimal("4.65"),
            payment_terms="Net 30",
        ),
        Supplier(
            name="Apex Wire & Fasteners",
            contact_name="Arjun Verma",
            email="sales@apexwire.example",
            phone="+91-120-5550-1008",
            city="Noida",
            reliability_score=Decimal("4.50"),
            payment_terms="Net 30",
        ),
    ]
    db.add_all(suppliers_data)
    db.flush()
    suppliers = {s.name: s for s in suppliers_data}

    supplier_material_specs = [
        # RM-KL150 (3 suppliers)
        ("RM-KL150", "Deccan Paper Mills", Decimal("44.50"), 4, Decimal("500.0000"), True),
        ("RM-KL150", "Sahyadri Kraft Co.", Decimal("46.00"), 2, Decimal("300.0000"), False),
        ("RM-KL150", "Vapi Board & Reels", Decimal("42.75"), 7, Decimal("1000.0000"), False),
        # RM-KL230 (3 suppliers)
        ("RM-KL230", "Deccan Paper Mills", Decimal("54.00"), 5, Decimal("500.0000"), True),
        ("RM-KL230", "Indus Paper Traders", Decimal("55.25"), 4, Decimal("400.0000"), False),
        ("RM-KL230", "Vapi Board & Reels", Decimal("51.80"), 9, Decimal("1000.0000"), False),
        # RM-FM120 (3 suppliers)
        ("RM-FM120", "Indus Paper Traders", Decimal("36.50"), 4, Decimal("600.0000"), True),
        ("RM-FM120", "Sahyadri Kraft Co.", Decimal("38.00"), 2, Decimal("350.0000"), False),
        ("RM-FM120", "Vapi Board & Reels", Decimal("34.90"), 8, Decimal("1200.0000"), False),
        # RM-ADH-ST (3 suppliers)
        ("RM-ADH-ST", "Navbharat Starch Works", Decimal("68.00"), 3, Decimal("100.0000"), True),
        ("RM-ADH-ST", "Western Agro Adhesives", Decimal("64.50"), 5, Decimal("200.0000"), False),
        ("RM-ADH-ST", "Sahyadri Kraft Co.", Decimal("71.00"), 2, Decimal("50.0000"), False),
        # RM-INK-WB (3 suppliers)
        ("RM-INK-WB", "ChromaFlex Inks Ltd.", Decimal("320.00"), 4, Decimal("20.0000"), True),
        ("RM-INK-WB", "Western Agro Adhesives", Decimal("305.00"), 6, Decimal("30.0000"), False),
        ("RM-INK-WB", "Deccan Paper Mills", Decimal("335.00"), 3, Decimal("10.0000"), False),
        # RM-WIR-CP (3 suppliers)
        ("RM-WIR-CP", "Apex Wire & Fasteners", Decimal("185.00"), 4, Decimal("25.0000"), True),
        ("RM-WIR-CP", "Indus Paper Traders", Decimal("192.00"), 5, Decimal("20.0000"), False),
        ("RM-WIR-CP", "Western Agro Adhesives", Decimal("179.50"), 8, Decimal("50.0000"), False),
    ]
    db.add_all(
        [
            SupplierMaterial(
                supplier_id=suppliers[sup_name].id,
                raw_material_id=materials[mat_code].id,
                unit_cost=cost,
                lead_time_days=lead_days,
                min_order_qty=moq,
                is_preferred=preferred,
            )
            for mat_code, sup_name, cost, lead_days, moq, preferred in supplier_material_specs
        ]
    )

    # 5. Inventory (both raw materials and finished goods)
    inventory_rows = [
        # Raw materials
        Inventory(
            item_type="raw_material",
            raw_material_id=materials["RM-KL150"].id,
            quantity_on_hand=Decimal("1850.0000"),
            quantity_reserved=Decimal("420.0000"),
            reorder_level=Decimal("800.0000"),
            warehouse_location="RM-BAY-A1",
        ),
        Inventory(
            item_type="raw_material",
            raw_material_id=materials["RM-KL230"].id,
            quantity_on_hand=Decimal("640.0000"),
            quantity_reserved=Decimal("260.0000"),
            reorder_level=Decimal("600.0000"),
            warehouse_location="RM-BAY-A2",
        ),
        Inventory(
            item_type="raw_material",
            raw_material_id=materials["RM-FM120"].id,
            quantity_on_hand=Decimal("2100.0000"),
            quantity_reserved=Decimal("510.0000"),
            reorder_level=Decimal("900.0000"),
            warehouse_location="RM-BAY-B1",
        ),
        Inventory(
            item_type="raw_material",
            raw_material_id=materials["RM-ADH-ST"].id,
            quantity_on_hand=Decimal("135.0000"),
            quantity_reserved=Decimal("30.0000"),
            reorder_level=Decimal("150.0000"),
            warehouse_location="RM-CHEM-C1",
        ),
        Inventory(
            item_type="raw_material",
            raw_material_id=materials["RM-INK-WB"].id,
            quantity_on_hand=Decimal("82.0000"),
            quantity_reserved=Decimal("12.0000"),
            reorder_level=Decimal("40.0000"),
            warehouse_location="RM-CHEM-C2",
        ),
        Inventory(
            item_type="raw_material",
            raw_material_id=materials["RM-WIR-CP"].id,
            quantity_on_hand=Decimal("95.0000"),
            quantity_reserved=Decimal("15.0000"),
            reorder_level=Decimal("60.0000"),
            warehouse_location="RM-TOOL-D1",
        ),
        # Finished goods
        Inventory(
            item_type="product",
            product_id=products["BOX-RSC-3P"].id,
            quantity_on_hand=Decimal("1200.0000"),
            quantity_reserved=Decimal("300.0000"),
            reorder_level=Decimal("400.0000"),
            warehouse_location="FG-ZONE-1",
        ),
        Inventory(
            item_type="product",
            product_id=products["BOX-DW-5P"].id,
            quantity_on_hand=Decimal("250.0000"),
            quantity_reserved=Decimal("100.0000"),
            reorder_level=Decimal("150.0000"),
            warehouse_location="FG-ZONE-2",
        ),
        Inventory(
            item_type="product",
            product_id=products["BOX-MLR-E"].id,
            quantity_on_hand=Decimal("1800.0000"),
            quantity_reserved=Decimal("500.0000"),
            reorder_level=Decimal("600.0000"),
            warehouse_location="FG-ZONE-1",
        ),
        Inventory(
            item_type="product",
            product_id=products["BOX-PZA-E"].id,
            quantity_on_hand=Decimal("300.0000"),
            quantity_reserved=Decimal("200.0000"),
            reorder_level=Decimal("250.0000"),
            warehouse_location="FG-ZONE-3",
        ),
        Inventory(
            item_type="product",
            product_id=products["BOX-IND-7P"].id,
            quantity_on_hand=Decimal("90.0000"),
            quantity_reserved=Decimal("40.0000"),
            reorder_level=Decimal("80.0000"),
            warehouse_location="FG-ZONE-4",
        ),
    ]
    db.add_all(inventory_rows)

    # 6. Machines (daily capacity)
    machines_data = [
        Machine(
            code="MCH-CORR-01",
            name="High-Speed Corrugator Line",
            machine_type="corrugator",
            daily_capacity_units=12000,
            capacity_unit="sheets/day",
            setup_time_minutes=45,
            status="operational",
        ),
        Machine(
            code="MCH-FPS-01",
            name="2-Color Flexo Printer-Slotter",
            machine_type="printer_slotter",
            daily_capacity_units=9000,
            capacity_unit="boxes/day",
            setup_time_minutes=30,
            status="operational",
        ),
        Machine(
            code="MCH-RDC-01",
            name="Rotary Die-Cutter",
            machine_type="die_cutter",
            daily_capacity_units=8000,
            capacity_unit="boxes/day",
            setup_time_minutes=40,
            status="operational",
        ),
        Machine(
            code="MCH-FGL-01",
            name="Automatic Folder-Gluer",
            machine_type="folder_gluer",
            daily_capacity_units=10000,
            capacity_unit="boxes/day",
            setup_time_minutes=20,
            status="operational",
        ),
        Machine(
            code="MCH-STH-01",
            name="Heavy-Duty Box Stitcher",
            machine_type="stitcher",
            daily_capacity_units=2500,
            capacity_unit="boxes/day",
            setup_time_minutes=25,
            status="operational",
        ),
    ]
    db.add_all(machines_data)
    db.flush()
    machines = {m.code: m for m in machines_data}

    # 7. Product routing (product_id, machine_id, sequence)
    routing_specs = {
        "BOX-RSC-3P": ["MCH-CORR-01", "MCH-FPS-01", "MCH-FGL-01"],
        "BOX-DW-5P": ["MCH-CORR-01", "MCH-FPS-01", "MCH-STH-01"],
        "BOX-MLR-E": ["MCH-CORR-01", "MCH-RDC-01", "MCH-FGL-01"],
        "BOX-PZA-E": ["MCH-CORR-01", "MCH-RDC-01"],
        "BOX-IND-7P": ["MCH-CORR-01", "MCH-FPS-01", "MCH-STH-01"],
    }
    routing_rows = [
        ProductRouting(
            product_id=products[sku].id,
            machine_id=machines[machine_code].id,
            sequence=seq,
        )
        for sku, seq_machines in routing_specs.items()
        for seq, machine_code in enumerate(seq_machines, start=1)
    ]
    db.add_all(routing_rows)

    # 8. Customers
    customers_data = [
        Customer(
            name="FreshBite Foods Pvt. Ltd.",
            company_type="Food & Beverage",
            email="procurement@freshbite.example",
            phone="+91-20-6600-2101",
            address="Plot 14, Chakan Food Park",
            city="Pune",
        ),
        Customer(
            name="VoltEdge Electronics",
            company_type="Consumer Electronics",
            email="supplychain@voltedge.example",
            phone="+91-80-6600-2102",
            address="42 Electronic City Phase 1",
            city="Bengaluru",
        ),
        Customer(
            name="OrbitCart Logistics",
            company_type="E-Commerce Fulfillment",
            email="packaging@orbitcart.example",
            phone="+91-22-6600-2103",
            address="Bhiwandi Warehousing Hub, Gate 7",
            city="Thane",
        ),
        Customer(
            name="Zenith Auto Components",
            company_type="Automotive",
            email="buyer@zenithauto.example",
            phone="+91-44-6600-2104",
            address="Sector 3, Sriperumbudur Industrial Estate",
            city="Chennai",
        ),
        Customer(
            name="UrbanLoom Apparel",
            company_type="D2C Retail",
            email="ops@urbanloom.example",
            phone="+91-124-6600-2105",
            address="Tower B, Udyog Vihar Phase 4",
            city="Gurugram",
        ),
    ]
    db.add_all(customers_data)
    db.flush()
    customers = {c.name: c for c in customers_data}

    # 9. Orders & Order Items (all due dates relative to Asia/Kolkata today — weekday-independent)
    today = get_today_ist()
    order_specs = [
        {
            "order_number": "ORD-2026-1001",
            "customer": "OrbitCart Logistics",
            "order_date": today - timedelta(days=12),
            "due_date": today - timedelta(days=4),
            "status": OrderStatus.DELIVERED,
            "priority": "normal",
            "notes": "Delivered on schedule with 2-color fragile logo print.",
            "items": [("BOX-RSC-3P", 1500), ("BOX-MLR-E", 800)],
        },
        {
            "order_number": "ORD-2026-1002",
            "customer": "FreshBite Foods Pvt. Ltd.",
            "order_date": today - timedelta(days=8),
            "due_date": today - timedelta(days=1),
            "status": OrderStatus.SHIPPED,
            "priority": "high",
            "notes": "Dispatched in 2 shrink-wrapped pallet lots.",
            "items": [("BOX-PZA-E", 2500)],
        },
        {
            "order_number": "ORD-2026-1003",
            "customer": "Zenith Auto Components",
            "order_date": today - timedelta(days=5),
            "due_date": today + timedelta(days=3),
            "status": OrderStatus.IN_PRODUCTION,
            "priority": "urgent",
            "notes": "Export shipment requires double-stitched seams.",
            "items": [("BOX-DW-5P", 600), ("BOX-IND-7P", 200)],
        },
        {
            "order_number": "ORD-2026-1004",
            "customer": "VoltEdge Electronics",
            "order_date": today - timedelta(days=3),
            "due_date": today + timedelta(days=7),
            "status": OrderStatus.ACCEPTED,
            "priority": "normal",
            "notes": "Customer approved die-line artwork.",
            "items": [("BOX-MLR-E", 2000), ("BOX-RSC-3P", 500)],
        },
        {
            "order_number": "ORD-2026-1005",
            "customer": "UrbanLoom Apparel",
            "order_date": today - timedelta(days=2),
            "due_date": today + timedelta(days=10),
            "status": OrderStatus.QUOTED,
            "priority": "normal",
            "notes": "Quote sent valid for 7 business days.",
            "items": [("BOX-MLR-E", 1200)],
        },
        {
            "order_number": "ORD-2026-1006",
            "customer": "FreshBite Foods Pvt. Ltd.",
            "order_date": today - timedelta(days=1),
            "due_date": today + timedelta(days=6),
            "status": OrderStatus.AWAITING_APPROVAL,
            "priority": "high",
            "notes": "Pending manager sign-off on rush delivery surcharge.",
            "items": [("BOX-PZA-E", 4000)],
        },
        {
            "order_number": "ORD-2026-1007",
            "customer": "OrbitCart Logistics",
            "order_date": today,
            "due_date": today + timedelta(days=13),
            "status": OrderStatus.RECEIVED,
            "priority": "normal",
            "notes": "Large export order — demonstrates MATERIAL_SHORTAGE & slow cheapest supplier.",
            "items": [("BOX-DW-5P", 5000)],
        },
        {
            "order_number": "ORD-2026-1008",
            "customer": "VoltEdge Electronics",
            "order_date": today,
            "due_date": today + timedelta(days=12),
            "status": OrderStatus.NEEDS_CLARIFICATION,
            "priority": "low",
            "notes": "Waiting on confirmed order quantity for 5-ply export cartons.",
            "items": [("BOX-DW-5P", 100)],
        },
        {
            "order_number": "ORD-2026-1009",
            "customer": "UrbanLoom Apparel",
            "order_date": today,
            "due_date": today + timedelta(days=5),
            "status": OrderStatus.RECEIVED,
            "priority": "normal",
            "notes": "Small D2C mailer order — demonstrates FROM_STOCK.",
            "items": [("BOX-MLR-E", 200)],
        },
        {
            "order_number": "ORD-2026-1010",
            "customer": "FreshBite Foods Pvt. Ltd.",
            "order_date": today,
            "due_date": today + timedelta(days=10),
            "delivery_city": "Nashik",
            "delivery_city_source": "extracted",
            "status": OrderStatus.RECEIVED,
            "priority": "normal",
            "notes": "500 pizza box demo order — demonstrates CAN_PRODUCE on every weekday.",
            "items": [("BOX-PZA-E", 500)],
        },
    ]

    orders_by_number: dict[str, Order] = {}
    for spec in order_specs:
        order_items: list[OrderItem] = []
        total_amount = Decimal("0.00")

        for sku, qty in spec["items"]:
            product = products[sku]
            unit_price = product.unit_price.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
            line_total = (unit_price * Decimal(qty)).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
            total_amount += line_total
            order_items.append(
                OrderItem(
                    product_id=product.id,
                    quantity=qty,
                    unit_price=unit_price,
                    line_total=line_total,
                )
            )

        order = Order(
            order_number=spec["order_number"],
            customer_id=customers[spec["customer"]].id,
            order_date=spec["order_date"],
            due_date=spec["due_date"],
            delivery_city=spec.get("delivery_city", customers[spec["customer"]].city),
            delivery_city_source=spec.get("delivery_city_source", "assumed"),
            status=spec["status"].value,
            priority=spec["priority"],
            total_amount=total_amount,
            notes=spec["notes"],
            items=order_items,
        )
        db.add(order)
        orders_by_number[spec["order_number"]] = order

    db.flush()

    # 10. Order messages (includes an unlinked message with order_id=None)
    now_utc = datetime.now(timezone.utc)
    messages = [
        OrderMessage(
            message_id="<seed-1007@orbitcart.example>",
            sender_email="packaging@orbitcart.example",
            sender_name="OrbitCart Logistics",
            subject="Urgent corrugated box order",
            received_at=now_utc - timedelta(hours=3),
            raw_text=(
                "Hi team, please ship 3000 units of 3-Ply RSC Shipping Box (400x300x300) "
                "and 400 units of 5-Ply Double-Wall Export Carton within 14 days."
            ),
            channel="email",
            status="processed_order",
            stage="order_created",
            extracted_json={
                "parsed": {
                    "intent": "new_order",
                    "items": [
                        {"product_description": "3-Ply RSC Shipping Box", "quantity": 3000},
                        {"product_description": "5-Ply Double-Wall Export Carton", "quantity": 400},
                    ],
                    "due_date": (today + timedelta(days=14)).isoformat(),
                    "delivery_city": None,
                },
                "delivery_city_resolved": "Thane",
                "delivery_city_source": "assumed",
            },
            missing_fields=[],
            flags=[],
            customer_id=customers["OrbitCart Logistics"].id,
            order_id=orders_by_number["ORD-2026-1007"].id,
        ),
        OrderMessage(
            message_id="<seed-1008@voltedge.example>",
            sender_email="supplychain@voltedge.example",
            sender_name="VoltEdge Electronics",
            subject="Export cartons inquiry",
            received_at=now_utc - timedelta(hours=2),
            raw_text="Need export cartons for our upcoming audio shipment next week. Will confirm exact count tomorrow.",
            channel="whatsapp",
            status="needs_clarification",
            stage="asked_customer",
            extracted_json={
                "parsed": {
                    "intent": "new_order",
                    "items": [{"product_description": "Double-Wall RSC", "quantity": None}],
                    "due_date": None,
                    "delivery_city": None,
                },
                "delivery_city_resolved": "Bengaluru",
                "delivery_city_source": "assumed",
            },
            missing_fields=["item_1.quantity", "due_date"],
            flags=[],
            customer_id=customers["VoltEdge Electronics"].id,
            order_id=orders_by_number["ORD-2026-1008"].id,
        ),
        OrderMessage(
            message_id="<seed-unknown-1@newbuyer.example>",
            sender_email="newbuyer@unknowncorp.example",
            sender_name="New Buyer",
            subject="Pizza box quote",
            received_at=now_utc - timedelta(hours=1),
            raw_text="Can you quote pizza boxes for a new Mumbai outlet? Size not finalized yet.",
            channel="web_form",
            status="needs_human_review",
            stage="human_review",
            extracted_json={
                "parsed": {
                    "intent": "new_order",
                    "items": [{"product_description": "Die-Cut Pizza", "quantity": None}],
                    "due_date": None,
                    "delivery_city": "Mumbai",
                }
            },
            missing_fields=["customer_name", "sku", "quantity", "due_date"],
            flags=["unknown_sender"],
            customer_id=None,
            order_id=None,
        ),
    ]
    db.add_all(messages)

    # 11. Machine bookings for in_production and accepted orders
    ord_1003 = orders_by_number["ORD-2026-1003"]
    ord_1004 = orders_by_number["ORD-2026-1004"]
    bookings = [
        MachineBooking(
            machine_id=machines["MCH-CORR-01"].id,
            order_id=ord_1003.id,
            date=today,
            booked_units=800,
        ),
        MachineBooking(
            machine_id=machines["MCH-FPS-01"].id,
            order_id=ord_1003.id,
            date=today + timedelta(days=1),
            booked_units=800,
        ),
        MachineBooking(
            machine_id=machines["MCH-STH-01"].id,
            order_id=ord_1003.id,
            date=today + timedelta(days=2),
            booked_units=800,
        ),
        MachineBooking(
            machine_id=machines["MCH-CORR-01"].id,
            order_id=ord_1004.id,
            date=today + timedelta(days=2),
            booked_units=2500,
        ),
        MachineBooking(
            machine_id=machines["MCH-RDC-01"].id,
            order_id=ord_1004.id,
            date=today + timedelta(days=3),
            booked_units=2000,
        ),
        MachineBooking(
            machine_id=machines["MCH-FGL-01"].id,
            order_id=ord_1004.id,
            date=today + timedelta(days=4),
            booked_units=2500,
        ),
    ]
    db.add_all(bookings)

    db.commit()

    # 12. Run initial pure-Python feasibility checks on seeded 'received' orders
    for ord_num in ("ORD-2026-1007", "ORD-2026-1009", "ORD-2026-1010"):
        run_feasibility_check(db, orders_by_number[ord_num].id, reference_date=today)

    return True


def main() -> None:
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        inserted = seed_database(db)
        if inserted:
            print("Seed data inserted successfully.")
        else:
            print("Database already seeded; skipping.")


if __name__ == "__main__":
    main()
