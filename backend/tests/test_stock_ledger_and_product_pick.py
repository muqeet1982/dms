"""
Owner, 7 Dec 2026: "Stock Ledger report hid. show that and move to all reports" — the side menu's Stock ledger page is a report
of its own name, first in Inventory, every item or one, with Type. And Sales by Product: "add a searchable dropdown for
product and it should be multiselect as well".
"""
from decimal import Decimal as D

import pytest

from apps.core.tenancy import tenant_context

from .conftest import deliver_invoice, issue_order, seed_basic

pytestmark = pytest.mark.django_db


@pytest.fixture
def two(api, tenant):
    """Two products, both sold to one shop; two of the second come back."""
    from apps.catalog.models import UnitOfMeasure
    from apps.catalog.services import ProductService
    from apps.inventory.services import StockService

    wh, sup, v, cust = seed_basic(tenant)
    with tenant_context(tenant, tenant.owner):
        p = ProductService.create_product(tenant, {"sku": "P-2", "name": "Shampoo 500", "supplier": sup, "base_uom": UnitOfMeasure.objects.get(code="PC"),
                                                   "cost_price": D("40"), "sale_price": D("60")})
        w = p.variants.first()
        StockService.move(warehouse=wh, variant=w, qty=D("50"), movement_type="opening", unit_cost=D("40"))
    o = api.post("/api/v1/sales-orders", {"customer": str(cust.id), "warehouse": str(wh.id), "confirm": True, "payment_mode": "cash",
                                          "lines": [{"variant": str(v.id), "qty": "2"}, {"variant": str(w.id), "qty": "5"}]}, format="json").data
    issue_order(api, o["id"])
    inv = api.post(f"/api/v1/sales-orders/{o['id']}/invoice", {"post": True}, format="json").data[0]
    deliver_invoice(api, inv["id"])
    r = api.post("/api/v1/credit-notes", {"customer": str(cust.id), "invoice": inv["id"], "warehouse": str(wh.id), "reason": "returned", "post": True,
                                          "lines": [{"variant": str(w.id), "qty": "2", "restock": True, "condition": "good"}]}, format="json")
    assert r.status_code == 201, r.content
    return {"v": v, "w": w, "wh": wh, "invoice": inv["number"]}


def test_sales_by_product_takes_several_products(api, two):
    v, w = two["v"], two["w"]
    spec = next(r for r in api.get("/api/v1/reports").data if r["key"] == "sales_by_product")
    pick = next(p for p in spec["params"] if p["name"] == "product")
    assert (pick["type"], pick["multi"], pick["label"]) == ("variant", True, "Product")

    every = api.get("/api/v1/reports/sales_by_product").data
    assert sorted(r["label"] for r in every["rows"]) == sorted([v.name, w.name])

    one = api.get("/api/v1/reports/sales_by_product", {"product": str(v.id)}).data
    assert [r["label"] for r in one["rows"]] == [v.name]
    assert D(one["totals"]["returns"]) == 0, "the other product's return stays out"

    shampoo = api.get("/api/v1/reports/sales_by_product", {"product": str(w.id)}).data
    assert D(shampoo["rows"][0]["qty"]) == 3 and D(shampoo["rows"][0]["returns"]) > 0

    both = api.get("/api/v1/reports/sales_by_product", {"product": f"{v.id},{w.id}"}).data
    assert len(both["rows"]) == 2 and both["totals"] == every["totals"]


def test_the_stock_ledger_is_first_in_inventory(api, two):
    inventory = [r for r in api.get("/api/v1/reports").data if r["area"] == "inventory"]
    assert inventory[0]["key"] == "stock_ledger" and inventory[0]["title"] == "Stock ledger"
    assert [p["name"] for p in inventory[0]["params"]] == ["date_from", "date_to", "warehouse", "variant", "type"]


