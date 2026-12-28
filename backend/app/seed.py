from __future__ import annotations

from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import (
    BillOfMaterial,
    Inventory,
    Machine,
    Product,
    ProductRouting,
    RawMaterial,
    Supplier,
    SupplierMaterial,
)


def seed_database(db: Session) -> bool:
    """Seed GreenLeaf Wellness catalog, recipes, inventory, suppliers, machines & routing ONLY.

    Zero sample customers, orders, messages, bookings, quotations, POs, or invoices
    are inserted into the real database. (Tests load their own fixtures separately.)
    """
    existing_products = db.scalar(select(func.count(Product.id))) or 0
    if existing_products > 0:
        return False

    # 1. Raw materials (11 plain-named wellness ingredients & packaging items)
    materials_data = [
        RawMaterial(
            code="RM-COCO",
            name="Coconut Oil",
            category="oil",
            unit="kg",
            description="Cold-pressed virgin coconut oil base for hair care and soaps.",
            reorder_point=Decimal("60.0000"),
        ),
        RawMaterial(
            code="RM-ALOE",
            name="Aloe Vera",
            category="extract",
            unit="kg",
            description="Purified aloe vera gel concentrate for shampoo and hair oil.",
            reorder_point=Decimal("40.0000"),
        ),
        RawMaterial(
            code="RM-NEEM",
            name="Neem Extract",
            category="extract",
            unit="kg",
            description="Standardized herbal neem leaf extract.",
            reorder_point=Decimal("10.0000"),
        ),
        RawMaterial(
            code="RM-SOAP",
            name="Soap Base",
            category="base",
            unit="kg",
            description="Plant-derived glycerin soap noodles.",
            reorder_point=Decimal("40.0000"),
        ),
        RawMaterial(
            code="RM-TPBS",
            name="Toothpaste Base",
            category="base",
            unit="kg",
            description="Calcium carbonate herbal toothpaste base paste.",
            reorder_point=Decimal("40.0000"),
        ),
        RawMaterial(
            code="RM-TALC",
            name="Talc",
            category="base",
            unit="kg",
            description="Cosmetic-grade fine purified talc powder.",
            reorder_point=Decimal("40.0000"),
        ),
        RawMaterial(
            code="RM-FRAG",
            name="Herbal Fragrance",
            category="fragrance",
            unit="kg",
            description="Essential-oil based mild herbal fragrance blend.",
            reorder_point=Decimal("5.0000"),
        ),
        RawMaterial(
            code="RM-BTL",
            name="Bottles",
            category="packaging",
            unit="pcs",
            description="200ml / 100g HDPE recyclable bottles and shaker jars.",
            reorder_point=Decimal("300.0000"),
        ),
        RawMaterial(
            code="RM-TUBE",
            name="Tubes",
            category="packaging",
            unit="pcs",
            description="100g laminated squeeze tubes with flip caps.",
            reorder_point=Decimal("200.0000"),
        ),
        RawMaterial(
            code="RM-CTN",
            name="Cartons",
            category="packaging",
            unit="pcs",
            description="Printed retail outer cartons.",
            reorder_point=Decimal("300.0000"),
        ),
        RawMaterial(
            code="RM-LBL",
            name="Labels",
            category="packaging",
            unit="pcs",
            description="Waterproof wrap-around product labels.",
            reorder_point=Decimal("300.0000"),
        ),
    ]
    db.add_all(materials_data)
    db.flush()
    materials = {m.code: m for m in materials_data}

    # 2. Products (5 GreenLeaf Wellness SKUs, GST 5%, per-product HSN)
    product_specs = [
        {
            "product": Product(
                sku="GL-HO-200",
                name="Herbal Hair Oil 200ml",
                category="Hair Care",
                pack_size="200ml",
                hsn_code="3305",
                unit_price=Decimal("145.00"),
                description="Nourishing coconut, aloe vera, and neem herbal hair oil.",
                is_active=True,
            ),
            "bom": [
                ("RM-COCO", "0.1700", "3.00"),
                ("RM-ALOE", "0.0200", "3.00"),
                ("RM-NEEM", "0.0050", "2.00"),
                ("RM-FRAG", "0.0050", "2.00"),
                ("RM-BTL", "1.0000", "1.00"),
                ("RM-CTN", "1.0000", "1.00"),
                ("RM-LBL", "1.0000", "2.00"),
            ],
            "fg_on_hand": Decimal("80.0000"),
            "fg_reorder": Decimal("40.0000"),
        },
        {
            "product": Product(
                sku="GL-HS-200",
                name="Herbal Shampoo 200ml",
                category="Hair Care",
                pack_size="200ml",
                hsn_code="3305",
                unit_price=Decimal("160.00"),
                description="Gentle aloe vera and neem anti-dandruff herbal shampoo.",
                is_active=True,
            ),
            "bom": [
                ("RM-ALOE", "0.0800", "3.00"),
                ("RM-NEEM", "0.0100", "2.00"),
                ("RM-COCO", "0.0200", "3.00"),
                ("RM-FRAG", "0.0050", "2.00"),
                ("RM-BTL", "1.0000", "1.00"),
                ("RM-CTN", "1.0000", "1.00"),
                ("RM-LBL", "1.0000", "2.00"),
            ],
            "fg_on_hand": Decimal("80.0000"),
            "fg_reorder": Decimal("40.0000"),
        },
        {
            "product": Product(
                sku="GL-NS-100",
                name="Neem Soap 100g",
                category="Personal Care",
                pack_size="100g",
                hsn_code="3401",
                unit_price=Decimal("48.00"),
                description="Purifying natural neem and coconut bathing bar.",
                is_active=True,
            ),
            "bom": [
                ("RM-SOAP", "0.0850", "3.00"),
                ("RM-NEEM", "0.0100", "2.00"),
                ("RM-COCO", "0.0050", "2.00"),
                ("RM-FRAG", "0.0020", "2.00"),
                ("RM-CTN", "1.0000", "1.00"),
                ("RM-LBL", "1.0000", "2.00"),
            ],
            "fg_on_hand": Decimal("120.0000"),
            "fg_reorder": Decimal("50.0000"),
        },
        {
            "product": Product(
                sku="GL-TP-100",
                name="Herbal Toothpaste 100g",
                category="Oral Care",
                pack_size="100g",
                hsn_code="3306",
                unit_price=Decimal("72.00"),
                description="Fluoride-free herbal neem toothpaste for fresh breath.",
                is_active=True,
            ),
            "bom": [
                ("RM-TPBS", "0.0880", "3.00"),
                ("RM-NEEM", "0.0080", "2.00"),
                ("RM-FRAG", "0.0040", "2.00"),
                ("RM-TUBE", "1.0000", "1.00"),
                ("RM-CTN", "1.0000", "1.00"),
                ("RM-LBL", "1.0000", "2.00"),
            ],
            "fg_on_hand": Decimal("100.0000"),
            "fg_reorder": Decimal("40.0000"),
        },
        {
            "product": Product(
                sku="GL-TC-100",
                name="Talcum Powder 100g",
                category="Body Care",
                pack_size="100g",
                hsn_code="3304",
                unit_price=Decimal("85.00"),
                description="Cooling fine herbal talcum powder.",
                is_active=True,
            ),
            "bom": [
                ("RM-TALC", "0.0950", "2.50"),
                ("RM-FRAG", "0.0050", "2.00"),
                ("RM-BTL", "1.0000", "1.00"),
                ("RM-CTN", "1.0000", "1.00"),
                ("RM-LBL", "1.0000", "2.00"),
            ],
            "fg_on_hand": Decimal("100.0000"),
            "fg_reorder": Decimal("40.0000"),
        },
    ]

    products_list = [spec["product"] for spec in product_specs]
    db.add_all(products_list)
    db.flush()

    # 3. Recipes (Bill of Materials)
    bom_rows: list[BillOfMaterial] = []
    for spec in product_specs:
        prod: Product = spec["product"]
        for mat_code, qty_str, waste_str in spec["bom"]:
            mat = materials[mat_code]
            bom_rows.append(
                BillOfMaterial(
                    product_id=prod.id,
                    raw_material_id=mat.id,
                    quantity_per_unit=Decimal(qty_str),
                    unit=mat.unit,
                    waste_factor_pct=Decimal(waste_str),
                )
            )
    db.add_all(bom_rows)

    # 4. Demo inventory stock:
    #    - Small order (e.g. 50 Neem Soap / 50 Shampoo) -> FROM_STOCK
    #    - Medium order (200 Shampoo + 100 Neem Soap, 10 din mein) -> CAN_PRODUCE (every weekday)
    #    - Big order (e.g. 2000 Hair Oil or 2000 Shampoo) -> MATERIAL_SHORTAGE -> triggers POs!
    rm_stock_specs = [
        ("RM-COCO", "120.0000", "60.0000", "Oil Store - Bay A"),      # 2000 Hair Oil needs ~350 kg -> short!
        ("RM-ALOE", "80.0000", "40.0000", "Cold Room - Bay B"),       # 2000 Shampoo needs ~165 kg -> short!
        ("RM-NEEM", "25.0000", "10.0000", "Herbal Store - Rack 1"),   # plenty for medium, short for huge orders
        ("RM-SOAP", "110.0000", "40.0000", "Dry Store - Bay C"),
        ("RM-TPBS", "95.0000", "40.0000", "Dry Store - Bay D"),
        ("RM-TALC", "110.0000", "40.0000", "Dry Store - Bay E"),
        ("RM-FRAG", "12.0000", "5.0000", "Essence Cabinet - A1"),
        ("RM-BTL", "650.0000", "300.0000", "Packaging Bay - P1"),     # 2000 Hair Oil needs ~2020 -> short!
        ("RM-TUBE", "550.0000", "200.0000", "Packaging Bay - P2"),
        ("RM-CTN", "850.0000", "300.0000", "Packaging Bay - P3"),     # 2000 Hair Oil needs ~2020 -> short!
        ("RM-LBL", "950.0000", "300.0000", "Packaging Bay - P4"),     # 2000 Hair Oil needs ~2040 -> short!
    ]
    inventory_rows: list[Inventory] = []
    for code, on_hand, reorder, loc in rm_stock_specs:
        inventory_rows.append(
            Inventory(
                item_type="raw_material",
                raw_material_id=materials[code].id,
                product_id=None,
                quantity_on_hand=Decimal(on_hand),
                quantity_reserved=Decimal("0.0000"),
                reorder_level=Decimal(reorder),
                warehouse_location=loc,
            )
        )
    for spec in product_specs:
        prod = spec["product"]
        inventory_rows.append(
            Inventory(
                item_type="product",
                raw_material_id=None,
                product_id=prod.id,
                quantity_on_hand=spec["fg_on_hand"],
                quantity_reserved=Decimal("0.0000"),
                reorder_level=spec["fg_reorder"],
                warehouse_location="Finished Goods - FG1",
            )
        )
    db.add_all(inventory_rows)

    # 5. Suppliers (3 suppliers per raw material, all .example so no real supplier mail is ever sent)
    suppliers_data = [
        Supplier(
            name="Kerala Agro Oils",
            contact_name="Suresh Nair",
            email="orders@keralaagro.example",
            phone="+91-9800000101",
            city="Kochi",
            reliability_score=Decimal("4.60"),
            payment_terms="Net 30",
        ),
        Supplier(
            name="Deccan Botanicals",
            contact_name="Priya Kulkarni",
            email="sales@deccanbotanicals.example",
            phone="+91-9800000102",
            city="Pune",
            reliability_score=Decimal("4.80"),
            payment_terms="Net 15",
        ),
        Supplier(
            name="Economy Herbs Supply",
            contact_name="Ramesh Gupta",
            email="dispatch@economyherbs.example",
            phone="+91-9800000103",
            city="Indore",
            reliability_score=Decimal("3.70"),
            payment_terms="Advance 50%",
        ),
        Supplier(
            name="Sahyadri Aroma Labs",
            contact_name="Neha Joshi",
            email="orders@sahyadriaroma.example",
            phone="+91-9800000104",
            city="Nashik",
            reliability_score=Decimal("4.75"),
            payment_terms="Net 30",
        ),
        Supplier(
            name="Prime Pack Containers",
            contact_name="Ankit Desai",
            email="sales@primepack.example",
            phone="+91-9800000105",
            city="Mumbai",
            reliability_score=Decimal("4.55"),
            payment_terms="Net 30",
        ),
        Supplier(
            name="Budget Plastics & Print",
            contact_name="Vikram Shah",
            email="orders@budgetpack.example",
            phone="+91-9800000106",
            city="Ahmedabad",
            reliability_score=Decimal("3.85"),
            payment_terms="Net 15",
        ),
        Supplier(
            name="RapidPack Solutions",
            contact_name="Kiran Patil",
            email="fast@rapidpack.example",
            phone="+91-9800000107",
            city="Pune",
            reliability_score=Decimal("4.90"),
            payment_terms="Net 15",
        ),
        Supplier(
            name="Apex Soap & Paste Co.",
            contact_name="Meera Iyer",
            email="orders@apexbases.example",
            phone="+91-9800000108",
            city="Bengaluru",
            reliability_score=Decimal("4.65"),
            payment_terms="Net 30",
        ),
        Supplier(
            name="ValueChem Traders",
            contact_name="Manoj Verma",
            email="sales@valuechem.example",
            phone="+91-9800000109",
            city="Surat",
            reliability_score=Decimal("3.65"),
            payment_terms="Advance 50%",
        ),
    ]
    db.add_all(suppliers_data)
    db.flush()
    sup = {s.name: s for s in suppliers_data}

    # Note: Economy Herbs Supply / Budget Plastics / ValueChem are cheapest but slower (8–12 days),
    # so on tight large orders the cheapest supplier gets rejected in favor of faster reliable options!
    sm_specs = [
        # Coconut Oil
        ("RM-COCO", "Economy Herbs Supply", "195.00", 12, "50.0000", False),
        ("RM-COCO", "Kerala Agro Oils", "220.00", 4, "40.0000", True),
        ("RM-COCO", "Deccan Botanicals", "235.00", 2, "25.0000", False),
        # Aloe Vera
        ("RM-ALOE", "Economy Herbs Supply", "140.00", 11, "40.0000", False),
        ("RM-ALOE", "Kerala Agro Oils", "165.00", 4, "30.0000", False),
        ("RM-ALOE", "Deccan Botanicals", "175.00", 2, "20.0000", True),
        # Neem Extract
        ("RM-NEEM", "Economy Herbs Supply", "480.00", 10, "10.0000", False),
        ("RM-NEEM", "Deccan Botanicals", "540.00", 3, "5.0000", True),
        ("RM-NEEM", "Sahyadri Aroma Labs", "590.00", 2, "5.0000", False),
        # Soap Base
        ("RM-SOAP", "ValueChem Traders", "110.00", 10, "50.0000", False),
        ("RM-SOAP", "Apex Soap & Paste Co.", "128.00", 3, "30.0000", True),
        ("RM-SOAP", "Deccan Botanicals", "138.00", 2, "25.0000", False),
        # Toothpaste Base
        ("RM-TPBS", "ValueChem Traders", "130.00", 10, "50.0000", False),
        ("RM-TPBS", "Apex Soap & Paste Co.", "148.00", 3, "30.0000", True),
        ("RM-TPBS", "Deccan Botanicals", "158.00", 2, "25.0000", False),
        # Talc
        ("RM-TALC", "ValueChem Traders", "42.00", 9, "50.0000", False),
        ("RM-TALC", "Apex Soap & Paste Co.", "52.00", 3, "30.0000", True),
        ("RM-TALC", "Kerala Agro Oils", "58.00", 2, "25.0000", False),
        # Herbal Fragrance
        ("RM-FRAG", "Economy Herbs Supply", "880.00", 11, "5.0000", False),
        ("RM-FRAG", "Sahyadri Aroma Labs", "980.00", 2, "3.0000", True),
        ("RM-FRAG", "Deccan Botanicals", "1050.00", 3, "2.0000", False),
        # Bottles
        ("RM-BTL", "Budget Plastics & Print", "8.50", 11, "500.0000", False),
        ("RM-BTL", "Prime Pack Containers", "10.20", 4, "300.0000", True),
        ("RM-BTL", "RapidPack Solutions", "11.50", 2, "200.0000", False),
        # Tubes
        ("RM-TUBE", "Budget Plastics & Print", "6.20", 10, "500.0000", False),
        ("RM-TUBE", "Prime Pack Containers", "7.40", 4, "300.0000", True),
        ("RM-TUBE", "RapidPack Solutions", "8.20", 2, "200.0000", False),
        # Cartons
        ("RM-CTN", "Budget Plastics & Print", "4.20", 10, "500.0000", False),
        ("RM-CTN", "Prime Pack Containers", "5.10", 3, "300.0000", False),
        ("RM-CTN", "RapidPack Solutions", "5.60", 2, "200.0000", True),
        # Labels
        ("RM-LBL", "Budget Plastics & Print", "1.40", 9, "500.0000", False),
        ("RM-LBL", "Prime Pack Containers", "1.85", 3, "300.0000", False),
        ("RM-LBL", "RapidPack Solutions", "2.10", 1, "200.0000", True),
    ]
    sm_rows = [
        SupplierMaterial(
            supplier_id=sup[sup_name].id,
            raw_material_id=materials[mat_code].id,
            unit_cost=Decimal(cost),
            lead_time_days=lead,
            min_order_qty=Decimal(moq),
            is_preferred=pref,
        )
        for mat_code, sup_name, cost, lead, moq, pref in sm_specs
    ]
    db.add_all(sm_rows)

    # 6. Machines (Mixing -> Filling -> Packing)
    machines_data = [
        Machine(
            code="MCH-MIX-01",
            name="Mixing Vat",
            machine_type="mixing",
            daily_capacity_units=2000,
            capacity_unit="units",
            setup_time_minutes=30,
            status="operational",
        ),
        Machine(
            code="MCH-FILL-01",
            name="Filling & Moulding Line",
            machine_type="filling",
            daily_capacity_units=1500,
            capacity_unit="units",
            setup_time_minutes=45,
            status="operational",
        ),
        Machine(
            code="MCH-PACK-01",
            name="Packing & Labelling Line",
            machine_type="packing",
            daily_capacity_units=2500,
            capacity_unit="units",
            setup_time_minutes=20,
            status="operational",
        ),
    ]
    db.add_all(machines_data)
    db.flush()

    routing_rows: list[ProductRouting] = []
    for prod in products_list:
        for seq, machine in enumerate(machines_data, start=1):
            routing_rows.append(
                ProductRouting(product_id=prod.id, machine_id=machine.id, sequence=seq)
            )
    db.add_all(routing_rows)

    db.commit()
    return True
