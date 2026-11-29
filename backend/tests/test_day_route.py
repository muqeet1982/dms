"""
Owner, 29 Nov 2026: "need route optimization ... tell where to go then next and next and next. also option to change it
from web as well ... when assign 4 trip to a rider, it do auto calculation which stop 1st then 2nd and then 3rd or 4th. or
if 3rd not available and skip and do 4th and come back to 3rd or change delivery for tomorrow" — and "delivery person will
only report that reached ... backend user will update", then "reached, report delivery or problem ... and start next".

- every trip a delivery person has that day is one route: stop 1, 2, 3 … across all of them, best order first
- the office can set its own order on the web; it stands (a stop added later is fitted in) until Best route
- the phone: Reached → Delivered / Problem → next stop. Only a report: the office confirms, or sends the stop later today
  (to the end of the route) or to another day
"""
from decimal import Decimal as D

import pytest
from rest_framework.test import APIClient

from apps.core.tenancy import tenant_context

pytestmark = pytest.mark.django_db

WAREHOUSE = (31.5204, 74.3587)
A, B, C, E = (31.5300, 74.3587), (31.5600, 74.3587), (31.6000, 74.3587), (31.5300, 74.3700)   # north 1, 4, 9 km; E 1 km east of A


@pytest.fixture(autouse=True)
def no_google(settings):
    settings.GOOGLE_ROUTES_API_KEY = settings.GOOGLE_MAPS_API_KEY = ""


@pytest.fixture
def world(api, tenant):
    from apps.accounts.models import GroupProfile, User
    from apps.accounts.services import UserService
    from apps.delivery.models import Driver
    from apps.partners.models import Customer

    from .conftest import seed_basic

    wh, _sup, v, _c = seed_basic(tenant)
    role = GroupProfile.objects.get(tenant=tenant, name="Delivery Rider")
    with tenant_context(tenant, tenant.owner):
        wh.gps_lat, wh.gps_lng = D(str(WAREHOUSE[0])), D(str(WAREHOUSE[1]))
        wh.save(update_fields=["gps_lat", "gps_lng"])
        rider = UserService.create_tenant_user(tenant, "Shahbaz", email="shahbaz@alpha.pk", password="Rider-9981-x", roles=[role], warehouses=[]).user
        driver = Driver.objects.create(name="Shahbaz", user=rider)
        shops = {k: Customer.objects.create(code=f"R-{k}", name=f"Shop {k}", credit_limit=D("100000"), gps_lat=D(str(p[0])), gps_lng=D(str(p[1])))
                 for k, p in (("A", A), ("B", B), ("C", C), ("E", E))}
    User.objects.filter(pk=rider.pk).update(must_change_password=False)
    return {"wh": wh, "v": v, "driver": driver, "rider": rider, "shops": shops}


def _issued(api, w, shop):
    o = api.post("/api/v1/sales-orders", {"customer": str(w["shops"][shop].id), "warehouse": str(w["wh"].id), "confirm": True,
                                          "lines": [{"variant": str(w["v"].id), "qty": "1"}]}, format="json").data
    pl = api.post(f"/api/v1/sales-orders/{o['id']}/load-form", {"send": True}, format="json").data
    api.post(f"/api/v1/pick-lists/{pl['id']}/issue", {"issues": [{"line_id": l["id"], "qty_issued": l["qty_to_pick"]} for l in pl["lines"]]}, format="json")
    return o


def _trip(api, w, shops):
    orders = [_issued(api, w, s) for s in shops]
    r = api.post("/api/v1/trips", {"driver": str(w["driver"].pk), "order_ids": [o["id"] for o in orders]}, format="json")
    assert r.status_code == 201, r.content
    return r.data


def _day(client, w, **q):
    r = client.get("/api/v1/trips/day-route", {"rider": str(w["rider"].pk), **q})
    assert r.status_code == 200, r.content
    return r.data


def _names(day):
    return [s["customer_name"] for s in day["stops"]]


def _phone(tenant):
    c = APIClient()
    tok = c.post("/api/v1/auth/login", {"identifier": "shahbaz@alpha.pk", "password": "Rider-9981-x", "client": "app"}, format="json").data["access"]
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {tok}", HTTP_X_TENANT_ID=str(tenant.id))
    return c