def test_every_item_with_its_own_balance_and_type_narrows_the_rows(api, two):
    v, w = two["v"], two["w"]
    data = api.get("/api/v1/reports/stock_ledger").data
    # owner, 13 Dec 2026: no SKU column; the Item Code and UPC under the product's name (their own columns in a file)
    assert "sku" not in data["columns"] and "item_code" not in data["columns"] and {"name", "value", "balance"} <= set(data["columns"])
    assert data["notes"] == {"name": "codes"} and data["export_columns"][2:5] == ["name", "item_code", "upc"]
    last = {}
    for r in data["rows"]:
        last[r["name"]] = D(r["balance"])
    assert last == {v.name: D("98"), w.name: D("47")}, "each item's own: 100 − 2, and 50 − 5 + 2"
    assert {r["type"] for r in data["rows"]} >= {"Opening", "Sale dispatch", "Sales return"}

    back = api.get("/api/v1/reports/stock_ledger", {"type": "Sales return"}).data
    assert [(r["name"], D(r["qty_in"]), D(r["balance"])) for r in back["rows"]] == [(w.name, D("2"), D("47"))], "the balance counts every movement"
    assert D(back["totals"]["closing"]) == D("145")

    shampoo = api.get("/api/v1/reports/stock_ledger", {"variant": str(w.id)}).data
    assert {r["name"] for r in shampoo["rows"]} == {w.name} and D(shampoo["totals"]["closing"]) == 47


def test_the_stock_ledger_files_carry_the_codes_but_no_sku(api, two):
    from apps.catalog.models import Product

    w = two["w"]
    Product.all_objects.filter(pk=w.product_id).update(item_code="21803", upc="8710447000001")
    row = next(r for r in api.get("/api/v1/reports/stock_ledger", {"variant": str(w.id)}).data["rows"])
    assert row["codes"] == "Item Code: 21803 · UPC: 8710447000001" and "sku" not in row
    csv = api.get("/api/v1/reports/stock_ledger", {"format": "csv", "variant": str(w.id)}).content.decode("utf-8-sig").splitlines()
    assert csv[0].startswith("Date,Warehouse,Product Name,Item Code,UPC,Batch,Type") and "SKU" not in csv[0]
    assert ",21803,8710447000001," in csv[1]
    day = csv[1].split(",")[0]
    assert len(day) == 16 and day[2] == "/" and day[5] == "/" and day[10] == " ", f"a date a person reads, not {day!r}"
    assert api.get("/api/v1/reports/stock_ledger", {"format": "pdf"}).status_code == 200


def test_the_product_search_box_loads_every_product(api, two):
    """The page asks for 2,000 and got 500: TDN had 498 products (16 Dec 2026)."""
    from apps.catalog.views import VariantViewSet

    assert VariantViewSet.pagination_class.max_page_size >= 2000
    assert len(api.get("/api/v1/variants", {"is_active": "true", "page_size": 2000}).data["results"]) == 2


def test_stock_ledger_shows_the_invoice_number(api, tenant, two):
    """Owner, 2 Jan 2027: "Stock ledger give column for invoice number as well" — the sale's bill, the bill a return came back on,
    and the supplier's invoice number on a receipt."""
    from apps.inventory.services import StockService

    with tenant_context(tenant, tenant.owner):
        StockService.move(warehouse=two["wh"], variant=two["w"], qty=D("1"), movement_type="adjustment", unit_cost=D("40"))
    data = api.get("/api/v1/reports/stock_ledger", {"variant": str(two["w"].id)}).data
    assert data["columns"][data["columns"].index("reference") + 1] == "invoice" and data["column_labels"]["invoice"] == "Invoice No"
    by = {r["type"]: r for r in data["rows"]}
    assert by["Sale dispatch"]["invoice"] == two["invoice"]
    assert by["Sales return"]["invoice"] == two["invoice"] and by["Sales return"]["reference"] != two["invoice"]
    assert by["Adjustment"]["invoice"] == "" and by["Opening"]["invoice"] == ""
