"""
Owner, 13 Dec 2026 ("Start fixing the open accounting issues? — yes"): the issues left open from the 7 Dec guide —
- the general ledger stopped at 5,000 lines, and its closing balance with it;
- the trial balance added only leaf accounts: below the level asked for nothing counted, and a parent shown with its
  sub-account counted twice;
- ageing "as of" a past day aged today's open bills from that day instead of what was owed then;
- a bank's opening balance was shown on the bank screen but never posted to the ledger;
- re-posts dated in the past (expense paid, opening corrected) reversed the old entry today, counting both in between;
- reset-to-draft could un-post a journal in a closed month;
- two-step dispatch could not balance (retired).
"""
from datetime import timedelta
from decimal import Decimal as D

import pytest
from django.utils import timezone

from apps.core.tenancy import tenant_context

pytestmark = pytest.mark.django_db


def _books(tenant):
    from apps.accounting.coa_template import ensure_fiscal_year
    from apps.accounting.models import Account

    today = timezone.localdate()
    with tenant_context(tenant, tenant.owner):
        for back in (0, 200):
            ensure_fiscal_year(tenant, today - timedelta(days=back))
        return {"cash": Account.objects.get(code="1-01-001-0001"), "sales": Account.objects.get(code="4-01-001-0001"),
                "rent": Account.objects.filter(type="expense", is_group=False).first(), "today": today}


def _gl(tenant, account, **flt):
    from django.db.models import Sum

    from apps.accounting.models import GL_LIVE, JournalLine

    with tenant_context(tenant):
        t = JournalLine.objects.filter(account=account, entry__status__in=GL_LIVE, **flt).aggregate(d=Sum("debit"), c=Sum("credit"))
        return (t["d"] or 0) - (t["c"] or 0)


# ── general ledger ──────────────────────────────────────────────────────────────────────────────────────────────
def test_the_general_ledger_has_every_line(api, tenant):
    from apps.accounting.models import JournalLine
    from apps.accounting.services import Line, PostingService

    b = _books(tenant)
    with tenant_context(tenant, tenant.owner):
        je = PostingService.post([Line(b["cash"], debit=D("5001")), Line(b["sales"], credit=D("5001"))], date_=b["today"], memo="one big day")
        # 5,001 one-rupee lines on the cash side, made directly: the ledger used to stop at 5,000
        cash_line = je.lines.get(account=b["cash"])
        JournalLine.objects.bulk_create([JournalLine(tenant=tenant, entry=je, account=b["cash"], debit=D("1"), credit=D("0"), sequence=10 + i) for i in range(5000)])
        cash_line.debit = D("1")
        cash_line.save(update_fields=["debit"])
    r = api.get("/api/v1/reports/general_ledger", {"account": str(b["cash"].id), "date_from": b["today"].isoformat(), "date_to": b["today"].isoformat()}).data
    assert len(r["rows"]) == 5001 and D(r["totals"]["closing"]) == D("5001")


# ── trial balance ───────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("level", [1, 2, 3, 4, 5])
def test_the_trial_balance_balances_at_every_level(api, tenant, level):
    from apps.accounting.models import Account
    from apps.accounting.services import Line, PostingService

    b = _books(tenant)
    with tenant_context(tenant, tenant.owner):
        # a sub-account under a posting account: the parent and the child both show at level 5
        sub = Account.objects.create(code=b["sales"].code + "-01", name="Sales – Salons", level=5, parent=b["sales"], type="income", is_group=False)
        PostingService.post([Line(b["cash"], debit=D("1000")), Line(b["sales"], credit=D("600")), Line(sub, credit=D("400"))], date_=b["today"], memo="sales")
        PostingService.post([Line(b["rent"], debit=D("250")), Line(b["cash"], credit=D("250"))], date_=b["today"], memo="rent")
    tb = api.get("/api/v1/reports/trial_balance", {"date_from": b["today"].isoformat(), "date_to": b["today"].isoformat(), "level": level}).data
    assert tb["totals"]["balanced"], tb["totals"]
    assert D(tb["totals"]["closing_debit"]) > 0
    if level >= 4:
        assert D(tb["totals"]["closing_debit"]) == D("1000"), "cash 750 + rent 250, the sub-account not counted twice"


# ── ageing as of a past day ─────────────────────────────────────────────────────────────────────────────────────
def test_receivables_ageing_on_a_past_day_reads_what_was_owed_then(api, tenant):
    from apps.accounting.services import Line, PostingService, account_for
    from apps.partners.models import Customer

    b = _books(tenant)
    t = b["today"]
    with tenant_context(tenant, tenant.owner):
        c = Customer.objects.create(code="C-AG", name="Ageing Salon")
        ar = account_for("ar")
        PostingService.post([Line(ar, debit=D("1000"), partner_type="customer", partner_id=c.pk), Line(b["sales"], credit=D("1000"))], date_=t - timedelta(days=100), memo="old sale")
        PostingService.post([Line(b["cash"], debit=D("1000")), Line(ar, credit=D("1000"), partner_type="customer", partner_id=c.pk)], date_=t - timedelta(days=10), memo="paid since")
        PostingService.post([Line(ar, debit=D("300"), partner_type="customer", partner_id=c.pk), Line(b["sales"], credit=D("300"))], date_=t - timedelta(days=5), memo="raised since")
    then = (t - timedelta(days=55)).isoformat()
    row = [r for r in api.get("/api/v1/reports/ar_ageing", {"as_of": then}).data["rows"] if r["code"] == "C-AG"]
    assert row and D(row[0]["total"]) == D("1000"), "paid since, still owed then; raised since, not yet"
    assert D(row[0]["31-60"]) == D("1000"), "45 days old on that day"


