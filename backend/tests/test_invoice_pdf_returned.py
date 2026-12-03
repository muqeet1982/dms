"""
The invoice PDF tells a return from a payment (owner, 3 Dec 2026: "TDN-INV-00851 68,641.74 is return but showing paid in
pdf, print"). It printed Paid = everything that settled the invoice, the credit note included.
"""
from decimal import Decimal as D

import pytest

from apps.core.tenancy import tenant_context

from .test_sales_by_rep import _billed, world  # noqa: F401 — fixtures

pytestmark = pytest.mark.django_db


def test_the_pdf_prints_paid_and_returned_apart(api, tenant, world, monkeypatch):
    from django.template import loader

    from apps.accounting.services import PaymentService
    from apps.delivery.models import DeliveryNote
    from apps.sales.models import SalesInvoice
    from apps.sales.services import CreditNoteService

    w = world
    order = _billed(api, tenant, w, w["rep"], "4", "cash")   # 400
    with tenant_context(tenant, tenant.owner):
        inv = SalesInvoice.objects.get(order_id=order.pk)
        DeliveryNote.objects.filter(order_id=order.pk).update(status="delivered")
        line = inv.lines.first()
        cn = CreditNoteService.post(CreditNoteService.create(customer=inv.customer, invoice=inv, reason="back", lines=[
            {"variant": line.variant, "qty": D("1"), "unit_price": str(line.unit_price), "unit_cost": str(line.unit_cost), "condition": "damaged", "restock": False}]))
        inv.refresh_from_db()
        PaymentService.record(direction="in", partner_type="customer", partner_id=str(w["cust"].id), amount=inv.balance, method="cash",
                              allocations=[{"document_type": "sales_invoice", "document_id": str(inv.pk), "amount": inv.balance}], auto_allocate=False)
        inv.refresh_from_db()
        assert inv.balance == 0 and inv.credited_amount == D("100") and inv.cash_paid == D("300")

    seen = []
    real = loader.render_to_string
    monkeypatch.setattr(loader, "render_to_string", lambda name, context=None, *a, **k: seen.append(real(name, context, *a, **k)) or seen[-1])
    r = api.get(f"/api/v1/invoices/{inv.pk}/pdf")
    assert r.status_code == 200, r.content
    html = next(h for h in seen if "Balance due" in h)
    assert '<td class="l">Paid</td><td class="r">300.00</td>' in html, "the money that came in"
    assert '<td class="l">Returned</td><td class="r">100.00</td>' in html
    assert cn.number not in html, "no credit note number under it (owner, 3 Dec 2026)"
    assert '<td class="l">Paid</td><td class="r">400.00</td>' not in html
