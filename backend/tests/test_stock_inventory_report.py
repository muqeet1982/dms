"""
Owner, 13 Dec 2026 (his "Inventory Required" sheet): "Report Name: Stock Inventory. Columns: Category, Item Code, Product
Name, Unit, Qty — also update pdf, excel and print." The category is written once over its products, as the sheet merges it.
"""
import io
from decimal import Decimal as D

import pytest

from apps.core.tenancy import tenant_context

from .conftest import seed_basic

pytestmark = pytest.mark.django_db


def _seed(tenant):
    from apps.catalog.models import Category, UnitOfMeasure
    from apps.catalog.services import ProductService
    from apps.inventory.models import Warehouse
    from apps.inventory.services import StockService

    wh, _sup, _v, _cust = seed_basic(tenant)
    with tenant_context(tenant, tenant.owner):
        pc = UnitOfMeasure.objects.get(code="PC")
        # "Zeta Care" comes first in the price list, so it leads, although Alpha comes first in the alphabet
        zeta, alpha = Category.objects.create(name="Zeta Care"), Category.objects.create(name="Alpha Styling")
        made = {}
        for code, name, cat, unit in (("21803", "Essential Shampoo - 1000 ML", zeta, "1L"), ("21817", "Essential Conditioner - 250 ML", zeta, "250ml"),
                                      ("21853", "Matte Measure - 100 ML", alpha, "100ml"), ("21899", "Old Lotion - 75 ML", zeta, "75ml")):
            made[code] = ProductService.create_product(tenant, {"item_code": code, "name": name, "category": cat, "unit_size": unit, "base_uom": pc,
                                                                "cost_price": D("100"), "sale_price": D("150")}).variants.first()
        StockService.move(warehouse=wh, variant=made["21817"], qty=D("12"), movement_type="opening", unit_cost=D("100"))
        other = Warehouse.objects.create(code="SHOP", name="Shop", type="main")
        StockService.move(warehouse=other, variant=made["21817"], qty=D("3"), movement_type="opening", unit_cost=D("100"))
        old = made["21899"].product
        old.status = "inactive"
        old.save(update_fields=["status"])
    return wh, other, zeta, made


def test_stock_inventory_columns_order_and_zero_stock(api, tenant):
    wh, other, zeta, made = _seed(tenant)
    data = api.get("/api/v1/reports/stock_inventory").data
    assert data["columns"] == ["category", "item_code", "product", "unit", "qty", "awaiting"]
    assert [data["column_labels"][c] for c in data["columns"]] == ["Category", "Item Code", "Product Name", "Unit", "Qty", "Issued, Awaiting Delivery"]
    mine = [r for r in data["rows"] if r["item_code"] in made]
    assert [r["item_code"] for r in mine] == ["21803", "21817", "21899", "21853"], "price-list order, the inactive last in its category"
    by = {r["item_code"]: r for r in mine}
    assert D(by["21803"]["qty"]) == 0, "a product with no stock is listed at 0"
    assert D(by["21817"]["qty"]) == 15 and by["21817"]["unit"] == "250ml" and by["21817"]["category"] == "Zeta Care"
    assert by["21899"]["status"] == "Inactive" and by["21803"]["status"] == ""
    assert data["tags"] == {"product": "status"} and data["merge_down"] == ["category"]
    # one warehouse, and one category
    one = {r["item_code"]: r for r in api.get("/api/v1/reports/stock_inventory", {"warehouse": str(other.id)}).data["rows"]}
    assert D(one["21817"]["qty"]) == 3 and D(one["21803"]["qty"]) == 0
    only = api.get("/api/v1/reports/stock_inventory", {"category": str(zeta.id)}).data["rows"]
    assert {r["category"] for r in only} == {"Zeta Care"} and len(only) == 3


