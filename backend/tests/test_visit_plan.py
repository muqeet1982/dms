"""The Area Visit Plan workbook: uploaded, looked at, saved as working areas with their booker, week and day (owner, 17 Dec 2026)."""
import io
from decimal import Decimal as D

import openpyxl
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from apps.core.tenancy import tenant_context

from .conftest import seed_basic

pytestmark = pytest.mark.django_db

URL = "/api/v1/visit-plan"
ROWS = [
    ("Farhan Ali Khan", "Week 1", "Monday", "Ghazi Road"),
    ("Farhan Ali Khan", "Week 1", "Monday", "Punjab Society; Qenchi"),
    ("Farhan Ali Khan", "Week 2", "Friday", "Shadbagh"),
    ("Tariq", "Week 2", "Tuesday", "Shadbagh Complete"),
    ("Naveed", "Week 1/2", "Saturday", "She Cosmetics; Rainbow Store"),
]


def workbook(rows):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Lahore Region | Individual area/location entries"])
    ws.append([])
    ws.append(["Booker", "Week", "Day", "Area / Location"])
    for r in rows:
        ws.append(list(r))
    out = io.BytesIO()
    wb.save(out)
    return SimpleUploadedFile("plan.xlsx", out.getvalue())


@pytest.fixture
def field(tenant):
    from apps.partners.models import Customer, SupplierRep

    _wh, sup, _v, cust = seed_basic(tenant)
    with tenant_context(tenant, tenant.owner):
        reps = {n: SupplierRep.objects.create(supplier=sup, code=f"R{i}", name=n) for i, n in enumerate(["Farhan Ali", "Muhammad Tariq Javed", "Muhammad Haris", "NAVEED"])}
        for i in range(3):
            Customer.objects.create(code=f"S{i}", name=f"Shop {i}", address="Main Bazar Shadbagh", gps_lat=D("31.5950") + D(i) / 1000, gps_lng=D("74.3400"), status="active")
        she = Customer.objects.create(code="SHE", name="She Cosmetic", status="active")
    return {"reps": reps, "she": she}


def load(api, rows):
    seen = api.post(f"{URL}/preview", {"file": workbook(rows)}, format="multipart")
    assert seen.status_code == 200, seen.content
    return seen.data, lambda: api.post(f"{URL}/upload", {"rows": seen.data["rows"], "bookers": seen.data["bookers"]}, format="json")


def test_the_workbook_becomes_working_areas(api, tenant, field):
    from apps.partners.models import GeoFence, VisitPlanEntry

    seen, save = load(api, ROWS)
    who = {b["name"]: b for b in seen["bookers"]}
    assert who["Farhan Ali Khan"]["rep"] == str(field["reps"]["Farhan Ali"].pk)
    assert who["Tariq"]["rep"] == str(field["reps"]["Muhammad Tariq Javed"].pk)
    assert who["Naveed"]["kind"] == "shops" and who["Tariq"]["kind"] == "areas"
    with tenant_context(tenant):
        assert not GeoFence.objects.exists(), "looking at the file saves nothing"
    r = save()
    assert r.status_code == 200, r.content
    assert (r.data["bookers"], r.data["places"], r.data["areas"], r.data["created"], r.data["to_place"], r.data["shops_not_found"]) == (3, 7, 4, 4, 3, 1)
    with tenant_context(tenant):
        shad = GeoFence.objects.get(name="Shadbagh")
        assert {x.name for x in shad.reps.all()} == {"Farhan Ali", "Muhammad Tariq Javed"}, "Shadbagh Complete is Shadbagh"
        assert abs(float(shad.centre_lat) - 31.596) < 0.0005, "placed where its shops are"
        assert VisitPlanEntry.objects.get(name="She Cosmetics").customer_id == field["she"].pk
    rows = api.get(URL, {"rep": str(field["reps"]["Farhan Ali"].pk)}).data["results"]
    assert [(x["week_name"], x["day"], x["name"]) for x in rows] == [("Week 1", "Monday", "Ghazi Road"), ("Week 1", "Monday", "Punjab Society"), ("Week 1", "Monday", "Qenchi"), ("Week 2", "Friday", "Shadbagh")]
    assert {x["name"] for x in api.get(URL, {"week": "2"}).data["results"]} == {"Shadbagh", "Shadbagh Complete", "She Cosmetics", "Rainbow Store"}
    area = next(a for a in api.get("/api/v1/geofences", {"with_counts": "1"}).data["results"] if a["name"] == "Qenchi")
    assert area["placed"] is False and area["customers_count"] == 0 and area["visit_days"][0]["day"] == "Monday"
    assert api.get("/api/v1/geofences/map").status_code == 200 and len(api.get("/api/v1/geofences/map").data["fences"]) == 1


