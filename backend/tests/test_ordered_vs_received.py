"""
Owner, 16 Dec 2026: "need another report where it shows how much ordered and via po and how much actual received and give
possible filters including searchable dropdown po, searchable dropdown supplier, searchable product and all date like in
others today, yesterday etc."
"""
from decimal import Decimal as D

import pytest

from apps.core.tenancy import tenant_context

from .test_purchase_flow import ready  # noqa: F401 — fixture

pytestmark = pytest.mark.django_db

KEY = "/api/v1/reports/ordered_vs_received"


@pytest.fixture
def other(tenant, ready):  # noqa: F811
    """A second product and a second supplier."""
    from apps.catalog.models import UnitOfMeasure
    from apps.catalog.services import ProductService
    from apps.partners.models import Supplier

    with tenant_context(tenant, tenant.owner):
        p = ProductService.create_product(tenant, {"sku": "P-2", "name": "Shampoo 500", "supplier": ready["supplier"], "base_uom": UnitOfMeasure.objects.get(code="PC"),
                                                   "cost_price": D("40"), "sale_price": D("60")})
        return {"variant": p.variants.first(), "supplier": Supplier.objects.create(name="Second Supplier", code="S-2")}


def _order(api, ready, lines, supplier=None, date=None):  # noqa: F811
    r = api.post("/api/v1/purchase-orders", {"supplier": str((supplier or ready["supplier"]).id), "warehouse": str(ready["wh"].id), **({"date": date} if date else {}),
                                             "lines": [{"variant": str(v.id), "qty": str(q), "unit_price": str(v.product.cost_price)} for v, q in lines]}, format="json")
    assert r.status_code == 201, r.content
    assert api.post(f"/api/v1/purchase-orders/{r.data['id']}/send", {}, format="json").status_code == 200
    return api.get(f"/api/v1/purchase-orders/{r.data['id']}").data


def _receive(api, ready, po, got):  # noqa: F811
    lines = {str(l["variant"]): l["id"] for l in po["lines"]}
    r = api.post("/api/v1/goods-receipts", {"supplier": po["supplier"], "warehouse": str(ready["wh"].id), "po": po["id"], "post": True, "lines": [
        {"po_line": lines[str(v.id)], "variant": str(v.id), "qty_accepted": str(q), "qty_damaged": str(dmg), "batch_no": "B-1", "expiry_date": "2028-12-31"} for v, q, dmg in got]}, format="json")
    assert r.status_code == 201, r.content
    return r.data


def _rows(api, **params):
    data = api.get(KEY, params).data
    return data, {(r["po"], r.get("name")): r for r in data["rows"]}


def _adds_up(r):
    return D(r["qty_ordered"]) + D(r["qty_extra"]) == D(r["qty_received"]) + D(r["qty_to_come"]) + D(r["qty_not_coming"])


def test_ordered_received_and_what_is_left(api, ready, other):  # noqa: F811
    v, w = ready["variant"], other["variant"]
    part = _order(api, ready, [(v, 24), (w, 10)])
    grn = _receive(api, ready, part, [(v, 18, 1)])
    waiting = _order(api, ready, [(w, 5)])
    short = _order(api, ready, [(w, 8)])
    _receive(api, ready, short, [(w, 6, 0)])
    assert api.post(f"/api/v1/purchase-orders/{short['id']}/close-remaining", {"reason": "not available"}, format="json").status_code == 200

    data, rows = _rows(api)
    r = rows[(part["number"], v.name)]
    assert (D(r["qty_ordered"]), D(r["qty_received"]), D(r["qty_to_come"]), D(r["qty_damaged"]), r["status"], r["received_pct"]) == (24, 18, 6, 1, "Partly Received", "75.00")
    assert r["receipts"] == grn["number"] and r["received_on"]
    assert rows[(part["number"], w.name)]["status"] == rows[(waiting["number"], w.name)]["status"] == "Not Received Yet"
    s = rows[(short["number"], w.name)]
    assert (D(s["qty_received"]), D(s["qty_to_come"]), D(s["qty_not_coming"]), s["status"]) == (6, 0, 2, "Received Short")
    assert all(_adds_up(x) for x in data["rows"])
    t = data["totals"]
    assert (t["orders"], D(t["qty_ordered"]), D(t["qty_received"]), D(t["qty_to_come"]), D(t["qty_not_coming"])) == (3, 47, 24, 21, 2)

    whole = api.get(KEY, {"show": "PO Wise"}).data
    by = {x["po"]: x for x in whole["rows"]}
    assert len(by) == 3 and (by[part["number"]]["products"], D(by[part["number"]]["qty_ordered"]), by[part["number"]]["status"]) == (2, 34, "Partly Received")
    assert whole["totals"] == t, "the same totals either way"


