"""
Sales by area (owner, 2 Dec 2026: "if sales by territory report meaning area wise report then in label column title should
be area and data should be area. why showing no territory?"). TDN's shops carry no territory, so every sale fell under
"(no territory)"; a shop's area is now its territory, else its route's, else the working area its map pin sits in.
"""
from decimal import Decimal as D

import pytest

from apps.core.tenancy import tenant_context

from .conftest import seed_basic
from .test_sales_margin_company_share import _invoice

pytestmark = pytest.mark.django_db


def test_a_shop_with_no_territory_falls_in_the_working_area_its_pin_is_in(api, tenant):
    from apps.partners.models import Customer, GeoFence, Territory

    _wh, _sup, v, cust = seed_basic(tenant)
    with tenant_context(tenant, tenant.owner):
        GeoFence.objects.create(name="Johar Town", type="circle", centre_lat=D("31.4697"), centre_lng=D("74.2728"), radius_m=2000)
        cust.gps_lat, cust.gps_lng, cust.territory = D("31.4700"), D("74.2730"), None
        cust.save()
        cantt = Territory.objects.create(name="Cantt")
        named = Customer.objects.create(code="C-AREA-2", name="Cantt Shop", territory=cantt, gps_lat=D("31.4700"), gps_lng=D("74.2730"))
        nowhere = Customer.objects.create(code="C-AREA-3", name="Far Shop")
    _invoice(tenant, cust, v, "0", number="INV-A-1")
    _invoice(tenant, named, v, "0", number="INV-A-2")
    _invoice(tenant, nowhere, v, "0", number="INV-A-3")

    data = api.get("/api/v1/reports/sales_by_territory").data
    assert data["column_labels"]["label"] == "Area"
    got = {r["label"]: r["invoices"] for r in data["rows"]}
    assert got == {"Johar Town": 1, "Cantt": 1, "(no area)": 1}, got