def test_payables_ageing_on_a_past_day_reads_what_was_owed_then(api, tenant):
    from apps.accounting.services import Line, PostingService, account_for
    from apps.partners.models import Supplier

    b = _books(tenant)
    t = b["today"]
    with tenant_context(tenant, tenant.owner):
        s = Supplier.objects.create(code="S-AG", name="Ageing Maker")
        ap = account_for("ap")
        PostingService.post([Line(b["rent"], debit=D("800")), Line(ap, credit=D("800"), partner_type="supplier", partner_id=s.pk)], date_=t - timedelta(days=20), memo="a bill")
        PostingService.post([Line(ap, debit=D("800"), partner_type="supplier", partner_id=s.pk), Line(b["cash"], credit=D("800"))], date_=t - timedelta(days=2), memo="paid")
    row = [r for r in api.get("/api/v1/reports/ap_ageing", {"as_of": (t - timedelta(days=12)).isoformat()}).data["rows"] if r["code"] == "S-AG"]
    assert row and D(row[0]["total"]) == D("800")


# ── bank opening balance ────────────────────────────────────────────────────────────────────────────────────────
def test_a_banks_opening_balance_is_posted(api, tenant):
    from apps.accounting.services import account_for

    b = _books(tenant)
    day = (b["today"] - timedelta(days=30)).isoformat()
    r = api.post("/api/v1/accounting/bank-accounts", {"name": "Test Bank", "bank": "HBL", "opening_balance": "50000", "opening_balance_date": day}, format="json")
    assert r.status_code == 201, r.content
    bank = r.data
    with tenant_context(tenant, tenant.owner):
        from apps.accounting.models import Account, BankAccount

        ba = BankAccount.objects.get(pk=bank["id"])
        acct = Account.objects.get(pk=ba.account_id)
        assert ba.opening_journal is not None and ba.opening_journal.date.isoformat() == day and ba.opening_journal.type == "opening"
        equity = account_for("opening_equity")
    assert _gl(tenant, acct) == D("50000") and _gl(tenant, equity) == D("-50000")
    listed = [x for x in api.get("/api/v1/accounting/bank-accounts").data if x["id"] == bank["id"]][0]
    assert D(listed["balance"]) == D("50000"), "shown once: from the ledger, not the ledger plus the field"
    tb = api.get("/api/v1/reports/trial_balance", {"date_from": b["today"].isoformat(), "date_to": b["today"].isoformat()}).data
    assert tb["totals"]["balanced"]

    # corrected: the old entry is reversed on its own day, the new one posted
    r = api.patch(f"/api/v1/accounting/bank-accounts/{bank['id']}", {"opening_balance": "60000"}, format="json")
    assert r.status_code == 200, r.content
    assert _gl(tenant, acct) == D("60000")
    with tenant_context(tenant, tenant.owner):
        from apps.accounting.models import JournalEntry

        old = JournalEntry.objects.filter(source_type="BankAccount", status="reversed").get()
        assert old.reversed_by_entry.date == old.date, "no day where both openings count"
    assert _gl(tenant, acct, entry__date__lte=b["today"] - timedelta(days=1)) == D("60000")

    # a rename leaves the opening alone
    assert api.patch(f"/api/v1/accounting/bank-accounts/{bank['id']}", {"branch": "Gulberg"}, format="json").status_code == 200
    assert _gl(tenant, acct) == D("60000")


def test_the_charts_own_opening_field_cannot_be_typed(api, tenant):
    b = _books(tenant)
    r = api.patch(f"/api/v1/accounting/accounts/{b['rent'].id}", {"opening_balance": "999"}, format="json")
    assert r.status_code in (200, 400)
    with tenant_context(tenant, tenant.owner):
        b["rent"].refresh_from_db()
        assert b["rent"].opening_balance == 0, "one-sided: it would unbalance the trial balance"


# ── re-posts and reset-to-draft ─────────────────────────────────────────────────────────────────────────────────
def test_an_opening_correction_reverses_on_the_old_day(tenant):
    from apps.partners.models import Customer
    from apps.partners.services import PartnerOpeningBalance

    b = _books(tenant)
    day = b["today"] - timedelta(days=60)
    with tenant_context(tenant, tenant.owner):
        c = Customer.objects.create(code="C-OB", name="Opening Salon")
        PartnerOpeningBalance.set(c, D("5000"), as_of=day)
        first = c.opening_journal
        PartnerOpeningBalance.set(c, D("7000"), as_of=day)
        first.refresh_from_db()
        assert first.status == "reversed" and first.reversed_by_entry.date == day


def test_reset_to_draft_refuses_a_closed_month(api, tenant):
    from apps.accounting.services import Line, PeriodService, PostingService

    b = _books(tenant)
    with tenant_context(tenant, tenant.owner):
        je = PostingService.post([Line(b["cash"], debit=D("10")), Line(b["sales"], credit=D("10"))], date_=b["today"], memo="manual")
        PeriodService.close(je.period, force=True)
    r = api.post(f"/api/v1/accounting/journals/{je.id}/reset-to-draft", {}, format="json")
    assert r.status_code in (400, 422) and "closed month" in str(r.data), r.content


def test_two_step_dispatch_is_retired(tenant):
    tenant.settings = {**(tenant.settings or {}), "two_step_dispatch": True}
    assert tenant.setting("two_step_dispatch") is False
