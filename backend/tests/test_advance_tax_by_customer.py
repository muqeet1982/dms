"""
Advance income tax a customer pays to FBR himself (owner, 26 Dec 2026: "some time customer pay advance income tax and some
time it does not and hold and pay by himself … how much i have to pay fbr and how much customers have to pay"). The bill
(744 Grand Total, 3.72 advance income tax at 0.5%, 30 WHT: 717.72 to pay) is paid 714.00 and the shop keeps the 3.72.
"""
from decimal import Decimal

import pytest

from apps.core.tenancy import tenant_context

from .conftest import cash_id, deliver_invoice
from .test_advance_tax import ADV, AR, _invoice, _journal, _rate
from .test_fbr_other_taxes import _issue, world  # noqa: F401  (world is a fixture)

pytestmark = pytest.mark.django_db
D = Decimal


@pytest.fixture
def bill(api, tenant, world):
    wh, cust, v, _tt = world
    _rate(tenant, cust, "0.5")
    order = _issue(api, wh, cust, v)
    inv = _invoice(api, order["id"], apply_tax=True, post=True)
    assert (D(inv["total"]), D(inv["advance_tax_total"]), D(inv["advance_tax_left"])) == (D("717.72"), D("3.72"), D("3.72"))
    return cust, inv


def _receive(api, cust, inv, amount):
    r = api.post("/api/v1/accounting/payments", {"cash_account": cash_id(api), "direction": "in", "partner_type": "customer", "partner_id": str(cust.id), "amount": amount,
                                                 "method": "cash", "allocations": [{"document_type": "sales_invoice", "document_id": inv["id"], "amount": amount}]}, format="json")
    assert r.status_code == 201, r.content
    return r.data


def _report(api, key, **p):
    r = api.get(f"/api/v1/reports/{key}", p)
    assert r.status_code == 200, r.content
    return r.data, {c["label"]: D(c["value"]) for c in r.data.get("summary") or []}


def test_the_shop_pays_it_to_fbr_himself(api, tenant, bill):
    cust, inv = bill
    _receive(api, cust, inv, "714.00")
    r = api.post(f"/api/v1/invoices/{inv['id']}/advance-tax-by-customer", {"reference": "CPR-2026-123"}, format="json")
    assert r.status_code == 200, r.content
    got = r.data
    assert (got["status"], D(got["balance"]), D(got["cash_paid"]), D(got["advance_tax_by_customer"]), got["advance_tax_by_customer_ref"]) == ("paid", 0, D("714"), D("3.72"), "CPR-2026-123")
    with tenant_context(tenant):
        from apps.sales.models import SalesInvoice

        je = SalesInvoice.objects.get(pk=inv["id"]).advance_tax_by_customer_journal
        assert je.date.isoformat() == inv["date"], "on the bill's own date, as if it never carried it for us"
    assert _journal(tenant, je.pk) == {ADV: D("3.72"), AR: D("-3.72")}, "off what we owe FBR, off what the shop owes us"

    reg, cards = _report(api, "advance_tax_register")
    row = reg["rows"][0]
    assert (D(row["advance_tax"]), D(row["by_customer"]), D(row["for_fbr"]), D(row["received"]), D(row["not_received"]), row["cpr"]) == (D("3.72"), D("3.72"), 0, 0, 0, "CPR-2026-123")
    assert (cards["Customer Pays FBR Himself"], cards["We Pay FBR"], cards["Paid To FBR"], cards["Left To Pay FBR"]) == (D("3.72"), 0, 0, 0)
    assert reg["action"] is None, "nothing to pay FBR"
    by, by_cards = _report(api, "advance_tax_by_customer")
    assert by_cards == cards and {k: D(v) for k, v in by["totals"].items() if k != "invoices"} == {
        "advance_tax": D("3.72"), "given_back": 0, "by_customer": D("3.72"), "for_fbr": 0, "received": 0, "not_received": 0}
    summary, _ = _report(api, "tax_summary")
    assert any(r["code"] == ADV and D(r["net_payable"]) == 0 for r in summary["rows"]), "the tax summary reads it the same way"
    rep, _ = _report(api, "sales_by_rep", delivery="All Sales")
    assert D(rep["totals"]["pending"]) == 0 and D(rep["totals"]["received"]) == D("714")
    assert "advance income tax" not in rep["rows"][0]["pending_note"]
    daily, daily_cards = _report(api, "daily_sales")
    assert (daily_cards["Received"], daily_cards["Outstanding"]) == (D("714"), 0)

    # the bill cannot be reopened or cancelled with it on: undo it first
    assert api.post(f"/api/v1/invoices/{inv['id']}/reopen", {}, format="json").data["type"] == "advance_tax_by_customer"