def test_every_filter(api, ready, other):  # noqa: F811
    v, w = ready["variant"], other["variant"]
    a = _order(api, ready, [(v, 24), (w, 10)], date="2026-11-03")
    b = _order(api, ready, [(w, 5)], supplier=other["supplier"], date="2026-12-01")
    _receive(api, ready, b, [(w, 5, 0)])
    found = lambda **p: {(r["po"], r["name"]) for r in api.get(KEY, p).data["rows"]}
    everything = {(a["number"], v.name), (a["number"], w.name), (b["number"], w.name)}
    assert found() == everything, "no dates: every order"
    assert found(po=a["id"]) == {(a["number"], v.name), (a["number"], w.name)} and found(po=f"{a['id']},{b['id']}") == everything
    assert found(supplier=str(other["supplier"].id)) == {(b["number"], w.name)}
    assert found(product=str(w.id)) == {(a["number"], w.name), (b["number"], w.name)}
    assert found(date_from="2026-12-01", date_to="2026-12-31") == {(b["number"], w.name)}
    assert found(status="Fully Received") == {(b["number"], w.name)}
    assert found(warehouse=str(ready["wh"].id)) == everything

    spec = next(r for r in api.get("/api/v1/reports").data if r["key"] == "ordered_vs_received")
    kinds = {p["name"]: (p["type"], p.get("multi")) for p in spec["params"]}
    assert (kinds["po"], kinds["supplier"], kinds["product"]) == (("po", True), ("supplier", True), ("variant", True))
    assert {p["name"]: p.get("default") for p in spec["params"]}["date_from"] == "", "opens on All dates, with Today, Yesterday and the rest to pick"
    for fmt in ("csv", "pdf"):
        assert api.get(KEY, {"format": fmt, "po": a["id"]}).status_code == 200


def test_a_receipt_not_tied_to_its_order_line_still_counts(api, tenant, ready, other):  # noqa: F811
    """TDN's first order: 182 receipt lines with no order line, so the order read 3 received of 18,395."""
    from apps.purchasing.models import GoodsReceiptLine, PurchaseOrderLine

    v, w = ready["variant"], other["variant"]
    po = _order(api, ready, [(v, 24)])
    _receive(api, ready, po, [(v, 24, 0)])
    with tenant_context(tenant, None):
        GoodsReceiptLine.objects.filter(grn__po_id=po["id"]).update(po_line=None)
        PurchaseOrderLine.objects.filter(po_id=po["id"]).update(qty_received=D("0"), closed=True)
    r = _rows(api)[1][(po["number"], v.name)]
    assert (D(r["qty_received"]), D(r["qty_not_coming"]), r["status"]) == (24, 0, "Fully Received")
    old = next(x for x in api.get("/api/v1/reports/receipts_by_item").data["rows"] if x["po"] == po["number"])
    assert D(old["received_units"]) == 24 and D(old["pending_units"]) == 0, "the older report reads them too"

    with tenant_context(tenant, None):   # more than ordered, and something never ordered
        line = GoodsReceiptLine.objects.get(grn__po_id=po["id"])
        line.qty_accepted = D("30")
        line.save()
        GoodsReceiptLine.objects.create(tenant=tenant, grn=line.grn, variant=w, qty_accepted=D("4"))
    rows = _rows(api)[1]
    assert (D(rows[(po["number"], v.name)]["qty_extra"]), rows[(po["number"], v.name)]["status"]) == (6, "More Than Ordered")
    extra = rows[(po["number"], w.name)]
    assert (D(extra["qty_ordered"]), D(extra["qty_extra"]), extra["received_pct"], extra["status"]) == (0, 4, "", "More Than Ordered") and _adds_up(extra)


def test_drafts_and_cancelled_orders_stay_out(api, ready):  # noqa: F811
    v = ready["variant"]
    api.post("/api/v1/purchase-orders", {"supplier": str(ready["supplier"].id), "warehouse": str(ready["wh"].id), "lines": [{"variant": str(v.id), "qty": "3", "unit_price": "1"}]}, format="json")
    gone = _order(api, ready, [(v, 9)])
    assert api.post(f"/api/v1/purchase-orders/{gone['id']}/cancel", {"reason": "no"}, format="json").status_code == 200
    assert api.get(KEY).data["rows"] == []
