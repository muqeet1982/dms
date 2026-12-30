"""
Stock count by scanning (owner, 30 Dec 2026): "scan qr or bar code and add qty ... once stock count is done, it should tell
me what is lower than qty and which items are extra", two ways to count (scan and type qty / scan each piece), "without
error or duplicate scan", and "option to cancel or delete or restart count", with Excel and PDF.
"""
from decimal import Decimal as D

import pytest

from apps.core.tenancy import tenant_context

pytestmark = pytest.mark.django_db


def _products(tenant, wh, sup):
    from apps.catalog.models import UnitOfMeasure
    from apps.catalog.services import ProductService
    from apps.inventory.services import StockService

    out = []
    with tenant_context(tenant, tenant.owner):
        pc = UnitOfMeasure.objects.get(code="PC")
        for i, stock in enumerate((D("20"), D("0"), D("7"))):
            p = ProductService.create_product(tenant, {"sku": f"SC-{i}", "name": f"Count Item {i}", "supplier": sup, "base_uom": pc, "cost_price": D("10"), "sale_price": D("15")})
            v = p.variants.first()
            if stock:
                StockService.move(warehouse=wh, variant=v, qty=stock, movement_type="opening", unit_cost=D("10"))
            out.append(v)
    return out


def test_scans_are_saved_once_and_the_result_says_lower_extra_and_not_counted(api, tenant):
    from apps.inventory.models import StockCount, StockMovement
    from apps.inventory.services import StockService

    from .conftest import seed_basic

    wh, sup, v, _c = seed_basic(tenant)          # Colour 7.1: 100 in stock, barcode 1234567890123
    lower, extra, untouched = _products(tenant, wh, sup)   # 20 / 0 / 7 in stock

    r = api.post("/api/v1/inventory/counts", {"warehouse": str(wh.pk), "mode": "each", "type": "full"}, format="json")
    assert r.status_code == 201, r.content
    cid = r.data["id"]
    assert r.data["status"] == "counting" and r.data["mode"] == "each" and r.data["mode_label"] == "Scan Each Piece"
    assert r.data["lines"] == [], "a scanned count takes no copy of the stock at the start"

    url = f"/api/v1/inventory/counts/{cid}/entries"
    batch = [{"client_id": f"s{i}", "variant": str(v.pk), "qty": "1", "kind": "scan", "code": "1234567890123"} for i in range(100)]
    batch += [{"client_id": f"l{i}", "variant": str(lower.pk), "qty": "1", "kind": "scan"} for i in range(17)]
    batch += [{"client_id": "x1", "variant": str(extra.pk), "qty": "3", "kind": "scan", "code": "box"}]
    r = api.post(url, {"entries": batch}, format="json")
    assert r.status_code == 200, r.content
    assert r.data["saved"] == 118 and D(r.data["totals"][str(v.pk)]) == 100
    # the same batch again (the phone lost the answer and sent it twice): nothing is counted twice
    again = api.post(url, {"entries": batch}, format="json")
    assert again.data["saved"] == 0 and D(again.data["totals"][str(lower.pk)]) == 17
    # an undo, and an undo that would go below 0
    assert api.post(url, {"entries": [{"client_id": "u1", "variant": str(lower.pk), "qty": "-1", "kind": "undo"}]}, format="json").status_code == 200
    bad = api.post(url, {"entries": [{"client_id": "u2", "variant": str(extra.pk), "qty": "-5", "kind": "undo"}]}, format="json")
    assert bad.status_code == 400
    assert api.post(url, {"entries": [{"client_id": "z", "variant": str(v.pk), "qty": "-1", "kind": "scan"}]}, format="json").status_code == 400, "a scan never takes away"

    doc = api.get(f"/api/v1/inventory/counts/{cid}").data
    counted = {r["variant"]: D(r["qty"]) for r in doc["counted"]}
    assert counted == {str(v.pk): 100, str(lower.pk): 16, str(extra.pk): 3}
    assert doc["products"] == 3 and D(doc["pieces"]) == 119

    # after Colour 7.1 was counted, 5 went out on a delivery: not a shortage on the shelf the counter saw
    with tenant_context(tenant, tenant.owner):
        StockService.move(warehouse=wh, variant=v, qty=D("-5"), movement_type="sale_dispatch", unit_cost=D("100"))

    r = api.post(f"/api/v1/inventory/counts/{cid}/finish", {}, format="json")
    assert r.status_code == 200, r.content
    assert r.data["status"] == "finished"
    assert r.data["result"]["lower"] == {"products": 1, "qty": "4.000"} or D(r.data["result"]["lower"]["qty"]) == 4
    assert D(r.data["result"]["extra"]["qty"]) == 3 and r.data["result"]["not_counted"]["products"] == 1 and D(r.data["result"]["not_counted"]["qty"]) == 7
    assert r.data["result"]["matched"]["products"] == 1
    assert api.post(url, {"entries": [{"client_id": "late", "variant": str(v.pk), "qty": "1"}]}, format="json").status_code == 409, "a finished count takes no scans"

    rep = api.get("/api/v1/reports/stock_count_result", {"count": cid})
    assert rep.status_code == 200, rep.content
    rows = {x["name"]: x for x in rep.data["rows"]}
    assert rows["Count Item 0"]["result"] == "Lower Than Qty" and D(rows["Count Item 0"]["difference_qty"]) == -4 and D(rows["Count Item 0"]["value"]) == D("-40.00")
    assert rows["Count Item 1"]["result"] == "Extra" and D(rows["Count Item 1"]["difference_qty"]) == 3
    assert rows["Count Item 2"]["result"] == "Not Counted" and rows["Count Item 2"]["counted_qty"] == ""
    seven = rows["Colour 7.1"]
    assert seven["result"] == "Matched" and D(seven["system_qty"]) == 100 and "After counting: -5" in seven["note"] and "Qty now 95" in seven["note"]
    assert [x["result"] for x in rep.data["rows"]] == ["Extra", "Lower Than Qty", "Not Counted", "Matched"], "extra, then less, then match"
    assert [c["label"] for c in rep.data["summary"]] == ["Lower Than Qty", "Extra", "Not Counted", "Matched"]
    only = api.get("/api/v1/reports/stock_count_result", {"count": cid, "show": "Extra"}).data["rows"]
    assert [x["name"] for x in only] == ["Count Item 1"]
    assert api.get("/api/v1/reports/stock_count_result").data["rows"], "with no count picked: the last one finished"
    for fmt in ("xlsx", "pdf"):
        f = api.get("/api/v1/reports/stock_count_result", {"count": cid, "format": fmt})
        assert f.status_code == 200 and len(f.content) > 500, fmt

    # nothing in stock changed
    with tenant_context(tenant, tenant.owner):
        assert not StockMovement.objects.filter(movement_type__in=("adjustment", "count_variance")).exists()

    # continue counting, then start again from 0
    assert api.post(f"/api/v1/inventory/counts/{cid}/reopen", {}, format="json").data["status"] == "counting"
    again = api.post(f"/api/v1/inventory/counts/{cid}/restart", {}, format="json")
    assert again.status_code == 200 and again.data["counted"] == [] and again.data["lines"] == []
    assert api.post(f"/api/v1/inventory/counts/{cid}/finish", {}, format="json").status_code == 400, "nothing counted yet"

    # cancel, then delete
    assert api.post(f"/api/v1/inventory/counts/{cid}/cancel", {}, format="json").data["status"] == "cancelled"
    # Reset brings a cancelled count back, from 0 (the list's Reset button)
    assert api.post(f"/api/v1/inventory/counts/{cid}/restart", {}, format="json").data["status"] == "counting"
    assert api.delete(f"/api/v1/inventory/counts/{cid}").status_code == 204
    assert api.get(f"/api/v1/inventory/counts/{cid}").status_code == 404
    with tenant_context(tenant, tenant.owner):
        StockCount.all_objects.filter(pk=cid).update(deleted_at=None, status="posted")
    assert api.delete(f"/api/v1/inventory/counts/{cid}").status_code == 409, "a count posted to stock stays"


