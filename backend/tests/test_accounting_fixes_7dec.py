"""
Owner, 7 Dec 2026 ("2 = yes"): the accounting gaps found while writing the accounting guide, fixed —
- the year-end close could never post (every period closed first, then its entry refused by the closed last period);
- a bounced cheque went to the generic receivable/payable, and an outgoing one with withholding did not balance;
- payments never brought a customer's or supplier's opening balance down in Outstanding;
- period checks, company-claim cancel and the company code were open to anyone; a View-only user could add posting rules.
"""
from decimal import Decimal as D

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.core.tenancy import tenant_context

from .conftest import cash_id, deliver_invoice, issue_order, seed_basic

pytestmark = pytest.mark.django_db


def _gl(tenant, account, **flt):
    from django.db.models import Sum

    from apps.accounting.models import GL_LIVE, JournalLine

    with tenant_context(tenant):
        t = JournalLine.objects.filter(account=account, entry__status__in=GL_LIVE, **flt).aggregate(d=Sum("debit"), c=Sum("credit"))
        return (t["d"] or 0) - (t["c"] or 0)


# ── year end ────────────────────────────────────────────────────────────────────────────────────────────────────
def test_the_year_closes_and_its_income_statement_still_reads_the_year(api, tenant):
    from apps.accounting.coa_template import ensure_fiscal_year
    from apps.accounting.models import Account, JournalEntry
    from apps.accounting.services import Line, PeriodService, PostingService, account_for

    today = timezone.localdate()
    with tenant_context(tenant, tenant.owner):
        fy = ensure_fiscal_year(tenant, today)
        cash = Account.objects.get(code="1-01-001-0001")
        sales = Account.objects.get(code="4-01-001-0001")
        rent = Account.objects.filter(type="expense", is_group=False).first()
        PostingService.post([Line(cash, debit=D("1000")), Line(sales, credit=D("1000"))], date_=today, memo="a sale")
        PostingService.post([Line(rent, debit=D("400")), Line(cash, credit=D("400"))], date_=today, memo="an expense")
        for p in fy.periods.all():
            PeriodService.close(p, force=True)
        je = PostingService.close_fiscal_year(fy)
        fy.refresh_from_db()
        assert je is not None and je.type == "closing" and fy.status == "closed"
        assert JournalEntry.objects.get(pk=je.pk).total_debit == D("1000")
        re = account_for("retained_earnings")
    assert _gl(tenant, sales) == 0 and _gl(tenant, rent) == 0, "income and expense emptied"
    assert _gl(tenant, re) == D("-600"), "the profit is in retained earnings"

    pl = api.get("/api/v1/reports/profit_and_loss", {"date_from": fy.start.isoformat(), "date_to": fy.end.isoformat()}).data
    assert D(pl["totals"]["net_profit"]) == D("600"), "the year's own trading, not its closing"
    bs = api.get("/api/v1/reports/balance_sheet", {"as_of": fy.end.isoformat()}).data
    unclosed = [r for r in bs["rows"] if r["name"] == "Current year profit (unclosed)"][0]
    assert D(unclosed["amount"]) == 0 and bs["totals"]["balanced"], "counted once, in retained earnings"

    with tenant_context(tenant, tenant.owner):
        from apps.core.exceptions import DomainError

        with pytest.raises(DomainError):
            PostingService.post([Line(cash, debit=D("1")), Line(sales, credit=D("1"))], date_=today, memo="into a closed year")


# ── bounced cheques ─────────────────────────────────────────────────────────────────────────────────────────────
@pytest.fixture
def bank(tenant):
    from apps.accounting.models import Account, BankAccount

    with tenant_context(tenant, tenant.owner):
        acct = Account.objects.filter(type="asset", is_group=False).exclude(code="1-01-001-0001").first()
        return BankAccount.objects.create(name="Current", bank="HBL", branch="Mall", account_no="1", account=acct)


def test_a_bounced_cheque_goes_back_on_the_customers_own_account(api, tenant, bank):
    from apps.accounting.models import Account
    from apps.accounting.services import account_for

    wh, _s, v, cust = seed_basic(tenant)
    with tenant_context(tenant, tenant.owner):
        ar = account_for("ar")
        own = Account.objects.create(code=f"{ar.parent.code}-0999", name="Salon One", type=ar.type, is_group=False, level=ar.level, parent=ar.parent)
        cust.account = own
        cust.save(update_fields=["account"])
    o = api.post("/api/v1/sales-orders", {"customer": str(cust.id), "warehouse": str(wh.id), "confirm": True, "payment_mode": "credit",
                                          "lines": [{"variant": str(v.id), "qty": "2"}]}, format="json").data
    issue_order(api, o["id"])
    inv = api.post(f"/api/v1/sales-orders/{o['id']}/invoice", {"post": True}, format="json").data[0]
    deliver_invoice(api, inv["id"])
    owed = _gl(tenant, own)
    r = api.post("/api/v1/accounting/payments", {"direction": "in", "partner_type": "customer", "partner_id": str(cust.id), "amount": "300", "method": "cheque",
                                                 "bank_account": str(bank.pk), "cheque_no": "555", "cheque_date": timezone.localdate().isoformat(),
                                                 "allocations": [{"document_type": "sales_invoice", "document_id": inv["id"], "amount": "300"}]}, format="json")
    assert r.status_code == 201, r.content
    assert _gl(tenant, own) == owed - 300
    generic = _gl(tenant, ar)
    assert api.post(f"/api/v1/accounting/payments/{r.data['id']}/cheque/bounced", {}, format="json").status_code == 200
    assert _gl(tenant, own) == owed, "owed again on the customer's own account"
    assert _gl(tenant, ar) == generic, "the generic receivable is untouched"
    assert api.get(f"/api/v1/invoices/{inv['id']}").data["status"] != "paid"