def test_a_new_upload_replaces_only_its_own_bookers(api, tenant, field):
    from apps.partners.models import GeoFence, GeoFenceRep, VisitPlanEntry

    load(api, ROWS)[1]()
    with tenant_context(tenant, tenant.owner):
        mine = GeoFence.objects.create(name="Given by hand", centre_lat=D("31.5"), centre_lng=D("74.3"), radius_m=900)
        GeoFenceRep.objects.create(fence=mine, rep=field["reps"]["Farhan Ali"])
    assert load(api, [("Farhan Ali Khan", "Week 1", "Monday", "Ghazi Road"), ("Farhan Ali Khan", "Week 3", "Noday", "X")])[1]().status_code == 200
    with tenant_context(tenant):
        assert {f.name for f in field["reps"]["Farhan Ali"].geofences.all()} == {"Ghazi Road", "Given by hand"}
        assert VisitPlanEntry.objects.filter(rep=field["reps"]["Farhan Ali"]).count() == 1
        assert VisitPlanEntry.objects.filter(rep=field["reps"]["Muhammad Tariq Javed"]).count() == 1, "not in the file: untouched"


def test_its_own_download_can_be_uploaded_again(api, tenant, field):
    load(api, ROWS)[1]()
    got = api.get(f"{URL}/export", {"format": "csv"})
    assert got.status_code == 200
    body = b"".join(got.streaming_content) if got.streaming else got.content
    again = api.post(f"{URL}/preview", {"file": SimpleUploadedFile("plan.csv", body)}, format="multipart")
    assert again.status_code == 200, again.content
    assert len(again.data["rows"]) == 7 and not again.data["problems"]


def test_what_the_search_finds_is_judged(api, tenant, field, monkeypatch):
    from apps.partners import visit_plan as V
    from apps.partners.models import GeoFence

    found = {"Ghazi Road": ("Ghazi Road", "Ghazi Rd, Lahore", True, 31.49, 74.36), "Punjab Society": ("Hair N Here", "Block E, Lahore", False, 31.49, 74.36),
             "Qenchi": ("Qenchi", "Karachi", True, 24.86, 67.0)}

    def google(query, _centre):
        name, address, is_area, lat, lng = found[query.split(",")[0]]
        return (lat, lng), 700, name, address, is_area

    monkeypatch.setattr(V, "_google", google)
    monkeypatch.setattr(V, "_osm", lambda *_: None)
    load(api, ROWS)[1]()
    with tenant_context(tenant, tenant.owner):
        assert V.place_areas(pause=0) == (1, 2)
        assert GeoFence.objects.get(name="Ghazi Road").source == "import"
        assert not V.placed(GeoFence.objects.get(name="Punjab Society")), "a salon is not the area"
        assert not V.placed(GeoFence.objects.get(name="Qenchi")), "another city's"
    assert V.fits("Dharampura", "Mustafabad", "Mustafabad, Lahore", True) is None, "for a person to look at"
    assert not V.same("DHA Phase 5", "DHA Phase 6")
    assert not V.says("Shahdara Bazar", "RA Bazar") and V.says("Shop 3, RA Bazar Cantt", "RA Bazar")


def test_a_file_without_the_columns_is_refused(api, tenant, field):
    wb = openpyxl.Workbook()
    wb.active.append(["Code", "Name"])
    out = io.BytesIO()
    wb.save(out)
    r = api.post(f"{URL}/preview", {"file": SimpleUploadedFile("x.xlsx", out.getvalue())}, format="multipart")
    assert r.status_code == 400 and "Booker" in r.data["detail"]
