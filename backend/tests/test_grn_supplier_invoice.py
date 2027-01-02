"""
The supplier's invoice number on a goods receipt (owner, 2 Jan 2027: "Received Goods ... also need supplier invoice
number and also show in list and view"), and the GRN list's Line Items and Total Qty (3 items of 5 each: 3 and 15).
"""
import pytest

from .test_grn_edit import _approved_order, ready  # noqa: F401  (fixture)

pytestmark = pytest.mark.django_db


def test_the_supplier_invoice_number_is_kept_listed_searched_and_goes_on_the_bill(api, ready):  # noqa: F811
    po = _approved_order(api, ready)
    body = {"warehouse": str(ready["wh"].id), "po": po["id"], "supplier_challan_no": "DC-1", "supplier_invoice_no": "KEU-101671", "post": False,
            "lines": [{"po_line": po["lines"][0]["id"], "variant": po["lines"][0]["variant"], "qty_accepted": "18"},
                      {"po_line": po["lines"][1]["id"], "variant": po["lines"][1]["variant"], "qty_accepted": "24"}]}
    r = api.post("/api/v1/goods-receipts", body, format="json")
    assert r.status_code == 201 and r.data["supplier_invoice_no"] == "KEU-101671", r.content
    g = r.data

    # corrected on the draft
    r = api.patch(f"/api/v1/goods-receipts/{g['id']}", {"supplier_invoice_no": "KEU-101672", "version": g["version"]}, format="json")
    assert r.status_code == 200 and r.data["supplier_invoice_no"] == "KEU-101672", r.content
    assert api.post(f"/api/v1/goods-receipts/{g['id']}/post", {}, format="json").status_code == 200

    rows = api.get("/api/v1/goods-receipts", {"search": "KEU-101672"}).data["results"]
    assert [x["number"] for x in rows] == [g["number"]]
    assert rows[0]["total_qty"] == "42.000" and rows[0]["line_items"] == 2 and rows[0]["supplier_invoice_no"] == "KEU-101672", rows[0]
    cols = {c["key"]: c["label"] for c in api.get("/api/v1/goods-receipts/export", {"format": "columns"}).json()["columns"]}
    assert cols["line_items"] == "Line Items" and cols["total_qty"] == "Total Qty" and cols["supplier_invoice_no"] == "Supplier Invoice No", cols

    flow = api.get(f"/api/v1/purchase-orders/{po['id']}/receiving").data
    assert any(d.get("invoice") == "KEU-101672" for d in flow["deliveries"]), flow
    # and on the Stock ledger's Invoice No (owner, 2 Jan 2027)
    led = api.get("/api/v1/reports/stock_ledger", {"variant": po["lines"][0]["variant"]}).data["rows"]
    assert [r["invoice"] for r in led if r["reference"] == g["number"]] == ["KEU-101672"], led

    # a bill made from the receipt with no number of its own takes the receipt's
    bill = api.post("/api/v1/purchase-bills", {"supplier": str(ready["supplier"].id), "grns": [g["id"]]}, format="json")
    assert bill.status_code == 201 and bill.data["supplier_invoice_no"] == "KEU-101672", bill.content


def test_an_old_posted_billed_grn_takes_its_supplier_invoice_number_later(api, ready):  # noqa: F811
    """Owner, 2 Jan 2027: "Edit Supplier Invoice option for old GRNs" — a reference only: no stock or money moves."""
    po = _approved_order(api, ready)
    body = {"warehouse": str(ready["wh"].id), "po": po["id"], "post": True,
            "lines": [{"po_line": po["lines"][0]["id"], "variant": po["lines"][0]["variant"], "qty_accepted": "6"}]}
    g = api.post("/api/v1/goods-receipts", body, format="json").data
    bill = api.post("/api/v1/purchase-bills", {"supplier": str(ready["supplier"].id), "grns": [g["id"]], "post": True}, format="json")
    assert bill.status_code == 201 and bill.data["supplier_invoice_no"] == "", bill.content
    r = api.post(f"/api/v1/goods-receipts/{g['id']}/supplier-invoice", {"supplier_invoice_no": " KEU-7 "}, format="json")
    assert r.status_code == 200 and r.data["supplier_invoice_no"] == "KEU-7" and r.data["status"] == "posted", r.content
    assert api.get(f"/api/v1/purchase-bills/{bill.data['id']}").data["supplier_invoice_no"] == "KEU-7", "its bill had none, so it takes it"
    assert api.post(f"/api/v1/goods-receipts/{g['id']}/supplier-invoice", {"supplier_invoice_no": "X" * 61}, format="json").status_code == 400


def test_the_grn_list_finds_the_receipts_of_one_product(api, ready):  # noqa: F811
    po = _approved_order(api, ready)
    one = api.post("/api/v1/goods-receipts", {"warehouse": str(ready["wh"].id), "po": po["id"], "post": True,
                                              "lines": [{"po_line": po["lines"][0]["id"], "variant": po["lines"][0]["variant"], "qty_accepted": "6"}]}, format="json").data
    two = api.post("/api/v1/goods-receipts", {"warehouse": str(ready["wh"].id), "po": po["id"], "post": True,
                                              "lines": [{"po_line": po["lines"][1]["id"], "variant": po["lines"][1]["variant"], "qty_accepted": "4"}]}, format="json").data
    found = [x["number"] for x in api.get("/api/v1/goods-receipts", {"variant": str(ready["second"].id)}).data["results"]]
    assert two["number"] in found and one["number"] not in found, found