def test_all_of_a_riders_trips_that_day_are_one_route_in_the_best_order(api, tenant, world):
    _trip(api, world, ["C", "A"])
    _trip(api, world, ["B"])
    day = _day(api, world)
    assert _names(day) == ["Shop A", "Shop B", "Shop C"], "1st, 2nd, 3rd across both trips, nearest first"
    assert [s["sequence"] for s in day["stops"]] == [1, 2, 3]
    assert day["next_stop"] == day["stops"][0]["id"] and day["stops"][0]["state"] == "next"
    assert len(day["trips"]) == 2 and day["riders"][0]["name"] == "Shahbaz" and day["riders"][0]["stops"] == 3
    km = sum(D(s["planned_km"]) for s in day["stops"])
    assert D(day["planned_km"]) > km and day["source"] == "straight", "the way back to the warehouse is in the day's km"


def test_the_office_sets_its_own_order_and_it_stands_until_best_route(api, tenant, world):
    t = _trip(api, world, ["A", "B", "C"])
    day = _day(api, world)
    ids = {s["customer_name"]: s["id"] for s in day["stops"]}
    r = api.post("/api/v1/trips/day-route/reorder", {"rider": str(world["rider"].pk), "note_ids": [ids["Shop C"], ids["Shop A"], ids["Shop B"]]}, format="json")
    assert r.status_code == 200, r.content
    assert r.data["manual"] and _names(r.data) == ["Shop C", "Shop A", "Shop B"]
    assert D(r.data["stops"][0]["planned_km"]) > D("10"), "the legs follow the office's order"

    # a new order on the trip is fitted in where it adds the least; nothing else moves
    o = _issued(api, world, "E")
    assert api.post(f"/api/v1/trips/{t['id']}/assign-orders", {"order_ids": [o["id"]]}, format="json").status_code == 200
    assert _names(_day(api, world)) == ["Shop E", "Shop C", "Shop A", "Shop B"], "E costs least on the way out to C"

    best = api.post("/api/v1/trips/day-route/plan", {"rider": str(world["rider"].pk)}, format="json").data
    assert not best["manual"] and _names(best) == ["Shop A", "Shop B", "Shop C", "Shop E"], "out north, E on the way back"


def test_reached_delivered_problem_and_the_next_stop(api, tenant, world):
    from apps.core.models import Notification

    _trip(api, world, ["A", "B", "C"])
    phone = _phone(tenant)
    day = _day(phone, world, date="")
    a, b, c = day["stops"]
    assert phone.post(f"/api/v1/delivery-notes/{a['id']}/arrive", {"gps": {"lat": A[0], "lng": A[1]}}, format="json").status_code == 200
    day = _day(phone, world)
    assert day["stops"][0]["state"] == "reached" and day["next_stop"] == b["id"], "Reached: on to the next shop"
    assert day["trips"][0]["status"] == "out_for_delivery", "the first Reached starts the trip"

    r = phone.post(f"/api/v1/delivery-notes/{a['id']}/report", {"result": "delivered"}, format="json")
    assert r.status_code == 200 and r.data["rider_result"] == "delivered" and r.data["status"] == "dispatched", "a report, not a delivery"
    assert phone.post(f"/api/v1/delivery-notes/{a['id']}/deliver", {}, format="json").status_code == 403, "the office confirms"
    r = phone.post(f"/api/v1/delivery-notes/{b['id']}/report", {"result": "problem", "reason": "Shop closed", "gps": {"lat": B[0], "lng": B[1]}}, format="json")
    assert r.status_code == 200 and r.data["arrived_at"], "a report without Reached first reaches the shop too"
    with tenant_context(tenant):
        n = Notification.objects.filter(type="delivery.problem", title__contains="Shop B").first()
        assert n is not None and n.data["order_id"] == str(b["order"]) and n.data["delivery_note_id"] == b["id"], "the office app opens the order"
    day = _day(api, world)
    assert [s["state"] for s in day["stops"]] == ["said_delivered", "problem", "next"]
    assert day["counts"]["said_delivered"] == 1 and day["counts"]["problem"] == 1

    # the office: A confirmed as reported, B later today
    assert api.post(f"/api/v1/delivery-notes/{a['id']}/deliver", {}, format="json").data["status"] == "delivered"
    later = api.post(f"/api/v1/delivery-notes/{b['id']}/later", {}, format="json")
    assert later.status_code == 200 and later.data["arrived_at"] is None and later.data["rider_result"] == "" and later.data["route_note"] == "Shop closed"
    day = _day(phone, world)
    assert _names(day) == ["Shop A", "Shop C", "Shop B"] and [s["state"] for s in day["stops"]] == ["delivered", "next", "later"]
    assert phone.post(f"/api/v1/delivery-notes/{c['id']}/report", {"result": "delivered"}, format="json").status_code == 200
    assert _day(phone, world)["next_stop"] == b["id"], "then back to the shop that was closed"


