"""
FBR e-invoicing is optional on a product (owner, 29 Nov 2026: "fbr e-invoiceing optional. fix so shedule. this field may
not be null. when add product"). The add form sends its untouched FBR boxes as null; they save blank.
"""
import pytest

from apps.core.tenancy import tenant_context

pytestmark = pytest.mark.django_db

FBR_TEXT = ("fbr_hs_code", "fbr_uom", "fbr_trans_type_id", "fbr_sale_type", "fbr_rate_id", "fbr_rate_desc", "fbr_sro_schedule", "fbr_sro_item")


def _uom(tenant):
    from apps.catalog.models import UnitOfMeasure

    with tenant_context(tenant, tenant.owner):
        return str(UnitOfMeasure.objects.get(code="PC").id)


def test_a_new_product_with_its_fbr_boxes_null_saves_them_blank(api, tenant):
    body = {"name": "No FBR Shampoo", "upc": "8964111000101", "base_uom": _uom(tenant), "cost_price": "100", "sale_price": "150",
            **{k: None for k in FBR_TEXT}}
    r = api.post("/api/v1/products", body, format="json")
    assert r.status_code == 201, r.content
    assert all(r.data[k] == "" for k in FBR_TEXT)
    assert r.data["fbr_ready"] is False


def test_only_the_schedule_null_with_a_rate_chosen_still_saves(api, tenant):
    body = {"name": "Rate No SRO", "upc": "8964111000102", "base_uom": _uom(tenant), "cost_price": "100", "sale_price": "150",
            "fbr_trans_type_id": "75", "fbr_sale_type": "Goods at standard rate (default)", "fbr_rate_id": "413", "fbr_rate_desc": "18%",
            "fbr_sro_schedule": None, "fbr_sro_item": None}
    r = api.post("/api/v1/products", body, format="json")
    assert r.status_code == 201, r.content
    assert r.data["fbr_sro_schedule"] == "" and r.data["fbr_rate_desc"] == "18%"
    # and an edit that sends the schedule null again keeps it blank
    e = api.patch(f"/api/v1/products/{r.data['id']}", {"fbr_sro_schedule": None}, format="json")
    assert e.status_code == 200, e.content
    assert e.data["fbr_sro_schedule"] == ""