def test_an_outgoing_cheque_with_withholding_can_bounce(api, tenant, bank):
    from apps.accounting.services import account_for

    _wh, sup, _v, _c = seed_basic(tenant)
    r = api.post("/api/v1/accounting/payments", {"direction": "out", "partner_type": "supplier", "partner_id": str(sup.id), "amount": "1000", "withholding_amount": "100",
                                                 "method": "cheque", "bank_account": str(bank.pk), "cheque_no": "8001", "cheque_date": timezone.localdate().isoformat(),
                                                 "advance": True, "confirm_checks": True}, format="json")
    assert r.status_code == 201, r.content
    with tenant_context(tenant):
        wht = account_for("withholding_payable", "payment")
    assert _gl(tenant, wht) == D("-100")
    b = api.post(f"/api/v1/accounting/payments/{r.data['id']}/cheque/bounced", {}, format="json")
    assert b.status_code == 200, b.content
    assert _gl(tenant, wht) == 0, "the tax withheld is no longer owed"


# ── outstanding with an opening balance ─────────────────────────────────────────────────────────────────────────
def test_money_put_to_no_invoice_pays_the_opening_balance(api, tenant):
    from apps.partners.services import CustomerService

    _wh, _s, _v, cust = seed_basic(tenant)
    with tenant_context(tenant, tenant.owner):
        cust.opening_balance = D("5000")
        cust.save(update_fields=["opening_balance"])
        assert CustomerService.outstanding(cust) == D("5000")
    r = api.post("/api/v1/accounting/payments", {"direction": "in", "partner_type": "customer", "partner_id": str(cust.id), "amount": "2000", "method": "cash",
                                                 "cash_account": cash_id(api)}, format="json")
    assert r.status_code == 201, r.content
    with tenant_context(tenant, tenant.owner):
        cust.refresh_from_db()
        assert CustomerService.outstanding(cust) == D("3000")
    assert api.post(f"/api/v1/accounting/payments/{r.data['id']}/cancel", {"reason": "wrong"}, format="json").status_code == 200
    with tenant_context(tenant, tenant.owner):
        assert CustomerService.outstanding(cust) == D("5000"), "a cancelled receipt pays nothing"


# ── permission checks ───────────────────────────────────────────────────────────────────────────────────────────
def _client(tenant, email, perms):
    from apps.accounts.models import User
    from apps.accounts.services import RoleService, UserService

    with tenant_context(tenant, tenant.owner):
        role = RoleService.create_role(tenant, email.split("@")[0], perms)
        UserService.create_tenant_user(tenant, email.split("@")[0], email=email, password="Abcd-1234", roles=[role], warehouses=[])
        User.objects.filter(email=email).update(must_change_password=False)
    c = APIClient()
    login = c.post("/api/v1/auth/login", {"identifier": email, "password": "Abcd-1234"}, format="json")
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {login.data['access']}", HTTP_X_TENANT_ID=str(tenant.id))
    return c


def test_actions_that_were_open_to_anyone(api, tenant):
    from apps.accounting.coa_template import ensure_fiscal_year
    from apps.accounting.models import AccountingPeriod

    with tenant_context(tenant, tenant.owner):
        ensure_fiscal_year(tenant, timezone.localdate())
        period = AccountingPeriod.objects.first()
    clerk = _client(tenant, "clerk@probe.pk", ["sales.view_sales_order"])
    assert clerk.get(f"/api/v1/accounting/periods/{period.pk}/checks").status_code == 403
    assert clerk.post("/api/v1/settings/numbering/company-code", {"code": "HACK"}, format="json").status_code == 403
    assert clerk.get("/api/v1/settings/numbering/company-code").status_code == 403
    assert clerk.post("/api/v1/company-claims/00000000-0000-0000-0000-000000000000/cancel", {}, format="json").status_code == 403

    reader = _client(tenant, "reader@probe.pk", ["settings.view_numbering", "settings.view_posting_rule", "accounting.view_period"])
    assert reader.get("/api/v1/settings/numbering/company-code").status_code == 200
    assert reader.post("/api/v1/settings/numbering/company-code", {"code": "HACK"}, format="json").status_code == 403
    assert reader.get(f"/api/v1/accounting/periods/{period.pk}/checks").status_code == 200
    assert reader.post("/api/v1/settings/posting-rules", {"key": "cash", "account": None}, format="json").status_code == 403
    assert reader.post("/api/v1/settings/numbering", {"document_type": "x", "prefix": "X"}, format="json").status_code == 403

    assert api.post("/api/v1/settings/numbering/company-code", {"code": "ALP"}, format="json").status_code == 200, "the owner still can"
