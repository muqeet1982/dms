"""
Owner, 22 Dec 2026: a customer's refusals are shown when an order is started, the customer takes no new order once
blocked until the owner unblocks, and a cancel at the customer's request is shown but never blocks; the website and the
phone both show it and both are refused. Owner, 2 Jan 2027: "only block customer when last 2 full return. not on partial
and should be 2 in row. if 1 reject and next accepted and 3rd reject then no."
"""
from decimal import Decimal as D

import pytest
from rest_framework.test import APIClient

from apps.core.tenancy import tenant_context

from .test_cash_credit import _post_order, rep_app  # noqa: F401  (rep_app is a fixture)
from .test_refused_at_the_door import _refused_button
from .test_returns_at_delivery import out, stop, w  # noqa: F401  (w is a fixture)

pytestmark = pytest.mark.django_db


def _new_order(api, w):
    return api.post("/api/v1/sales-orders", {"customer": str(w.cust.id), "warehouse": str(w.wh.id), "lines": [{"variant": str(w.v.id), "qty": "1"}]}, format="json")


def _standing(api, w):
    r = api.get(f"/api/v1/customers/{w.cust.id}/refusals")
    assert r.status_code == 200, r.content
    return r.data


def _clerk(tenant):
    from apps.accounts.models import User
    from apps.accounts.services import RoleService, UserService

    with tenant_context(tenant, tenant.owner):
        role = RoleService.create_role(tenant, "Sales Office", ["customers.view_customer", "customers.change_customer", "customers.block_customer", "sales.add_sales_order"])
        UserService.create_tenant_user(tenant, "Clerk", email="clerk@refusals.pk", password="Abcd-1234", roles=[role], warehouses=[])
        User.objects.filter(email="clerk@refusals.pk").update(must_change_password=False)
    c = APIClient()
    login = c.post("/api/v1/auth/login", {"identifier": "clerk@refusals.pk", "password": "Abcd-1234"}, format="json")
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {login.data['access']}", HTTP_X_TENANT_ID=str(tenant.id))
    return c


def test_only_two_full_refusals_in_a_row_block_until_the_owner_unblocks(api, w):
    from apps.core.models import Notification

    _o, _inv, _t, dn = out(api, w)
    assert stop(api, dn, back="1").status_code == 200                 # took 4 of 5, refused 1: a part refusal never counts
    s = _standing(api, w)
    assert (s["part"], s["full"], s["counting"], s["blocked"]) == (1, 0, 0, False), s
    assert "blocks new orders" not in s["message"], s["message"]
    with tenant_context(w.tenant):
        assert Notification.all_objects.filter(type="order.customer_rejected", title__contains="refused part of").exists()

    _o, _inv, _t, dn = out(api, w)
    assert _refused_button(api, dn).status_code == 200               # refused the whole delivery: 1 in a row
    s = _standing(api, w)
    assert (s["full"], s["counting"], s["blocked"]) == (1, 1, False), s
    assert "one more full refusal in a row blocks new orders" in s["message"], s["message"]
    assert _new_order(api, w).status_code == 201, "one full refusal warns, it does not block"

    _o, _inv, _t, dn = out(api, w)
    assert stop(api, dn, back="0").status_code == 200                 # the next one taken: the row is broken
    _o, _inv, _t, dn = out(api, w)
    assert _refused_button(api, dn).status_code == 200               # reject, accept, reject: not blocked
    s = _standing(api, w)
    assert (s["full"], s["counting"], s["blocked"]) == (2, 1, False), s
    assert _new_order(api, w).status_code == 201

    _o, _inv, _t, dn = out(api, w)
    assert _refused_button(api, dn).status_code == 200               # a second full refusal in a row
    s = _standing(api, w)
    assert (s["full"], s["counting"], s["blocked"]) == (3, 2, True), s
    r = _new_order(api, w)
    assert r.status_code == 422 and r.data["type"] == "customer_blocked", r.content
    assert "refused in full, one after the other" in r.data["detail"] and "Only the owner can unblock" in r.data["detail"]
    with tenant_context(w.tenant):
        assert Notification.all_objects.filter(type="customer.order_blocked", user=w.tenant.owner).count() == 1, "the owner hears it once"
    card = api.get("/api/v1/customers/stats").data
    assert (card["blocked"], card["blocked_refusals"]) == (1, 1), "the customer list's Blocked card counts it (owner, 26 Dec 2026)"

    clerk = _clerk(w.tenant)
    no = clerk.post(f"/api/v1/customers/{w.cust.id}/refusals-unblock", {}, format="json")
    assert no.status_code == 403 and "Only the owner" in no.data["detail"], no.content
    r = api.post(f"/api/v1/customers/{w.cust.id}/refusals-unblock", {}, format="json")
    assert r.status_code == 200 and r.data["blocked"] is False and r.data["cleared_at"], r.content
    assert _new_order(api, w).status_code == 201, "unblocked: orders again"
    assert api.get("/api/v1/customers/stats").data["blocked"] == 0
    s = _standing(api, w)
    assert (s["full"], s["part"], s["counting"]) == (3, 1, 0), "the record stays, the count starts again"


