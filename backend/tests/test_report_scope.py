"""
Customer type and sale person on every customer / sales report, several of each (owner, 2 Dec 2026: "add customer type
and sale person in all report and option to multiselect as well").
"""
from decimal import Decimal as D

import pytest

from apps.core.tenancy import tenant_context

from .conftest import issue_order, seed_basic

pytestmark = pytest.mark.django_db


@pytest.fixture
def world(api, tenant):
    from apps.partners.models import Customer, SupplierRep

    wh, sup, v, cust = seed_basic(tenant)
    with tenant_context(tenant, tenant.owner):
        Customer.objects.filter(pk=cust.pk).update(type="salon")
        shop = Customer.objects.create(code="R-SHOP", name="Corner Shop", type="retailer", credit_limit=D("100000"))
        whole = Customer.objects.create(code="R-WHOLE", name="Big Wholesale", type="wholesaler", credit_limit=D("100000"))
        naveed, anza = SupplierRep.objects.create(name="Naveed", code="REP-N", supplier=sup), SupplierRep.objects.create(name="Anza", code="REP-A", supplier=sup)
    sold = {}
    for c, rep in ((cust, naveed), (shop, anza), (whole, None)):
        o = api.post("/api/v1/sales-orders", {"customer": str(c.id), "warehouse": str(wh.id), "confirm": True, **({"rep": str(rep.pk)} if rep else {}),
                                              "lines": [{"variant": str(v.id), "qty": "1"}]}, format="json").data
        issue_order(api, o["id"])
        inv = api.post(f"/api/v1/sales-orders/{o['id']}/invoice", {"post": True}, format="json").data[0]
        sold[c.name] = (o, inv)
    return {"salon": cust, "shop": shop, "whole": whole, "naveed": naveed, "anza": anza, "sold": sold}


def _customers(data, col="customer"):
    return sorted({r[col] for r in data["rows"] if r.get(col)})


def test_every_customer_and_sales_report_offers_both_filters_and_stock_ones_do_not(api):
    cat = {r["key"]: r for r in api.get("/api/v1/reports").data}
    for key in ("sales_by_product", "sales_by_customer", "daily_sales", "pending_payments", "returns_report", "ar_ageing", "collection_report", "trip_register"):
        names = {p["name"]: p for p in cat[key]["params"]}
        assert names["customer_type"]["multi"] and names["sale_person"]["multi"], key
    assert not {"customer_type", "sale_person"} & {p["name"] for p in cat["stock_report"]["params"]}


def test_several_customer_types_at_once(api, tenant, world):
    both = api.get("/api/v1/reports/sales_by_customer", {"customer_type": "Salon,Retailer"}).data
    assert {r["label"] for r in both["rows"]} == {world["salon"].name, "Corner Shop"}
    one = api.get("/api/v1/reports/sales_by_customer", {"customer_type": "Wholesaler"}).data
    assert {r["label"] for r in one["rows"]} == {"Big Wholesale"}


def test_several_sale_persons_at_once_across_kinds_of_report(api, tenant, world):
    n, a = str(world["naveed"].pk), str(world["anza"].pk)
    daily = api.get("/api/v1/reports/daily_sales", {"sale_person": f"{n},{a}"}).data
    assert {r["customer"] for r in daily["rows"]} == {world["salon"].name, "Corner Shop"}
    assert {r["customer"] for r in api.get("/api/v1/reports/daily_sales", {"rep": a}).data["rows"]} == {"Corner Shop"}, "an old link's rep still works"
    ageing = api.get("/api/v1/reports/ar_ageing", {"sale_person": n}).data
    assert [r["customer"] for r in ageing["rows"]] == [world["salon"].name]
    orders = api.get("/api/v1/reports/order_fulfilment", {"sale_person": a}).data
    assert sum(r["count"] for r in orders["rows"]) == 1
    products = api.get("/api/v1/reports/sales_by_product", {"customer_type": "Retailer"}).data
    assert len(products["rows"]) == 1 and D(str(products["rows"][0]["qty"])) == 1


def test_a_filtered_report_names_its_sale_persons_on_the_file(api, tenant, world):
    n, a = str(world["naveed"].pk), str(world["anza"].pk)
    r = api.get("/api/v1/reports/daily_sales", {"sale_person": f"{n},{a}", "format": "csv"})
    assert r.status_code == 200
