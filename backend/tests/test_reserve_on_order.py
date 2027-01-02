"""Reserve on order, out on load (owner, 2 Jan 2027): a saved order holds its stock before the office confirms it, so a
second rep ordering the same last pieces is stopped at save, in the shop."""
from decimal import Decimal

import pytest

from apps.core.tenancy import tenant_context

from .conftest import issue_order, seed_basic

pytestmark = pytest.mark.django_db


def held(v, wh):
    from apps.inventory.services import StockService

    return StockService.on_hand(v, wh)


def test_a_saved_order_holds_its_stock_and_the_next_order_is_stopped(api, tenant):
    wh, _sup, v, cust = seed_basic(tenant)  # 100 on hand
    a = api.post("/api/v1/sales-orders", {"customer": str(cust.id), "warehouse": str(wh.id), "lines": [{"variant": str(v.id), "qty": "100"}]}, format="json")
    assert a.status_code == 201 and a.data["status"] == "submitted", a.content
    with tenant_context(tenant):
        assert held(v, wh) == (Decimal("100"), Decimal("100"))
    b = api.post("/api/v1/sales-orders", {"customer": str(cust.id), "warehouse": str(wh.id), "lines": [{"variant": str(v.id), "qty": "1"}]}, format="json")
    assert b.status_code == 400 and b.data["type"] == "out_of_stock", b.content

    # the first order cut to 60: its hold follows the edit, and 40 are free for the next one
    r = api.patch(f"/api/v1/sales-orders/{a.data['id']}", {"lines": [{"variant": str(v.id), "qty": "60"}]}, format="json")
    assert r.status_code == 200, r.content
    with tenant_context(tenant):
        assert held(v, wh)[1] == Decimal("60")
    b = api.post("/api/v1/sales-orders", {"customer": str(cust.id), "warehouse": str(wh.id), "lines": [{"variant": str(v.id), "qty": "41"}]}, format="json")
    assert b.status_code == 400 and b.data["detail"] == f"Only 40 of {v.name} in stock. You ordered 41.", b.content
    b = api.post("/api/v1/sales-orders", {"customer": str(cust.id), "warehouse": str(wh.id), "lines": [{"variant": str(v.id), "qty": "40"}]}, format="json")
    assert b.status_code == 201, b.content

    # cancelling lets go; confirming holds no more than once; issuing takes it out
    assert api.post(f"/api/v1/sales-orders/{a.data['id']}/cancel", {"reason": "shop changed its mind"}, format="json").status_code == 200
    with tenant_context(tenant):
        assert held(v, wh) == (Decimal("100"), Decimal("40"))
    c = api.post(f"/api/v1/sales-orders/{b.data['id']}/confirm", {}, format="json")
    assert c.status_code == 200 and c.data["status"] == "confirmed", c.content
    with tenant_context(tenant):
        assert held(v, wh) == (Decimal("100"), Decimal("40"))
    issue_order(api, b.data["id"])
    with tenant_context(tenant):
        assert held(v, wh) == (Decimal("60"), Decimal("0"))


def test_a_rep_edit_moves_the_hold_and_leaves_nothing_behind(api, tenant):
    from apps.sales.models import StockReservation
    from apps.sales.services import OrderService

    wh, _sup, v, cust = seed_basic(tenant)
    with tenant_context(tenant):
        o = OrderService.create(customer=cust, lines=[{"variant": v, "qty": Decimal("30")}], source="rep_app", warehouse=wh, payment_mode="cash")
        assert held(v, wh)[1] == Decimal("30")
        OrderService.edit_by_rep(o, lines=[{"variant": v, "qty": Decimal("10")}])
        assert held(v, wh)[1] == Decimal("10")
        assert sum(r.qty for r in StockReservation.objects.filter(released=False)) == Decimal("10")
        OrderService.reject(o, "duplicate")
        assert held(v, wh)[1] == Decimal("0")


def test_switched_off_the_order_holds_only_from_confirm(api, tenant):
    tenant.settings = {**(tenant.settings or {}), "reserve_stock_on_order": False}
    tenant.save(update_fields=["settings"])
    wh, _sup, v, cust = seed_basic(tenant)
    a = api.post("/api/v1/sales-orders", {"customer": str(cust.id), "warehouse": str(wh.id), "lines": [{"variant": str(v.id), "qty": "70"}]}, format="json")
    assert a.status_code == 201, a.content
    with tenant_context(tenant):
        assert held(v, wh)[1] == Decimal("0")
    assert api.post(f"/api/v1/sales-orders/{a.data['id']}/confirm", {}, format="json").data["status"] == "confirmed"
    with tenant_context(tenant):
        assert held(v, wh)[1] == Decimal("70")


def test_issued_short_the_rest_lets_go_of_its_hold(api, tenant):
    wh, _sup, v, cust = seed_basic(tenant)
    o = api.post("/api/v1/sales-orders", {"customer": str(cust.id), "warehouse": str(wh.id), "confirm": True, "lines": [{"variant": str(v.id), "qty": "50"}]}, format="json")
    assert o.status_code == 201 and o.data["status"] == "confirmed", o.content
    pl = api.post(f"/api/v1/sales-orders/{o.data['id']}/load-form", {"send": True}, format="json")
    assert pl.status_code == 201, pl.content
    r = api.post(f"/api/v1/pick-lists/{pl.data['id']}/issue", {"issues": [{"line_id": l["id"], "qty_issued": "30"} for l in pl.data["lines"]]}, format="json")
    assert r.status_code == 200, r.content
    with tenant_context(tenant):
        assert held(v, wh) == (Decimal("70"), Decimal("0"))