def test_stock_inventory_files(api, tenant):
    from openpyxl import load_workbook

    _seed(tenant)
    csv = api.get("/api/v1/reports/stock_inventory", {"format": "csv"}).content.decode("utf-8-sig").splitlines()
    assert csv[0] == 'Category,Item Code,Product Name,Unit,Qty,"Issued, Awaiting Delivery"'
    assert any(line.startswith("Zeta Care,21899,Old Lotion - 75 ML (Inactive),75ml,") for line in csv), "the tag is written after the name"
    assert sum(line.startswith("Zeta Care,") for line in csv) == 3, "a CSV repeats the category on every row"

    xlsx = load_workbook(io.BytesIO(api.get("/api/v1/reports/stock_inventory", {"format": "xlsx"}).content)).active
    heads = [c.value for c in xlsx[1]]
    assert heads == ["Category", "Item Code", "Product Name", "Unit", "Qty", "Issued, Awaiting Delivery"]
    codes = {xlsx.cell(row=i, column=2).value: i for i in range(2, xlsx.max_row + 1)}
    assert codes["21803"] and xlsx.cell(row=codes["21803"], column=2).data_type == "s", "the item code stays text"
    merged = [str(m) for m in xlsx.merged_cells.ranges]
    assert f"A{codes['21803']}:A{codes['21899']}" in merged, "the category is one merged cell over its three products"
    assert xlsx.cell(row=codes["21803"], column=1).value == "Zeta Care"

    for fmt in ("pdf",):
        resp = api.get("/api/v1/reports/stock_inventory", {"format": fmt})
        assert resp.status_code == 200 and resp.content.startswith(b"%PDF-")
    # the Columns switch: the file without the category, nothing left to merge
    hidden = api.get("/api/v1/reports/stock_inventory", {"format": "xlsx", "hide_columns": "category"})
    sheet = load_workbook(io.BytesIO(hidden.content)).active
    assert [c.value for c in sheet[1]] == ["Item Code", "Product Name", "Unit", "Qty", "Issued, Awaiting Delivery"] and not sheet.merged_cells.ranges
    assert api.get("/api/v1/reports/stock_inventory", {"format": "pdf", "hide_columns": "category"}).status_code == 200


def test_pdf_writes_the_category_once(tenant):
    """The PDF's rows: the category on its first product only, no line under it until its last."""
    from unittest import mock

    from apps.reports import exporters

    result = {"columns": ["category", "product"], "rows": [{"category": "A", "product": "x"}, {"category": "A", "product": "y"}, {"category": "B", "product": "z"}],
              "merge_down": ["category"], "column_labels": {"category": "Category", "product": "Product Name"}}
    seen = {}
    with mock.patch("django.template.loader.render_to_string", side_effect=lambda name, ctx: seen.update(ctx) or "<html></html>"):
        exporters.to_pdf(result, "Stock Inventory", tenant)
    assert [r["cells"] for r in seen["rows"]] == [["A", "x"], ["", "y"], ["B", "z"]]
    assert [r["open"] for r in seen["rows"]] == [[0], [], []]


def test_stock_valuation_keeps_its_status_column(api, tenant):
    """A report whose file has the tag's own column (Stock valuation's Status) does not also write it after the name."""
    _seed(tenant)
    csv = api.get("/api/v1/reports/stock_valuation", {"format": "csv"}).content.decode("utf-8-sig")
    assert "Status" in csv.splitlines()[0] and "(Inactive)" not in csv and "Inactive" in csv


def test_stock_inventory_product_filter(api, tenant):
    """Owner, 2 Jan 2027: "Stock Inventory report also give searchable dropdown" — one or several products."""
    wh, other, zeta, made = _seed(tenant)
    report = next(r for r in api.get("/api/v1/reports").data if r["key"] == "stock_inventory")
    assert {"name": "product", "type": "variant", "label": "Product", "multi": True} in report["params"]
    rows = api.get("/api/v1/reports/stock_inventory", {"product": f"{made['21817'].id},{made['21853'].id}"}).data["rows"]
    assert sorted(r["item_code"] for r in rows) == ["21817", "21853"]
    assert D(next(r for r in rows if r["item_code"] == "21817")["qty"]) == 15