def test_a_stop_moves_to_tomorrow_on_the_same_riders_trip(api, tenant, world):
    from datetime import timedelta

    from django.utils import timezone

    t = _trip(api, world, ["A", "B"])
    day = _day(api, world)
    b = day["stops"][1]
    r = api.post(f"/api/v1/delivery-notes/{b['id']}/move", {"reason": "Owner away till tomorrow"}, format="json")
    assert r.status_code == 200, r.content
    tomorrow = str(timezone.localdate() + timedelta(days=1))
    assert str(r.data["trip"]) != t["id"] and str(r.data["moved_from"]) == t["id"] and r.data["moved_from_number"] and r.data["status"] == "loaded"
    moved = api.get(f"/api/v1/trips/{r.data['trip']}").data
    assert moved["date"] == tomorrow and str(moved["driver"]) == str(world["driver"].pk) and str(moved["delivery_rep"]) == str(world["rider"].pk)
    assert _names(_day(api, world)) == ["Shop A"] and _names(_day(api, world, date=tomorrow)) == ["Shop B"]
    order = api.get(f"/api/v1/sales-orders/{r.data['order']}").data
    assert order["status"] in ("issued", "invoiced") and str(order["trip"]) == str(r.data["trip"])

    # a second stop moved to the same day joins that trip rather than making another
    a = _day(api, world)["stops"][0]
    again = api.post(f"/api/v1/delivery-notes/{a['id']}/move", {"date": tomorrow}, format="json").data
    assert again["trip"] == r.data["trip"]
    assert api.get(f"/api/v1/trips/{t['id']}").data["stops_count"] == 0


def test_the_rider_replanning_keeps_the_offices_order(api, tenant, world):
    _trip(api, world, ["A", "B", "C"])
    ids = {s["customer_name"]: s["id"] for s in _day(api, world)["stops"]}
    api.post("/api/v1/trips/day-route/reorder", {"rider": str(world["rider"].pk), "note_ids": [ids["Shop B"], ids["Shop A"], ids["Shop C"]]}, format="json")
    phone = _phone(tenant)
    r = phone.post("/api/v1/trips/day-route/plan", {"gps": {"lat": C[0], "lng": C[1]}}, format="json")
    assert r.status_code == 200, r.content
    assert r.data["manual"] and _names(r.data) == ["Shop B", "Shop A", "Shop C"], "re-measured from where he is, not re-sorted"
    assert phone.post("/api/v1/trips/day-route/reorder", {"note_ids": [ids["Shop C"]]}, format="json").status_code == 403


def test_a_rider_sees_only_his_own_day(api, tenant, world):
    from apps.delivery.models import Driver

    _trip(api, world, ["A"])
    with tenant_context(tenant, tenant.owner):
        other = Driver.objects.create(name="Azhar")
    o = _issued(api, world, "B")
    assert api.post("/api/v1/trips", {"driver": str(other.pk), "delivery_rep": str(tenant.owner.id), "order_ids": [o["id"]]}, format="json").status_code == 201
    phone = _phone(tenant)
    mine = phone.get("/api/v1/trips/day-route").data
    assert mine["rider"] == str(world["rider"].pk) and [r["name"] for r in mine["riders"]] == ["Shahbaz"]
    assert phone.get("/api/v1/trips/day-route", {"rider": str(tenant.owner.id)}).status_code == 404
    office = api.get("/api/v1/trips/day-route").data
    assert {r["name"] for r in office["riders"]} == {"Shahbaz", "Azhar"}