def test_scan_and_type_qty(api, tenant):
    from .conftest import seed_basic

    wh, _sup, v, _c = seed_basic(tenant)
    cid = api.post("/api/v1/inventory/counts", {"warehouse": str(wh.pk), "mode": "qty"}, format="json").data["id"]
    url = f"/api/v1/inventory/counts/{cid}/entries"
    assert api.post(url, {"entries": [{"client_id": "a", "variant": str(v.pk), "qty": "60", "kind": "qty"}, {"client_id": "b", "variant": str(v.pk), "qty": "45", "kind": "qty"}]}, format="json").status_code == 200
    # a scanner fired into the qty box would send a barcode as the qty
    assert api.post(url, {"entries": [{"client_id": "c", "variant": str(v.pk), "qty": "1234567890123", "kind": "qty"}]}, format="json").status_code == 400
    # a correction down to 100
    assert api.post(url, {"entries": [{"client_id": "d", "variant": str(v.pk), "qty": "-5", "kind": "fix"}]}, format="json").status_code == 200
    r = api.post(f"/api/v1/inventory/counts/{cid}/finish", {}, format="json")
    assert r.status_code == 200 and r.data["result"]["matched"]["products"] == 1
    lst = api.get("/api/v1/inventory/counts").data
    row = next(x for x in (lst["results"] if isinstance(lst, dict) else lst) if x["id"] == cid)
    assert row["mode_label"] == "Scan And Type Qty" and D(row["pieces"]) == 100 and "lines" not in row


