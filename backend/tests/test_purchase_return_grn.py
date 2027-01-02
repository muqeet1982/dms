"""
Owner, 2 Jan 2027: "in purchase return, give option to select GRN to link return with that GRN". A return linked to a GRN
sends back only what that GRN received, less earlier returns on it, at the GRN's cost; the GRN lists its returns.
"""
from decimal import Decimal as D

import pytest

from .conftest import seed_basic

pytestmark = pytest.mark.django_db


@pytest.fixture
def grn(api, tenant):
    wh, supplier, variant, _ = seed_basic(tenant)
    r = api.post("/api/v1/goods-receipts", {"supplier": str(supplier.id), "warehouse": str(wh.id), "post": True, "supplier_invoice_no": "INV-9",
                                            "lines": [{"variant": str(variant.id), "qty_accepted": "12", "unit_cost": "90"}]}, format="json")
    assert r.status_code == 201, r.content
    return {"tenant": tenant, "wh": wh, "supplier": supplier, "variant": variant, "grn": r.data}


def _return(api, g, qty, variant=None):
    return api.post("/api/v1/purchase-returns", {"supplier": str(g["supplier"].id), "warehouse": str(g["wh"].id), "grn": g["grn"]["id"], "post": True, "reason": "damaged",
                                                 "lines": [{"variant": str((variant or g["variant"]).id), "batch": None, "qty": qty, "unit_cost": None}]}, format="json")


def test_a_return_on_a_grn_goes_back_at_its_cost_and_no_more_than_it_received(api, grn):
    r = _return(api, grn, "5")
    assert r.status_code == 201, r.content
    assert r.data["grn_number"] == grn["grn"]["number"] and D(r.data["total"]) == D("450"), "the GRN's D.P, 90"

    again = _return(api, grn, "8")
    assert again.status_code == 400, again.content
    assert again.data["detail"] == f"{grn['grn']['number']} received 12 of {grn['variant'].name}, and 5 went back already on {r.data['number']}. You are returning 8.", again.data

    assert _return(api, grn, "7").status_code == 201, "the 7 left can go"
    g = api.get(f"/api/v1/goods-receipts/{grn['grn']['id']}").data
    assert len(g["returns"]) == 2 and D(g["returned_by_item"][str(grn["variant"].id)]) == 12


def test_an_item_not_on_the_grn_or_another_suppliers_grn_is_refused(api, grn):
    from apps.catalog.models import UnitOfMeasure
    from apps.catalog.services import ProductService
    from apps.core.tenancy import tenant_context
    from apps.partners.models import Supplier

    with tenant_context(grn["tenant"], grn["tenant"].owner):
        other = ProductService.create_product(grn["tenant"], {"sku": "NOT-ON", "name": "Not On It", "base_uom": UnitOfMeasure.objects.get(code="PC"), "cost_price": D("10"), "sale_price": D("20")}).variants.first()
        someone = Supplier.objects.create(name="Someone Else", code="SE-1")
    r = _return(api, grn, "1", variant=other)
    assert r.status_code == 400 and r.data["detail"] == f"Not On It is not on {grn['grn']['number']}.", r.content
    r = api.post("/api/v1/purchase-returns", {"supplier": str(someone.id), "warehouse": str(grn["wh"].id), "grn": grn["grn"]["id"], "post": True,
                                              "lines": [{"variant": str(grn["variant"].id), "qty": "1"}]}, format="json")
    assert r.status_code == 400 and r.data["type"] == "grn_other_supplier", r.content
