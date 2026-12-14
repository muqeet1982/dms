"""
Owner, 14 Dec 2026, NO. 7.31 MEDIUM GOLDEN BLOND showed 0 while 36 sat in the warehouse: 37 had gone out on load forms and
no trip had taken them yet. "update stock report of item like these and show the quantity as well which are not delivered
... it should say stock available 0 but issued but not delivered yet 37 but better wording" and "when click on 37 show on
modal complete detail".

Issued, Awaiting Delivery: the delivery notes' lines whose goods have left the warehouse and are not with the shop yet.
"""
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from apps.core.tenancy import tenant_context

from .conftest import issue_order, seed_basic

pytestmark = pytest.mark.django_db


@pytest.fixture
def w(tenant):
    from apps.delivery.models import Driver, Vehicle

    wh, _s, v, cust = seed_basic(tenant)
    with tenant_context(tenant, tenant.owner):
        driver, vehicle = Driver.objects.create(name="Akram", phone="03001234567"), Vehicle.objects.create(reg_no="LEB-1")
    return SimpleNamespace(wh=wh, v=v, cust=cust, driver=driver, vehicle=vehicle, tenant=tenant)


def _issued(api, w, qty="100", invoice=True):
    o = api.post("/api/v1/sales-orders", {"customer": str(w.cust.id), "warehouse": str(w.wh.id), "confirm": True, "lines": [{"variant": str(w.v.id), "qty": qty}]}, format="json").data
    issue_order(api, o["id"])
    inv = None
    if invoice:
        r = api.post(f"/api/v1/sales-orders/{o['id']}/invoice", {"post": True}, format="json")
        assert r.status_code in (200, 201), r.content
        inv = r.data[0]
    return o, inv


def _rows(data):
    return data["results"] if isinstance(data, dict) else data


def _report(api, key, **params):
    return api.get(f"/api/v1/reports/{key}", params).data


def test_all_stock_issued_reads_available_0_and_awaiting_delivery(api, w):
    o, inv = _issued(api, w)

    rows = [r for r in _rows(api.get("/api/v1/inventory/stock").data) if str(r["variant"]) == str(w.v.id)]
    assert len(rows) == 1, "the row stays in the list with nothing left on hand"
    r = rows[0]
    assert (D(r["qty_on_hand"]), D(r["qty_available"]), D(r["qty_awaiting_delivery"])) == (0, 0, 100)

    labels = {c["key"]: c["label"] for c in api.get("/api/v1/inventory/stock/export", {"format": "columns"}).json()["columns"]}
    assert labels["qty_awaiting_delivery"] == "Issued, Awaiting Delivery"
    csv = api.get("/api/v1/inventory/stock/export", {"format": "csv"}).content.decode("utf-8-sig").splitlines()
    assert "Issued, Awaiting Delivery" in csv[0] and any(",100" in line for line in csv[1:])

    summary = [x for x in api.get("/api/v1/inventory/stock/summary").data if x["variant_id"] == str(w.v.id)][0]
    assert D(summary["awaiting_delivery"]) == 100 and D(summary["in_stock"]) == 0

    inv_rep = _report(api, "stock_inventory")
    assert inv_rep["columns"][-1] == "awaiting" and inv_rep["column_labels"]["awaiting"] == "Issued, Awaiting Delivery"
    mine = [x for x in inv_rep["rows"] if x["variant_id"] == str(w.v.id)][0]
    assert (D(mine["qty"]), D(mine["awaiting"])) == (0, 100) and inv_rep["popups"]["awaiting"]["kind"] == "awaiting_delivery"

    summ = _report(api, "stock_summary")
    row = [x for x in summ["rows"] if x["variant_id"] == str(w.v.id)][0]
    assert D(row["dispatched"]) == 100 and summ["column_labels"]["dispatched"] == "Issued, Awaiting Delivery"

    assert api.get("/api/v1/dashboard").data["stock"]["out"]["units"] == "100", "the dashboard counts the same"


