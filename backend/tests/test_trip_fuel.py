"""
A trip's km, time and fuel cost (owner, 29 Nov 2026): "report of the km and time and how much fuel cost for the trip and
time for the trip" — "may be enter price per km and it take the latest price and keep record of old as well".
"""
from datetime import timedelta
from decimal import Decimal as D

import pytest
from django.utils import timezone

from apps.core.tenancy import tenant_context

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def no_google(settings):
    settings.GOOGLE_ROUTES_API_KEY = settings.GOOGLE_MAPS_API_KEY = ""


@pytest.fixture
def trip(api, tenant):
    from apps.delivery.models import DeliveryTrip, Vehicle

    from .conftest import seed_basic

    wh, _s, _v, _c = seed_basic(tenant)
    with tenant_context(tenant, tenant.owner):
        van = Vehicle.objects.create(reg_no="LEA-1")
        bike = Vehicle.objects.create(reg_no="BIKE-1")
        t = DeliveryTrip.objects.create(number="T-F1", warehouse=wh, vehicle=van, delivery_rep=tenant.owner, planned_km=D("20.00"),
                                        date=timezone.localdate() - timedelta(days=10))
    return t, van, bike


def _rate(api, price, days_ago, vehicle=None):
    r = api.post("/api/v1/fuel-rates", {"price_per_km": price, "effective_from": str(timezone.localdate() - timedelta(days=days_ago)),
                                        **({"vehicle": str(vehicle.pk)} if vehicle else {})}, format="json")
    assert r.status_code == 201, r.content
    return r.data


def test_a_trip_takes_the_latest_price_on_its_own_date(api, tenant, trip):
    t, van, bike = trip
    _rate(api, "12", 30)
    _rate(api, "15", 2)   # newer than the trip: it does not touch it
    f = api.get(f"/api/v1/trips/{t.pk}").data["fuel"]
    assert (D(f["km"]), f["km_source"], D(f["rate"]), D(f["cost"])) == (D("20"), "planned", D("12"), D("240"))
    rows = api.get("/api/v1/fuel-rates").data
    assert [D(r["price_per_km"]) for r in rows] == [D("15"), D("12")], "the old price stays on the list"
    assert [r["in_use"] for r in rows] == [True, False]


def test_a_vehicles_own_price_beats_the_one_for_every_vehicle_and_the_odometer_beats_the_plan(api, tenant, trip):
    t, van, bike = trip
    _rate(api, "12", 30)
    _rate(api, "30", 30, vehicle=van)
    with tenant_context(tenant, tenant.owner):
        type(t).objects.filter(pk=t.pk).update(odometer_start=1000, odometer_end=1025)
    f = api.get(f"/api/v1/trips/{t.pk}").data["fuel"]
    assert (D(f["km"]), f["km_source"], D(f["rate"]), D(f["cost"])) == (D("25"), "odometer", D("30"), D("750"))
    assert api.get("/api/v1/trips", {"page_size": 5}).data["results"][0]["fuel_cost"] == "750.00"


def test_no_price_no_cost_and_a_price_must_be_more_than_nothing(api, tenant, trip):
    t, van, bike = trip
    assert api.get(f"/api/v1/trips/{t.pk}").data["fuel"]["cost"] is None
    bad = api.post("/api/v1/fuel-rates", {"price_per_km": "0", "effective_from": str(timezone.localdate())}, format="json")
    assert bad.status_code == 400
    r = _rate(api, "12", 0)
    assert api.patch(f"/api/v1/fuel-rates/{r['id']}", {"price_per_km": "99"}, format="json").status_code == 405, "old prices are not rewritten"
    assert api.delete(f"/api/v1/fuel-rates/{r['id']}").status_code == 204, "a wrong one can be deleted"


def test_the_trip_report_shows_km_time_and_fuel_cost(api, tenant, trip):
    t, van, bike = trip
    _rate(api, "12", 30)
    with tenant_context(tenant, tenant.owner):
        type(t).objects.filter(pk=t.pk).update(fuel_amount=D("300"))
    rep = api.get("/api/v1/reports/trip_cost", {"date_from": str(t.date), "date_to": str(t.date)}).data
    row = rep["rows"][0]
    assert row["trip"] == "T-F1" and row["vehicle"] == "LEA-1" and row["km_from"] == "Planned"
    assert D(str(row["km"])) == D("20") and D(str(row["price_per_km"])) == D("12") and D(str(row["fuel_cost"])) == D("240") and D(str(row["fuel_paid"])) == D("300")
    assert row["time_on_road"] == "" and row["started"] == "", "a trip not run from the phone has no times"
    assert D(str(rep["totals"]["fuel_cost"])) == D("240")
    assert api.get("/api/v1/reports/trip_cost", {"vehicle": str(bike.pk)}).data["rows"] == []
    perf = api.get("/api/v1/reports/rider_performance", {"date_from": str(t.date), "date_to": str(t.date)}).data
    assert D(str(perf["rows"][0]["fuel_cost"])) == D("240")


def test_a_trip_run_from_the_phone_shows_when_it_left_and_how_long_it_took(api, tenant):
    from .test_rider_route import NEAR, WAREHOUSE, _setup, _stops

    trip, _shops = _setup(api, tenant, [NEAR])
    assert api.post(f"/api/v1/trips/{trip['id']}/start", {"gps": {"lat": WAREHOUSE[0], "lng": WAREHOUSE[1]}}, format="json").status_code == 200
    _t, stops = _stops(api, trip["id"])
    later = (timezone.now() + timedelta(minutes=45)).isoformat()
    assert api.post(f"/api/v1/delivery-notes/{stops[0]['id']}/deliver", {"receiver_name": "x", "delivered_at": later, "gps": {"lat": NEAR[0], "lng": NEAR[1]}}, format="json").status_code == 200
    _rate(api, "10", 1)
    row = api.get("/api/v1/reports/trip_cost").data["rows"][0]
    assert row["started"] and row["finished"] and row["time_on_road"] == "45 min" and row["minutes"] == 45
    assert row["km_from"] in ("Straight Line", "Road", "Gps") and D(str(row["fuel_cost"])) == (D(str(row["km"])) * 10).quantize(D("0.01"))
