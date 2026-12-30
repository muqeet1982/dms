"""
Owner, 30 Dec 2026: "try to add purchase return but getting error. find issue and fix. also update account and reports
when do purchase return."
- the screen showed the default warehouse but sent none, so with one warehouse a return could never be saved (screen fix);
- a line names no batch, and most of TDN's stock sits under the batch numbers of its receipts: the return now goes back
  from the batches holding the item (no batch first, then earliest expiry), one line per batch;
- the reports: Purchase register and Supplier-wise purchases take returns off, Returns to supplier says what went back,
  the Stock report has a Purchase Return column of its own (it netted off customer returns before).
"""
from decimal import Decimal as D

import pytest
from django.utils import timezone

from apps.core.tenancy import tenant_context

from .conftest import seed_basic

pytestmark = pytest.mark.django_db


@pytest.fixture
def ready(api, tenant):
    wh, supplier, variant, _ = seed_basic(tenant)  # 100 pcs at 100, no batch
    today = timezone.localdate()
    for no, exp, qty in (("LATE", today.replace(year=today.year + 2), "30"), ("SOON", today.replace(year=today.year + 1), "10")):
        r = api.post("/api/v1/goods-receipts", {"supplier": str(supplier.id), "warehouse": str(wh.id), "post": True,
                                                "lines": [{"variant": str(variant.id), "qty_accepted": qty, "unit_cost": "100", "batch_no": no, "expiry_date": str(exp)}]}, format="json")
        assert r.status_code == 201, r.content
    return {"tenant": tenant, "wh": wh, "supplier": supplier, "variant": variant}


def _return(api, ready, qty, post=True):
    return api.post("/api/v1/purchase-returns", {"supplier": str(ready["supplier"].id), "warehouse": str(ready["wh"].id), "post": post, "reason": "extra on the receipt",
                                                 "lines": [{"variant": str(ready["variant"].id), "batch": None, "qty": qty, "unit_cost": "100"}]}, format="json")


def _levels(ready):
    from apps.inventory.models import StockLevel

    with tenant_context(ready["tenant"], ready["tenant"].owner):
        return {(lv.batch.batch_no if lv.batch else None): lv.qty_on_hand for lv in StockLevel.objects.filter(variant=ready["variant"], warehouse=ready["wh"])}


def test_a_return_with_no_batch_goes_back_from_the_batches_holding_it(api, ready):
    r = _return(api, ready, "115")
    assert r.status_code == 201, r.content
    assert r.data["status"] == "posted" and D(r.data["total"]) == D("11500")
    assert sorted((l["batch_no"], D(l["qty"])) for l in r.data["lines"]) == [("", D("100")), ("LATE", D("5")), ("SOON", D("10"))]
    assert _levels(ready) == {None: D("0"), "LATE": D("25"), "SOON": D("0")}
    assert r.data["journal_number"], "the payable and the stock value come down"


def test_more_than_is_there_says_how_much_is(api, ready):
    r = _return(api, ready, "1000")
    assert r.status_code == 422
    assert "Only 140 of" in r.data["detail"] and "returning 1000" in r.data["detail"]
    assert _levels(ready) == {None: D("100"), "LATE": D("30"), "SOON": D("10")}


def test_the_reports_take_the_return_off(api, ready):
    assert _return(api, ready, "20").status_code == 201
    today = str(timezone.localdate())
    reg = api.get("/api/v1/reports/purchase_register", {"date_from": today, "date_to": today}).data
    ret = [x for x in reg["rows"] if x["type"] == "Purchase Return"]
    assert len(ret) == 1 and D(ret[0]["total"]) == D("-2000")
    cards = {c["label"]: D(c["value"]) for c in reg["summary"]}
    assert cards["Purchase Returns"] == D("2000") and cards["Net Purchases"] == cards["Bills"] - D("2000") == D(reg["totals"]["total"])
    sup = api.get("/api/v1/reports/purchases_by_supplier", {"date_from": today, "date_to": today}).data
    row = next(x for x in sup["rows"] if x["supplier"] == "Maker")
    assert D(row["returns"]) == D("2000") and D(row["net"]) == D(row["total"]) - D("2000")
    back = api.get("/api/v1/reports/returns_to_supplier", {"date_from": today, "date_to": today}).data
    assert [(x["kind"], D(x["qty"]), D(x["total"])) for x in back["rows"]] == [("Stock Return", D("20"), D("2000"))]
    stock = api.get("/api/v1/reports/stock_report", {"date_from": today, "date_to": today}).data
    line = stock["rows"][0]
    assert D(line["preturn_qty"]) == D("20") and D(line["return_qty"]) == 0
    assert D(line["closing_qty"]) == D("120"), "100 opening + 40 bought − 20 sent back"