def test_the_popup_names_every_order_behind_the_figure(api, w):
    o, inv = _issued(api, w, qty="60")
    o2, _ = _issued(api, w, qty="40", invoice=False)

    d = api.get("/api/v1/inventory/stock/awaiting-delivery", {"variant": str(w.v.id), "warehouse": str(w.wh.id), "batch": "none"}).data
    assert D(d["total"]) == 100 and d["orders"] == 2 and len(d["rows"]) == 2
    first = d["rows"][0]
    assert first["order"] == o["number"] and D(first["qty"]) == 60 and first["customer"] == "Salon One"
    assert first["load_form"] and first["load_form_status"] == "Issued" and first["delivery_status"] == "Issued"
    assert first["invoice"] == inv["number"] and first["invoice_status"] == "Posted" and D(first["invoice_due"]) > 0
    assert first["trip"] == "" and first["days_waiting"] == 0
    second = d["rows"][1]
    assert second["order"] == o2["number"] and second["invoice"] == "", "no invoice yet"
    # every product (the dashboard's figure) names the product on each row
    every = api.get("/api/v1/inventory/stock/awaiting-delivery").data
    assert D(every["total"]) == 100 and every["rows"][0]["product"] == "Colour 7.1"


def test_on_a_trip_it_still_waits_and_once_delivered_it_is_gone(api, w):
    o, inv = _issued(api, w, qty="5")
    t = api.post("/api/v1/trips", {"warehouse": str(w.wh.id), "driver": str(w.driver.id), "vehicle": str(w.vehicle.id), "delivery_rep": str(w.tenant.owner.id), "order_ids": [o["id"]]}, format="json").data
    assert api.post(f"/api/v1/trips/{t['id']}/start", {}, format="json").status_code == 200
    d = api.get("/api/v1/inventory/stock/awaiting-delivery", {"variant": str(w.v.id)}).data
    assert D(d["total"]) == 5 and d["rows"][0]["trip"] == t["number"] and d["rows"][0]["driver"] == "Akram"

    note = _rows(api.get("/api/v1/delivery-notes", {"order": o["id"]}).data)[0]
    assert api.post(f"/api/v1/delivery-notes/{note['id']}/deliver", {"receiver_name": "Shop"}, format="json").status_code == 200
    assert D(api.get("/api/v1/inventory/stock/awaiting-delivery", {"variant": str(w.v.id)}).data["total"]) == 0
    r = [x for x in _rows(api.get("/api/v1/inventory/stock").data) if str(x["variant"]) == str(w.v.id)][0]
    assert (D(r["qty_on_hand"]), D(r["qty_awaiting_delivery"])) == (95, 0)


def test_each_stock_row_counts_its_own_warehouse_once(api, w):
    """Stock summary gave every row of a product the product's whole figure: two warehouses read it twice."""
    from apps.inventory.models import Warehouse
    from apps.inventory.services import StockService

    with tenant_context(w.tenant, w.tenant.owner):
        other = Warehouse.objects.create(code="SEC", name="Second", type="main")
        StockService.move(warehouse=other, variant=w.v, qty=D("10"), movement_type="opening", unit_cost=D("100"))
    _issued(api, w, qty="5")
    rows = {x["warehouse"]: D(x["dispatched"]) for x in _report(api, "stock_summary")["rows"] if x["variant_id"] == str(w.v.id)}
    assert rows == {"Main": 5, "Second": 0}
    level = {x["warehouse_name"]: D(x["qty_awaiting_delivery"]) for x in _rows(api.get("/api/v1/inventory/stock").data) if str(x["variant"]) == str(w.v.id)}
    assert level == {"Main": 5, "Second": 0}
    assert D(api.get("/api/v1/inventory/stock/awaiting-delivery", {"variant": str(w.v.id), "warehouse": str(other.id)}).data["total"]) == 0