def test_orders_made_before_the_block_still_go_out(api, w):
    from .conftest import issue_order

    waiting = api.post("/api/v1/sales-orders", {"customer": str(w.cust.id), "warehouse": str(w.wh.id), "confirm": True, "lines": [{"variant": str(w.v.id), "qty": "1"}]}, format="json").data
    for _ in range(2):
        _o, _inv, _t, dn = out(api, w)
        _refused_button(api, dn)
    assert _standing(api, w)["blocked"]
    issue_order(api, waiting["id"])
    assert api.get(f"/api/v1/sales-orders/{waiting['id']}").data["status"] == "issued", "an order already made carries on"


def test_damaged_goods_back_at_the_door_are_not_a_refusal(api, w):
    _o, _inv, _t, dn = out(api, w)
    assert stop(api, dn, back="1", reason="damaged", condition="damaged").status_code == 200
    s = _standing(api, w)
    assert (s["part"], s["full"], s["message"]) == (0, 0, ""), s


def test_a_cancel_for_the_customer_is_counted_but_never_blocks(api, w):
    for _ in range(3):
        o = _new_order(api, w).data
        r = api.post(f"/api/v1/sales-orders/{o['id']}/cancel", {"reason": "shop closed for a month", "by_customer": True}, format="json")
        assert r.status_code == 200 and r.data["rejection_reason"] == "Customer cancelled: shop closed for a month", r.content
    office = _new_order(api, w).data
    api.post(f"/api/v1/sales-orders/{office['id']}/cancel", {"reason": "typed twice"}, format="json")
    s = _standing(api, w)
    assert (s["cancelled"], s["blocked"]) == (3, False), s
    assert s["message"].endswith("cancelled 3 orders."), s["message"]
    assert _new_order(api, w).status_code == 201


def test_the_report_lists_part_whole_and_cancelled(api, w):
    _o, _inv, _t, dn = out(api, w)
    stop(api, dn, back="1")
    for _ in range(2):
        _o2, _inv2, _t2, dn2 = out(api, w)
        _refused_button(api, dn2)
    o = _new_order(api, w)
    assert o.status_code == 422
    r = api.get("/api/v1/reports/customer_rejections").data
    row = next(x for x in r["rows"] if x["customer_id"] == str(w.cust.id))
    assert (row["rejected"], row["part_refused"], row["cancelled"], row["blocked"]) == (2, 1, 0, "Blocked"), row
    assert api.get("/api/v1/reports/customer_rejections", {"blocked": "Blocked Only"}).data["rows"], "Blocked Only keeps it"


def test_the_phone_sees_it_on_the_shop_and_is_refused_too(rep_app, tenant):
    from apps.sales.models import SalesOrder
    from apps.sales.services import OrderService

    for _ in range(2):
        r = _post_order(rep_app)
        assert r.status_code == 201, r.content
        with tenant_context(tenant, tenant.owner):
            OrderService.customer_rejected(SalesOrder.objects.get(pk=r.data["id"]), "did not want it")
    shop = next(x for x in rep_app["phone"].get("/ext/v1/customers").data["results"] if x["id"] == str(rep_app["customer"].id))
    assert shop["order_blocked"] is True and "blocked for new orders" in shop["refusal_note"], shop
    one = rep_app["phone"].get(f"/ext/v1/customers/{rep_app['customer'].id}/refusals")
    assert one.status_code == 200 and one.data["blocked"] and one.data["full"] == 2, one.content
    r = _post_order(rep_app)
    assert r.status_code == 422 and r.data["type"] == "customer_blocked", r.content
    with tenant_context(tenant, tenant.owner):
        assert D(SalesOrder.objects.filter(customer=rep_app["customer"]).exclude(status="rejected").count()) == 0