def test_show_qty_while_counting_is_the_owners_switch(api, tenant):
    """Owner, 30 Dec 2026: counting blind by default; the owner may start a count that shows the software's Qty."""
    from .conftest import seed_basic
    from .test_report_access import _client_with

    wh, _sup, v, _c = seed_basic(tenant)
    blind = api.post("/api/v1/inventory/counts", {"warehouse": str(wh.pk), "mode": "each"}, format="json").data
    assert blind["show_qty"] is False
    assert api.get(f"/api/v1/inventory/counts/{blind['id']}/stock").status_code == 403, "a blind count never sends the Qty"

    shown = api.post("/api/v1/inventory/counts", {"warehouse": str(wh.pk), "mode": "each", "show_qty": True}, format="json")
    assert shown.status_code == 201 and shown.data["show_qty"] is True
    qtys = api.get(f"/api/v1/inventory/counts/{shown.data['id']}/stock").data
    assert D(qtys[str(v.pk)]) == 100

    counter = _client_with(api, tenant, "counter@probe.pk", ["inventory.view_count", "inventory.add_count", "inventory.change_count"])
    refused = counter.post("/api/v1/inventory/counts", {"warehouse": str(wh.pk), "mode": "each", "show_qty": True}, format="json")
    assert refused.status_code == 403 and refused.data["type"] == "owner_only"
    mine = counter.post("/api/v1/inventory/counts", {"warehouse": str(wh.pk), "mode": "each"}, format="json")
    assert mine.status_code == 201, mine.content
    assert counter.patch(f"/api/v1/inventory/counts/{mine.data['id']}", {"show_qty": True}, format="json").status_code == 403
    assert counter.get(f"/api/v1/inventory/counts/{mine.data['id']}/stock").status_code == 403


