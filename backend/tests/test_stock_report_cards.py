"""
The stock report's cards (owner, 2 Dec 2026: "Stock Report — Opening, Purchase, Issuance, Wastage, Return, Closing — value
in cards is wrong"): every card read "Stock Price". Each is now named for its column group, with its value and quantity.
"""
from decimal import Decimal as D

import pytest
from django.utils import timezone

from apps.core.tenancy import tenant_context

pytestmark = pytest.mark.django_db


def test_the_cards_are_named_and_carry_value_and_quantity(api, tenant):
    from apps.inventory.services import StockService

    from .conftest import seed_basic

    wh, _s, v, _c = seed_basic(tenant)
    with tenant_context(tenant, tenant.owner):
        StockService.move(warehouse=wh, variant=v, qty=D("10"), movement_type="grn", unit_cost=D("50"), note="test receipt")
        StockService.move(warehouse=wh, variant=v, qty=D("-3"), movement_type="sale_dispatch", unit_cost=D("50"), note="test sale")
    today = str(timezone.localdate())
    r = api.get("/api/v1/reports/stock_report", {"date_from": today, "date_to": today})
    assert r.status_code == 200, r.content
    cards = {c["label"]: c for c in r.data["summary"]}
    assert list(cards) == ["Opening", "Purchase", "Purchase Return", "Issuance", "Wastage", "Return", "Adjustment", "Closing"]
    row = next(x for x in r.data["rows"] if D(x["purchase_qty"]) >= 10)
    assert D(cards["Purchase"]["value"]) >= D("500") and "pcs" in cards["Purchase"]["sub"]
    assert D(cards["Closing"]["value"]) == sum(D(x["closing_value"]) for x in r.data["rows"])
    assert D(cards["Issuance"]["value"]) >= D("150")
    assert row["sr"].isdigit(), "Sr No is a plain number"
    assert "sr" in r.data["text_columns"]
    # "0" from the filter means no, not yes
    hidden = api.get("/api/v1/reports/stock_report", {"date_from": today, "date_to": today, "show_zero": "0"}).data
    assert len(hidden["rows"]) == len(r.data["rows"])
