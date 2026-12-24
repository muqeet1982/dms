"""
Owner, 24 Dec 2026: "we do not pay tax to fbr because same tax we paying to keune". With the company's
`sales_tax_paid_to_supplier` on, a tax invoice's sales tax is not owed to FBR: it is kept as income on Sales Tax (Paid To
Supplier), because its cost already holds the tax paid in the supplier's price. A credit note takes it back the same way.
"""
from decimal import Decimal as D

import pytest

from apps.core.tenancy import tenant_context

from .conftest import deliver_invoice
from .test_fbr_other_taxes import _issue, world  # noqa: F401  (world is a fixture)

pytestmark = pytest.mark.django_db
OUT1, OUT2 = "2-01-002-0001", "2-01-002-0002"


def _on(tenant, value=True):
    tenant.settings = {**(tenant.settings or {}), "sales_tax_paid_to_supplier": value}
    tenant.save(update_fields=["settings"])


def _gl(tenant, entry_id):
    from apps.accounting.models import JournalLine

    with tenant_context(tenant):
        lines = list(JournalLine.objects.filter(entry_id=entry_id).select_related("account"))
    assert sum(l.debit for l in lines) == sum(l.credit for l in lines), "the journal balances"
    out = {}
    for l in lines:
        key = l.account.name if l.account.name.startswith("Sales Tax (") else l.account.code
        out[key] = out.get(key, D(0)) + l.debit - l.credit
    return out


def _bill(api, order_id):
    made = api.post(f"/api/v1/sales-orders/{order_id}/invoice", {"apply_tax": True}, format="json")
    assert made.status_code == 201, made.content
    return made.data[0] if isinstance(made.data, list) else made.data


def test_the_tax_stays_as_income_and_nothing_is_owed_to_fbr(api, tenant, world):
    wh, cust, v, tt = world
    _on(tenant)
    # 600 taxable: GST 108, FED 12, Extra 6, Further 18 = 144 of sales tax; WHT 30 → the buyer pays 714
    inv = _bill(api, _issue(api, wh, cust, v)["id"])
    gl = _gl(tenant, inv["journal"])
    assert gl[OUT1] == 0 and gl[OUT2] == 0, "nothing left owed to FBR"
    assert gl["Sales Tax (Paid To Supplier)"] == D("-144"), "the tax is income"

    data = api.get("/api/v1/reports/profit_and_loss").data
    names = [r["name"] for r in data["rows"]]
    assert "Less: Sales Tax" not in names and "Sales Tax" not in names
    revenue = names[: names.index("Total Revenue")]
    assert "Sales Tax (Paid To Supplier)" in revenue
    assert D(data["totals"]["sales_tax"]) == 0

    deliver_invoice(api, inv["id"])
    with tenant_context(tenant, tenant.owner):
        from apps.sales.models import SalesInvoice
        from apps.sales.services import CreditNoteService

        cn = CreditNoteService.create(customer=cust, invoice=SalesInvoice.objects.get(pk=inv["id"]), warehouse=wh,
                                      lines=[{"variant": v, "qty": D("4"), "unit_price": D("150")}])
        CreditNoteService.post(cn)
    back = _gl(tenant, cn.journal_id)
    assert back[OUT1] == 0 and back[OUT2] == 0 and back["Sales Tax (Paid To Supplier)"] == D("144"), "the return takes it back"


def test_switched_off_the_tax_is_owed_to_fbr_as_before(api, tenant, world):
    from apps.accounting.models import PostingRule

    wh, cust, v, tt = world
    inv = _bill(api, _issue(api, wh, cust, v)["id"])
    gl = _gl(tenant, inv["journal"])
    assert gl[OUT1] == D("-108") and "Sales Tax (Paid To Supplier)" not in gl
    with tenant_context(tenant):
        assert not PostingRule.objects.filter(role="sales_tax_paid").exists(), "no account made for a company that does not use it"
