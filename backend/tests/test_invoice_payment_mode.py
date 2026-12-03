"""
Cash or Credit on the invoice list, as on the order list (owner, 3 Dec 2026: "Cash or Credit column require in invoice page.
same like sale order"). An invoice reads its order's choice; with no order, or an older order that never said, the shop's
credit days decide — the rule a new order defaults to and the sales reports already use.
"""
from decimal import Decimal as D

import pytest

from apps.core.tenancy import tenant_context

from .conftest import seed_basic

pytestmark = pytest.mark.django_db


def test_the_invoice_list_says_cash_or_credit_and_filters_on_it(api, tenant):
    from apps.partners.models import Customer
    from apps.sales.models import SalesInvoice
    from apps.sales.services import OrderService

    _wh, _sup, v, cash_shop = seed_basic(tenant)
    with tenant_context(tenant, tenant.owner):
        credit_shop = Customer.objects.create(code="C-CR", name="Credit Shop", credit_days=15)
        order = OrderService.create(customer=cash_shop, lines=[{"variant": v, "qty": D("1"), "unit_price": None}], source="staff", payment_mode="credit")
        made = {
            "INV-PM-1": SalesInvoice.objects.create(number="INV-PM-1", customer=cash_shop, order=order, status="draft"),  # the order said Credit
            "INV-PM-2": SalesInvoice.objects.create(number="INV-PM-2", customer=cash_shop, status="draft"),  # no order, 0 days: Cash
            "INV-PM-3": SalesInvoice.objects.create(number="INV-PM-3", customer=credit_shop, status="draft"),  # no order, 15 days: Credit
        }

    rows = {r["number"]: r["payment_mode"] for r in api.get("/api/v1/invoices", {"page_size": 50}).data["results"] if r["number"] in made}
    assert rows == {"INV-PM-1": "credit", "INV-PM-2": "cash", "INV-PM-3": "credit"}, rows

    def only(mode):
        return {r["number"] for r in api.get("/api/v1/invoices", {"payment_mode": mode, "page_size": 50}).data["results"] if r["number"] in made}

    assert only("credit") == {"INV-PM-1", "INV-PM-3"}
    assert only("cash") == {"INV-PM-2"}
