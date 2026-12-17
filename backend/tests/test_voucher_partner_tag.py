"""
A manual voucher on a supplier's own payables account is that supplier's (2 Dec 2026): TDN's advances to Keune (BRV-00004,
BRV-00005, CPV-00059) were typed on "Trade Payables Keune Pakistan" with no supplier named, so Keune's ledger left them out.
"""
import pytest

from apps.core.tenancy import tenant_context

pytestmark = pytest.mark.django_db


def test_a_voucher_on_a_suppliers_own_account_lands_on_its_ledger(api, tenant):
    from apps.accounting.models import Account
    from apps.accounting.services import account_for
    from apps.partners.models import Supplier

    with tenant_context(tenant, tenant.owner):
        ap = account_for("ap")
        own = Account.objects.create(code="2-01-001-0901", name="Trade Payables Keune", type=ap.type, parent=ap.parent, is_group=False)
        keune = Supplier.objects.create(code="S-KEU", name="Keune", account=own)
        cash = str(account_for("cash").id)
    r = api.post("/api/v1/accounting/journals", {"date": "2026-11-26", "voucher_type": "brv", "memo": "Advance paid to keune against stock",
                                                "lines": [{"account": str(own.id), "debit": "5000", "credit": 0}, {"account": cash, "debit": 0, "credit": "5000"}]}, format="json")
    assert r.status_code == 201, r.content
    line = next(l for l in r.data["lines"] if l["account"] == own.id or str(l["account"]) == str(own.id))
    assert line["partner_type"] == "supplier" and str(line["partner_id"]) == str(keune.id)
    cash_line = next(l for l in r.data["lines"] if str(l["account"]) == cash)
    assert not cash_line["partner_type"], "a shared account is nobody's"
    assert api.post(f"/api/v1/accounting/journals/{r.data['id']}/post", {"confirm_checks": True}, format="json").status_code == 200
    ledger = api.get(f"/api/v1/suppliers/{keune.id}/ledger").data
    assert ledger["closing_balance"] in ("5000.0000", "5000.00", "5000")
