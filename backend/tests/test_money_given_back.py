"""Money given back to a customer settles none of its invoices, and billed goods on the road are not a stock difference (17 Dec 2026)."""
from decimal import Decimal as D

import pytest

from apps.core.tenancy import tenant_context

from .conftest import cash_id, seed_basic
from .test_overdue_after_delivery import _billed, _inv

pytestmark = pytest.mark.django_db
PAY = "/api/v1/accounting/payments"


def test_a_refund_leaves_the_open_invoices_open(api, tenant):
    wh, _s, v, cust = seed_basic(tenant)
    _o, inv = _billed(api, wh, v, cust)
    body = {"direction": "out", "partner_type": "customer", "partner_id": str(cust.id), "amount": "10", "method": "cash", "cash_account": cash_id(api), "confirm_checks": True}
    assert api.get(f"{PAY}/open-documents", {"direction": "out", "partner_type": "customer", "partner_id": str(cust.id)}).data == []
    r = api.post(PAY, body, format="json")
    assert r.status_code == 201, r.content
    assert _inv(tenant, inv["id"]).paid_amount == 0 and D(r.data["unallocated"]) == 10
    doc = [{"document_type": "sales_invoice", "document_id": inv["id"], "amount": "10"}]
    r = api.post(PAY, {**body, "allocations": doc}, format="json")
    assert r.status_code == 422 and r.data["type"] == "wrong_way"
    r = api.post(PAY, {**body, "direction": "in"}, format="json")
    assert r.status_code == 201 and _inv(tenant, inv["id"]).paid_amount == 10, "a receipt still does"


def test_billed_goods_on_the_road_are_counted_once(api, tenant):
    from apps.accounting.reports import inventory_reconciliation
    from apps.sales.models import SalesInvoice

    wh, _s, v, cust = seed_basic(tenant)
    with tenant_context(tenant):
        before = D(inventory_reconciliation()["totals"]["difference"])
    _o, inv = _billed(api, wh, v, cust)
    with tenant_context(tenant):
        got = inventory_reconciliation()["totals"]
        assert D(got["on_van"]) == 0 and D(got["difference"]) == before
        SalesInvoice.objects.filter(pk=inv["id"]).update(status="draft")   # as if issued and not billed yet
        assert D(inventory_reconciliation()["totals"]["on_van"]) > 0
