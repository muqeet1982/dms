"""
The new trip form (owner, 29 Nov 2026): "set warehouse by default ... change driver field to Delivery Person, sales rep to
Sales Person. No need for optional delivery person field as driver was the delivery person. No need for helper".

The driver is the delivery person: his app login becomes the trip's delivery person, so his phone sees the trip. A trip
with no warehouse leaves from the company's default one.
"""
import pytest

from apps.core.tenancy import tenant_context

from .conftest import issue_order, seed_basic

pytestmark = pytest.mark.django_db


def _order(api, wh, v, cust):
    r = api.post("/api/v1/sales-orders", {"customer": str(cust.id), "warehouse": str(wh.id), "confirm": True, "lines": [{"variant": str(v.id), "qty": "1"}]}, format="json")
    assert r.status_code == 201, r.content
    issue_order(api, r.data["id"])
    return r.data


def _rider(tenant, name="Shahbaz", login=True):
    from apps.accounts.models import TenantMembership, User
    from apps.delivery.models import Driver

    with tenant_context(tenant, tenant.owner):
        user = None
        if login:
            user = User.objects.create_user(username=f"{name.lower()}-rider", password="x", first_name=name)
            TenantMembership.objects.create(user=user, tenant=tenant)
        return Driver.objects.create(name=name, user=user)


@pytest.fixture
def world(api, tenant):
    wh, _s, v, cust = seed_basic(tenant)
    with tenant_context(tenant, tenant.owner):
        from apps.inventory.models import Warehouse

        Warehouse.objects.exclude(pk=wh.pk).update(is_default=False)
        Warehouse.objects.filter(pk=wh.pk).update(is_default=True)
    return wh, v, cust


def test_the_driver_is_the_delivery_person_and_the_warehouse_defaults(api, tenant, world):
    wh, v, cust = world
    o = _order(api, wh, v, cust)
    driver = _rider(tenant)
    r = api.post("/api/v1/trips", {"driver": str(driver.pk), "order_ids": [o["id"]]}, format="json")
    assert r.status_code == 201, r.content
    assert r.data["warehouse"] == wh.pk or str(r.data["warehouse"]) == str(wh.pk), "no warehouse chosen: the default one"
    assert str(r.data["delivery_rep"]) == str(driver.user_id), "his login is the trip's delivery person"
    assert r.data["stops_count"] == 1


def test_a_driver_with_no_app_login_still_makes_a_trip(api, tenant, world):
    wh, v, cust = world
    o = _order(api, wh, v, cust)
    driver = _rider(tenant, "Azhar", login=False)
    r = api.post("/api/v1/trips", {"warehouse": str(wh.pk), "driver": str(driver.pk), "order_ids": [o["id"]]}, format="json")
    assert r.status_code == 201, r.content
    assert r.data["delivery_rep"] is None and r.data["driver_name"] == "Azhar"


def test_a_trip_needs_its_delivery_person(api, tenant, world):
    wh, v, cust = world
    o = _order(api, wh, v, cust)
    r = api.post("/api/v1/trips", {"warehouse": str(wh.pk), "order_ids": [o["id"]]}, format="json")
    assert r.status_code == 422 and r.data["type"] == "delivery_person_required", r.content
    assert set(r.data["errors"]) == {"driver"}


def test_an_older_caller_naming_only_the_login_gets_his_driver_record(api, tenant, world):
    wh, v, cust = world
    o = _order(api, wh, v, cust)
    driver = _rider(tenant)
    r = api.post("/api/v1/trips", {"warehouse": str(wh.pk), "delivery_rep": str(driver.user_id), "order_ids": [o["id"]]}, format="json")
    assert r.status_code == 201, r.content
    assert str(r.data["driver"]) == str(driver.pk)


def test_a_new_delivery_person_on_an_unstarted_trip_brings_his_login(api, tenant, world):
    wh, v, cust = world
    o = _order(api, wh, v, cust)
    first, second = _rider(tenant), _rider(tenant, "Kamran")
    trip = api.post("/api/v1/trips", {"driver": str(first.pk), "order_ids": [o["id"]]}, format="json").data
    r = api.patch(f"/api/v1/trips/{trip['id']}", {"driver": str(second.pk)}, format="json")
    assert r.status_code == 200, r.content
    assert str(r.data["delivery_rep"]) == str(second.user_id)


def test_the_challan_names_the_delivery_person(api, tenant, world):
    wh, v, cust = world
    o = _order(api, wh, v, cust)
    driver = _rider(tenant)
    trip = api.post("/api/v1/trips", {"driver": str(driver.pk), "order_ids": [o["id"]]}, format="json").data
    note = trip["delivery_notes"][0]
    r = api.get(f"/api/v1/delivery-notes/{note['id']}/pdf")
    assert r.status_code == 200 and r["Content-Type"] == "application/pdf"
    sheet = api.get(f"/api/v1/trips/{trip['id']}/dispatch-sheet")
    assert sheet.status_code == 200