def test_more_than_25_stops_go_to_google_in_runs(monkeypatch):
    from apps.delivery import routing

    calls = []

    def fake(origin, points, dest, optimize=True):
        calls.append(len(points))
        order = list(range(len(points)))[::-1] if optimize else list(range(len(points)))
        path = [origin, *(points[i] for i in order), dest]
        return {"order": order, "legs": [(1.0, 2.0)] * (len(points) + 1), "polyline": routing.encode_polyline(path)}

    monkeypatch.setattr(routing, "google_route", fake)
    pts = [(31.5 + i * 0.001, 74.35) for i in range(60)]
    r = routing._google_runs((31.49, 74.35), pts, (31.49, 74.35), optimize=True)
    assert calls == [25, 25, 8], "runs of 25, each ending where the next begins"
    assert sorted(r["order"]) == list(range(60)) and len(r["legs"]) == 61
    line = routing.decode_polyline(r["polyline"])
    assert line[0] == pytest.approx((31.49, 74.35), abs=1e-5) and line[-1] == pytest.approx((31.49, 74.35), abs=1e-5)


def test_polyline_decodes_what_it_encodes():
    from apps.delivery.routing import decode_polyline, encode_polyline

    pts = [(38.5, -120.2), (40.7, -120.95), (43.252, -126.453)]
    assert decode_polyline(encode_polyline(pts)) == pytest.approx(pts)


def test_the_report_counts_stops_sent_later_and_moved(api, tenant, world):
    t = _trip(api, world, ["A", "B", "C"])
    a, b, c = _day(api, world)["stops"]
    api.post(f"/api/v1/delivery-notes/{a['id']}/later", {"reason": "Shop closed"}, format="json")
    api.post(f"/api/v1/delivery-notes/{b['id']}/move", {}, format="json")
    rep = api.get("/api/v1/reports/rider_performance", {"date_from": t["date"], "date_to": t["date"]}).data
    row = rep["rows"][0]
    assert row["rider"] == "Shahbaz" and row["sent_later"] == 1 and row["moved"] == 1 and row["stops"] == 2
    assert rep["column_labels"]["rider"] == "Delivery Person"


def test_changing_the_delivery_person_moves_the_stops_to_his_route(api, tenant, world):
    """Owner, 29 Nov 2026: "Change Crew button = yes give edit option"."""
    from apps.delivery.models import Driver

    t = _trip(api, world, ["A", "B"])
    with tenant_context(tenant, tenant.owner):
        other = Driver.objects.create(name="Azhar", user=tenant.owner)
    r = api.patch(f"/api/v1/trips/{t['id']}", {"driver": str(other.pk), "rep": None, "notes": "Shahbaz off today", "version": t["version"]}, format="json")
    assert r.status_code == 200, r.content
    assert str(r.data["delivery_rep"]) == str(tenant.owner.id) and r.data["notes"] == "Shahbaz off today"
    office = api.get("/api/v1/trips/day-route", {"rider": str(tenant.owner.id)}).data
    assert _names(office) == ["Shop A", "Shop B"] and office["rider_name"] == "Azhar"
    assert api.get("/api/v1/trips/day-route", {"rider": str(world["rider"].pk)}).status_code == 404, "nothing left on Shahbaz's day"

    # another day: the stops go with the trip
    from datetime import timedelta

    from django.utils import timezone

    nxt = str(timezone.localdate() + timedelta(days=1))
    r = api.patch(f"/api/v1/trips/{t['id']}", {"date": nxt}, format="json")
    assert r.status_code == 200 and r.data["date"] == nxt
    assert _names(api.get("/api/v1/trips/day-route", {"rider": str(tenant.owner.id), "date": nxt}).data) == ["Shop A", "Shop B"]


def test_a_trip_with_orders_keeps_its_warehouse(api, tenant, world):
    from apps.inventory.models import Warehouse

    t = _trip(api, world, ["A"])
    with tenant_context(tenant, tenant.owner):
        other = Warehouse.objects.create(code="W2", name="Second")
    r = api.patch(f"/api/v1/trips/{t['id']}", {"warehouse": str(other.pk)}, format="json")
    assert r.status_code in (400, 422) and "warehouse" in r.data["errors"]


def test_a_shop_pinned_hundreds_of_km_away_counts_as_no_pin(api, tenant, world):
    """TDN's LIAQUAT STORE was pinned at 63.0 instead of 74.3 — 1,074 km off; it turned four days into 2,800 km."""
    from apps.partners.models import Customer

    with tenant_context(tenant, tenant.owner):
        Customer.objects.filter(pk=world["shops"]["C"].pk).update(gps_lng=D("63.0000000"))
    _trip(api, world, ["A", "B", "C"])
    day = _day(api, world)
    assert _names(day) == ["Shop A", "Shop B", "Shop C"] and day["stops"][2]["planned_km"] is None, "the bad pin goes last, with no leg"
    assert D(day["planned_km"]) < D("20")
