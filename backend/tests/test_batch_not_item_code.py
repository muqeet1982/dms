"""
A batch number is the lot printed on the box, never the product's own Item Code, SKU or UPC.

Owner, 13 Dec 2026: "why air wax 27468 product in item column is showing twice". TDN-GRN-00010 put the item code
27468 in the Batch box, so 6 pcs sat in a "batch 27468" beside the 8 with no batch, and Stock levels listed Air Wax
twice. Receiving now refuses that, and merge_code_batches folds the old ones back (owner's yes, same day).
"""
from decimal import Decimal

import pytest
from django.core.management import call_command

pytestmark = pytest.mark.django_db


@pytest.fixture
def ready(api, tenant):
    from apps.catalog.models import Product
    from apps.core.tenancy import tenant_context

    from .conftest import seed_basic

    wh, supplier, variant, _customer = seed_basic(tenant)
    with tenant_context(tenant, tenant.owner):
        Product.all_objects.filter(pk=variant.product_id).update(item_code="27468", upc="8710447000001")
        variant.product.refresh_from_db()
    return {"tenant": tenant, "wh": wh, "supplier": supplier, "variant": variant}


def _receive(api, ready, batch_no, expiry=None):
    line = {"variant": str(ready["variant"].id), "qty_accepted": "6", "batch_no": batch_no, "unit_cost": "100"}
    if expiry:
        line["expiry_date"] = expiry
    return api.post("/api/v1/goods-receipts", {"supplier": str(ready["supplier"].id), "warehouse": str(ready["wh"].id), "lines": [line]}, format="json")


@pytest.mark.parametrize("typed,label", [("27468", "Item Code"), (" 27468 ", "Item Code"), ("p-1", "SKU"), ("8710447000001", "UPC")])
def test_receiving_refuses_the_products_own_code_as_a_batch(api, ready, typed, label):
    r = _receive(api, ready, typed)
    assert r.status_code == 400, r.content
    text = str(r.data)
    assert f"is the {label} of Colour 7.1" in text and "leave Batch empty" in text


def test_a_real_batch_or_no_batch_still_goes_in(api, ready):
    assert _receive(api, ready, "207557", "2030-09-17").status_code == 201
    assert _receive(api, ready, "").status_code == 201


def test_every_other_way_in_is_refused_too(ready):
    """Opening stock, adjustments and imports all make their batch through get_or_create_batch."""
    from apps.core.exceptions import DomainError
    from apps.core.tenancy import tenant_context
    from apps.inventory.services import StockService

    with tenant_context(ready["tenant"], ready["tenant"].owner):
        with pytest.raises(DomainError, match="is the Item Code of Colour 7.1"):
            StockService.get_or_create_batch(ready["variant"], "27468")
        assert StockService.get_or_create_batch(ready["variant"], "207557").batch_no == "207557"


def test_merge_code_batches_puts_the_stock_back_in_one_row(api, ready):
    from apps.core.tenancy import tenant_context
    from apps.inventory.models import Batch, StockLevel, StockMovement
    from apps.inventory.services import StockService

    t, v, wh = ready["tenant"], ready["variant"], ready["wh"]
    with tenant_context(t, t.owner):
        slip = Batch.objects.create(variant=v, batch_no="27468")  # made before the rule, as TDN-GRN-00010 did
        StockService.move(warehouse=wh, variant=v, qty=Decimal("6"), movement_type="grn", unit_cost=Decimal("130"), batch=slip)
        StockService.move(warehouse=wh, variant=v, qty=Decimal("-2"), movement_type="sale_dispatch", batch=slip)
        real = StockService.get_or_create_batch(v, "207557")
        StockService.move(warehouse=wh, variant=v, qty=Decimal("3"), movement_type="grn", unit_cost=Decimal("100"), batch=real)
    rows = lambda: api.get("/api/v1/inventory/stock", {"variant": str(v.id)}).data["results"]
    assert sorted(r["batch_no"] for r in rows()) == ["", "207557", "27468"]

    call_command("merge_code_batches", t.slug)  # dry run: nothing moves
    assert sorted(r["batch_no"] for r in rows()) == ["", "207557", "27468"]

    call_command("merge_code_batches", t.slug, "--commit")
    after = {r["batch_no"]: Decimal(r["qty_on_hand"]) for r in rows()}
    assert after == {"": Decimal("104"), "207557": Decimal("3")}, "100 + the 4 left in the slip batch; the real batch is untouched"
    with tenant_context(t, t.owner):
        assert not Batch.objects.filter(batch_no="27468").exists()
        assert StockMovement.objects.filter(variant=v, batch__isnull=True).count() == 3, "opening, the slip's receipt and its sale"
        level = StockLevel.objects.get(variant=v, batch__isnull=True)
        assert Decimal("100") < level.avg_cost < Decimal("130"), "the two rows' costs are weighted by their quantities"
