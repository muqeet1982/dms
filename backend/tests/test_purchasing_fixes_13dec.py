"""
Owner, 13 Dec 2026 ("Start fixing the open accounting issues? — yes"), purchasing:
- a purchase return left at the day's average cost, so returning dearer goods left the payable owing the difference
  and the stock that stayed carrying it; it now leaves at what it was bought for and the average is worked back;
- a cancelled receipt did the same (its landed share too);
- a receipt whose goods had already gone back could still be cancelled, taking them out twice;
- a bill could be made through the API for goods with no receipt, and a draft bill's receipts could be swapped.
"""
from decimal import Decimal as D

import pytest

from apps.core.tenancy import tenant_context

from .conftest import seed_basic

pytestmark = pytest.mark.django_db


@pytest.fixture
def ready(api, tenant):
    wh, supplier, variant, _ = seed_basic(tenant)  # 100 pcs at 100
    return {"tenant": tenant, "wh": wh, "supplier": supplier, "variant": variant}


def _receive(api, ready, qty="100", cost="120"):
    r = api.post("/api/v1/goods-receipts", {"supplier": str(ready["supplier"].id), "warehouse": str(ready["wh"].id), "post": True,
                                            "lines": [{"variant": str(ready["variant"].id), "qty_accepted": qty, "unit_cost": cost}]}, format="json")
    assert r.status_code == 201, r.content
    return r.data


def _avg(ready):
    with tenant_context(ready["tenant"], ready["tenant"].owner):
        ready["variant"].refresh_from_db()
        return ready["variant"].avg_cost


def test_a_purchase_return_leaves_at_what_it_was_bought_for(api, ready):
    grn = _receive(api, ready)
    assert _avg(ready) == D("110")
    r = api.post("/api/v1/purchase-returns", {"supplier": str(ready["supplier"].id), "warehouse": str(ready["wh"].id), "grn": grn["id"],
                                              "lines": [{"variant": str(ready["variant"].id), "qty": "100"}]}, format="json")
    assert r.status_code == 201, r.content
    posted = api.post(f"/api/v1/purchase-returns/{r.data['id']}/post", {}, format="json")
    assert posted.status_code == 200, posted.content
    assert D(posted.data["total"]) == D("12000"), "the payable comes down by what the goods were billed at, not 100 × 110"
    assert _avg(ready) == D("100"), "the 100 that stayed are the ones bought at 100"


def test_a_cancelled_receipt_unwinds_the_average(api, ready):
    grn = _receive(api, ready)
    assert _avg(ready) == D("110")
    r = api.post(f"/api/v1/goods-receipts/{grn['id']}/cancel", {"reason": "wrong supplier"}, format="json")
    assert r.status_code == 200, r.content
    assert _avg(ready) == D("100")


def test_a_receipt_with_goods_sent_back_cannot_be_cancelled(api, ready):
    grn = _receive(api, ready)
    r = api.post("/api/v1/purchase-returns", {"supplier": str(ready["supplier"].id), "warehouse": str(ready["wh"].id), "grn": grn["id"],
                                              "lines": [{"variant": str(ready["variant"].id), "qty": "10"}]}, format="json")
    assert api.post(f"/api/v1/purchase-returns/{r.data['id']}/post", {}, format="json").status_code == 200
    r = api.post(f"/api/v1/goods-receipts/{grn['id']}/cancel", {"reason": "oops"}, format="json")
    assert r.status_code == 400 and "take them out twice" in str(r.data), r.content


def test_a_bill_for_goods_needs_their_receipt(api, ready):
    r = api.post("/api/v1/purchase-bills", {"supplier": str(ready["supplier"].id), "supplier_invoice_no": "X-1",
                                            "manual_lines": [{"name": "Colour", "qty": "10", "unit_price": "100"}]}, format="json")
    assert r.status_code == 400 and "receive them first" in str(r.data), r.content
    freight = api.post("/api/v1/purchase-bills", {"supplier": str(ready["supplier"].id), "supplier_invoice_no": "X-2", "freight": "500"}, format="json")
    assert freight.status_code == 201, freight.content


def test_a_bills_receipts_cannot_be_swapped(api, ready):
    first, second = _receive(api, ready, "10"), _receive(api, ready, "5")
    bill = api.post("/api/v1/purchase-bills", {"supplier": str(ready["supplier"].id), "supplier_invoice_no": "X-3", "grns": [first["id"]]}, format="json")
    assert bill.status_code == 201, bill.content
    r = api.patch(f"/api/v1/purchase-bills/{bill.data['id']}", {"grns": [second["id"]]}, format="json")
    assert r.status_code == 400, r.content
    assert api.patch(f"/api/v1/purchase-bills/{bill.data['id']}", {"notes": "checked"}, format="json").status_code == 200