def test_several_counts_join_into_one(api, tenant):
    """Owner, 30 Dec 2026: "counting done but they did it 6 Stock Counts. make it in one"."""
    from apps.inventory.models import StockCount, StockCountEntry, Warehouse

    from .conftest import seed_basic

    wh, sup, v, _c = seed_basic(tenant)                 # 100 in stock
    lower, extra, untouched = _products(tenant, wh, sup)  # 20 / 0 / 7

    def count(mode, entries):
        r = api.post("/api/v1/inventory/counts", {"warehouse": str(wh.pk), "mode": mode, "type": "full"}, format="json")
        cid = r.data["id"]
        assert api.post(f"/api/v1/inventory/counts/{cid}/entries", {"entries": entries}, format="json").status_code == 200
        return cid

    # two shelves of the same item in two counts, one finished and one still counting
    a = count("qty", [{"client_id": "a1", "variant": str(v.pk), "qty": "60", "kind": "qty"}, {"client_id": "a2", "variant": str(lower.pk), "qty": "17", "kind": "qty"}])
    assert api.post(f"/api/v1/inventory/counts/{a}/finish", {}, format="json").status_code == 200
    b = count("each", [{"client_id": f"b{i}", "variant": str(v.pk), "qty": "1", "kind": "scan"} for i in range(40)]
              + [{"client_id": "x", "variant": str(extra.pk), "qty": "2", "kind": "scan"}])

    look = api.get("/api/v1/inventory/counts/join", {"counts": f"{a},{b}"})
    assert look.status_code == 200, look.content
    assert (look.data["products"], D(look.data["pieces"])) == (3, 119)
    both = look.data["in_more_than_one"]
    assert len(both) == 1 and both[0]["variant"] == str(v.pk) and D(both[0]["total"]) == 100 and [x["qty"] for x in both[0]["counts"]] == ["60.000", "40.000"]

    r = api.post("/api/v1/inventory/counts/join", {"counts": [a, b]}, format="json")
    assert r.status_code == 201, r.content
    new = r.data
    with tenant_context(tenant):
        numbers = [StockCount.objects.get(pk=a).number, StockCount.objects.get(pk=b).number]
    assert new["status"] == "finished" and new["mode"] == "qty" and [x["number"] for x in new["joined_from"]] == numbers
    res = {k: D(str(x["qty"])) for k, x in new["result"].items()}
    assert (res["matched"], res["lower"], res["extra"], res["not_counted"]) == (100, 3, 2, 7), "the two shelves add up to the 100 in stock"
    counted = {x["variant"]: D(x["qty"]) for x in new["counted"]}
    assert counted == {str(v.pk): 100, str(lower.pk): 17, str(extra.pk): 2}
    with tenant_context(tenant):
        olds = sorted(StockCountEntry.objects.filter(count_id__in=[a, b]).values_list("created_at", flat=True))
        copies = StockCountEntry.objects.filter(count_id=new["id"])
        assert copies.count() == 43 and sorted(c.created_at for c in copies) == olds, "each scan keeps the time it was counted"
        for pk in (a, b):
            old = StockCount.objects.get(pk=pk)
            assert (old.status, str(old.joined_into_id)) == ("cancelled", new["id"]) and old.entries.exists()
    assert api.get(f"/api/v1/inventory/counts/{a}").data["joined_into_number"] == new["number"]

    # joined once only; deleting the new count lets them be joined again
    again = api.post("/api/v1/inventory/counts/join", {"counts": [a, b]}, format="json")
    assert again.status_code == 409 and again.data["type"] == "join_again"
    assert api.delete(f"/api/v1/inventory/counts/{new['id']}").status_code == 204
    assert api.get("/api/v1/inventory/counts/join", {"counts": f"{a},{b}"}).status_code == 200

    # one count, or counts of two warehouses, are refused
    assert api.post("/api/v1/inventory/counts/join", {"counts": [a]}, format="json").status_code == 400
    with tenant_context(tenant, tenant.owner):
        other = Warehouse.objects.create(code="W2", name="Other")
    r = api.post("/api/v1/inventory/counts", {"warehouse": str(other.pk), "mode": "qty", "type": "full"}, format="json")
    far = api.post("/api/v1/inventory/counts/join", {"counts": [a, r.data["id"]]}, format="json")
    assert far.status_code == 400 and far.data["type"] == "join_warehouse"