def test_refused_when_the_shop_paid_the_tax_to_us(api, bill):
    cust, inv = bill
    _receive(api, cust, inv, "717.72")
    r = api.post(f"/api/v1/invoices/{inv['id']}/advance-tax-by-customer", {}, format="json")
    assert r.status_code == 400 and r.data["type"] == "advance_tax_paid_to_us", r.data


def test_undo_puts_it_back_on_the_bill(api, tenant, bill):
    cust, inv = bill
    assert api.post(f"/api/v1/invoices/{inv['id']}/advance-tax-by-customer", {}, format="json").status_code == 200
    _reg, cards = _report(api, "advance_tax_register")
    assert (cards["We Pay FBR"], cards["Not Yet Received"], cards["Left To Pay FBR"]) == (0, 0, 0)
    r = api.post(f"/api/v1/invoices/{inv['id']}/advance-tax-back", {}, format="json")
    assert r.status_code == 200, r.content
    assert (D(r.data["balance"]), D(r.data["advance_tax_by_customer"])) == (D("717.72"), 0)
    reg, cards = _report(api, "advance_tax_register")
    assert (cards["We Pay FBR"], cards["Not Yet Received"], cards["Left To Pay FBR"]) == (D("3.72"), D("3.72"), D("3.72"))
    assert reg["action"]["label"] == "pay FBR" and "amount=3.72" in reg["action"]["to"]


def test_a_return_after_it_gives_no_tax_back(api, tenant, bill):
    cust, inv = bill
    deliver_invoice(api, inv["id"])
    assert api.post(f"/api/v1/invoices/{inv['id']}/advance-tax-by-customer", {}, format="json").status_code == 200
    from apps.sales.models import SalesInvoice
    from apps.sales.services import CreditNoteService

    with tenant_context(tenant, tenant.owner):
        b = SalesInvoice.objects.get(pk=inv["id"])
        line = b.lines.first()
        cn = CreditNoteService.post(CreditNoteService.create(customer=b.customer, invoice=b, reason="one back",
                                                             lines=[{"variant": line.variant, "qty": "1", "unit_price": str(line.unit_price), "unit_cost": str(line.unit_cost), "condition": "good", "restock": True}]))
    assert cn.advance_tax_total == 0, "the shop pays its tax to FBR: none of it is ours to give back"
    _reg, cards = _report(api, "advance_tax_register")
    assert (cards["Given Back On Returns"], cards["Left To Pay FBR"]) == (0, 0)


def test_paid_to_fbr_and_what_is_left(api, tenant, bill):
    cust, inv = bill
    _receive(api, cust, inv, "717.72")
    reg, cards = _report(api, "advance_tax_register")
    assert (cards["We Pay FBR"], cards["Received From Customers"], cards["Left To Pay FBR"]) == (D("3.72"), D("3.72"), D("3.72"))
    account = reg["action"]["to"].split("other_account=")[1].split("&")[0]
    paid = api.post("/api/v1/accounting/payments", {"direction": "out", "partner_type": "other", "other_account": account, "amount": "3.72", "method": "cash",
                                                    "cash_account": cash_id(api), "reference": "CPR-FBR-1"}, format="json")
    assert paid.status_code == 201, paid.content
    reg, cards = _report(api, "advance_tax_register")
    assert (cards["We Pay FBR"], cards["Paid To FBR"], cards["Left To Pay FBR"]) == (D("3.72"), D("3.72"), 0)
    assert reg["action"] is None
    summary, _ = _report(api, "tax_summary")
    assert any(r["code"] == ADV and D(r["output_tax"]) == D("3.72") for r in summary["rows"]), "a payment to FBR is not less tax collected"
