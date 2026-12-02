"""
Owner, 2 Dec 2026: stock ageing and expiry show the product with its Item Code and UPC under it and a product filter;
ageing shows the days in stock with the date under them; Valuation moves to Reports as Stock by batch; Batches & expiry
shows the product's whole stock and what has no batch; the invoice list filters by sales person.
"""
from datetime import timedelta
from decimal import Decimal as D

import pytest
from django.utils import timezone

from apps.core.tenancy import tenant_context

from .conftest import seed_basic

pytestmark = pytest.mark.django_db


@pytest.fixture
def stock(tenant):
    from apps.catalog.models import Product
    from apps.inventory.models import Batch
    from apps.inventory.services import StockService

    wh, _s, v, _c = seed_basic(tenant)
    with tenant_context(tenant, tenant.owner):
        Product.objects.filter(pk=v.product_id).update(item_code="62003", upc="8710447")
        b1 = Batch.objects.create(variant=v, batch_no="L-OLD", expiry_date=timezone.localdate() + timedelta(days=40))
        b2 = Batch.objects.create(variant=v, batch_no="L-NEW", expiry_date=timezone.localdate() + timedelta(days=400))
        StockService.move(warehouse=wh, variant=v, qty=D("5"), movement_type="grn", unit_cost=D("100"), batch=b1, note="t")
        StockService.move(warehouse=wh, variant=v, qty=D("7"), movement_type="grn", unit_cost=D("100"), batch=b2, note="t")
        StockService.move(warehouse=wh, variant=v, qty=D("3"), movement_type="grn", unit_cost=D("100"), note="no batch")
    return wh, v


def test_ageing_and_expiry_show_the_product_codes_and_filter_by_product(api, tenant, stock):
    wh, v = stock
    a = api.get("/api/v1/reports/stock_ageing", {"variant": str(v.pk)}).data
    assert {r["batch"] for r in a["rows"]} >= {"L-OLD", "L-NEW", "No batch"}
    row = a["rows"][0]
    assert row["codes"] == "Item Code: 62003 · UPC: 8710447" and a["notes"] == {"product": "codes", "days_in_stock": "since"}
    assert row["days_in_stock"] == 0 and row["since"].startswith("since ")
    e = api.get("/api/v1/reports/expiry_report", {"variant": str(v.pk), "days": 90}).data
    assert [r["batch"] for r in e["rows"]] == ["L-OLD"] and e["rows"][0]["upc"] == "8710447"


def test_stock_by_batch_lists_every_batch_and_the_stock_with_none(api, tenant, stock):
    wh, v = stock
    r = api.get("/api/v1/reports/stock_by_batch", {"variant": str(v.pk)}).data
    mine = {x["batch"]: D(x["qty"]) for x in r["rows"]}
    assert mine["L-OLD"] == 5 and mine["L-NEW"] == 7 and mine["No batch"] >= 3
    assert D(r["totals"]["qty"]) == sum(mine.values())


def test_the_batches_page_shows_the_products_whole_stock(api, tenant, stock):
    wh, v = stock
    rows = api.get("/api/v1/inventory/batches", {"variant": str(v.pk), "ordering": "variant__name,expiry_date"}).data["results"]
    assert [b["batch_no"] for b in rows if b["batch_no"].startswith("L-")] == ["L-OLD", "L-NEW"]
    b = rows[0]
    assert D(b["no_batch_qty"]) >= 3 and D(b["product_on_hand"]) >= 15 and b["item_code"] == "62003"


def test_invoices_filter_by_sales_person(api, tenant):
    from apps.partners.models import SupplierRep
    from apps.sales.models import SalesInvoice

    from .conftest import issue_order

    wh, _s, v, cust = seed_basic(tenant)
    with tenant_context(tenant, tenant.owner):
        ali = SupplierRep.objects.create(name="Ali Rep", supplier=_s) if hasattr(SupplierRep, "supplier") else SupplierRep.objects.create(name="Ali Rep")
    o = api.post("/api/v1/sales-orders", {"customer": str(cust.id), "warehouse": str(wh.id), "confirm": True, "rep": str(ali.pk), "lines": [{"variant": str(v.id), "qty": "1"}]}, format="json").data
    issue_order(api, o["id"])
    inv = api.post(f"/api/v1/sales-orders/{o['id']}/invoice", {}, format="json").data[0]
    other = api.post("/api/v1/sales-orders", {"customer": str(cust.id), "warehouse": str(wh.id), "confirm": True, "lines": [{"variant": str(v.id), "qty": "1"}]}, format="json").data
    issue_order(api, other["id"])
    api.post(f"/api/v1/sales-orders/{other['id']}/invoice", {}, format="json")
    got = api.get("/api/v1/invoices", {"sale_person": str(ali.pk)}).data["results"]
    assert [i["number"] for i in got] == [inv["number"]]
    with tenant_context(tenant):
        assert SalesInvoice.objects.count() >= 2
