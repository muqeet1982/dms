"""
A supplier's bills always agree with its ledger (owner, 17 Dec 2026). Three payments to Keune were typed as vouchers,
which left the bills open, so the same bills were paid again with Make Payment: 8,970,400 too much. The five changes:

  1. a supplier voucher is on the bills by itself
  2. a supplier paid in the last few days is asked about, on Make Payment and on vouchers
  3. a payment above the bills is stopped unless it is marked as an advance
  4. a bank or cash account that does not hold that much is asked about
  5. discount claims (and returns) come off the bills by themselves
"""
from datetime import timedelta
from decimal import Decimal as D

import pytest
from django.utils import timezone

from apps.core.tenancy import tenant_context

from .conftest import cash_id, seed_basic

pytestmark = pytest.mark.django_db

PAY = "/api/v1/accounting/payments"
JV = "/api/v1/accounting/journals"


@pytest.fixture
def maker(tenant):
    """One supplier with no account of its own, and money in the cash box to pay it with."""
    _wh, sup, _v, _c = seed_basic(tenant)
    fund(tenant, "100000")
    return sup


def fund(tenant, amount):
    from apps.accounting.services import Line, PostingService, account_for

    with tenant_context(tenant, tenant.owner):
        PostingService.post([Line(account_for("cash"), debit=D(amount)), Line(account_for("opening_equity"), credit=D(amount))],
                            date_=timezone.localdate() - timedelta(days=60), memo="Cash to start with")


def bill(tenant, supplier, amount, due_in=30, post=True):
    """A posted bill of `amount` (freight only: it needs no goods receipt)."""
    from apps.purchasing.services import PurchaseBillService

    today = timezone.localdate()
    with tenant_context(tenant, tenant.owner):
        b = PurchaseBillService.create(supplier=supplier, freight=D(amount), bill_date=today, due_date=today + timedelta(days=due_in))
        return PurchaseBillService.post(b) if post else b


def voucher(api, tenant, amount, *, account=None, partner=None, kind="cpv", post=True, confirm=True, date=None):
    from apps.accounting.services import account_for

    with tenant_context(tenant):
        payable, cash = str(account or account_for("ap").id), str(account_for("cash").id)
    line = {"account": payable, "debit": str(amount), "credit": 0}
    if partner:
        line.update(partner_type="supplier", partner_id=str(partner.pk))
    return api.post(JV, {"date": str(date or timezone.localdate()), "voucher_type": kind, "memo": "Paid the supplier", "post": post, "confirm_checks": confirm,
                         "lines": [line, {"account": cash, "debit": 0, "credit": str(amount)}]}, format="json")


def pay(api, supplier, amount, bills=None, **extra):
    """Make Payment, from Cash in Hand, on [(bill, amount)]."""
    body = {"direction": "out", "partner_type": "supplier", "partner_id": str(supplier.pk), "amount": str(amount), "method": "cash", "cash_account": cash_id(api),
            "allocations": [{"document_type": "purchase_bill", "document_id": str(b.pk), "amount": str(a)} for b, a in bills or []], **extra}
    return api.post(PAY, body, format="json")


def paid(tenant, *bills):
    with tenant_context(tenant):
        for b in bills:
            b.refresh_from_db()
        return [b.paid_amount for b in bills]


def in_step(tenant, supplier):
    from apps.accounting.supplier_bills import SupplierBills

    with tenant_context(tenant):
        supplier.refresh_from_db()
        assert SupplierBills.difference(supplier) == 0, f"bills {SupplierBills.owed(supplier)}, ledger {SupplierBills.ledger(supplier)}"


def payments(tenant, **f):
    from apps.accounting.models import Payment

    with tenant_context(tenant):
        return list(Payment.objects.filter(**f).order_by("created_at"))


# ------------------------------------------------------------------------------ 1 · vouchers
def test_a_voucher_is_on_the_suppliers_bills_by_itself(api, tenant, maker):
    later, sooner = bill(tenant, maker, "200", due_in=40), bill(tenant, maker, "100", due_in=10)
    r = voucher(api, tenant, "150")
    assert r.status_code == 201, r.content
    assert paid(tenant, sooner, later) == [D("100"), D("50")], "the bill due first is paid first"
    assert sooner.status == "paid" and later.status == "partially_paid"
    [p] = payments(tenant, partner_type="supplier")
    assert (p.amount, p.unallocated, p.status, p.reference) == (D("150"), D("0"), "posted", f"Paid by {r.data['number']}")
    assert str(p.journal_id) == r.data["id"], "its entry is the voucher's own: nothing is posted twice"
    assert api.get(f"{PAY}/{p.id}").data["kind"] == "voucher"
    in_step(tenant, maker)
    # the bill says who paid it
    rows = api.get(f"/api/v1/purchase-bills/{sooner.id}/payments").data
    assert [x["number"] for x in rows] == [p.number]
    # and the voucher's page says which bills it paid
    rows = api.get(PAY, {"journal": r.data["id"], "status": "posted"}).data["results"]
    assert [(x["number"], [a["document_number"] for a in x["allocations"]]) for x in rows] == [(p.number, [sooner.number, later.number])]


def test_a_draft_voucher_touches_no_bill(api, tenant, maker):
    b = bill(tenant, maker, "100")
    r = voucher(api, tenant, "100", post=False)
    assert paid(tenant, b) == [D("0")] and not payments(tenant)
    assert api.post(f"{JV}/{r.data['id']}/post", {"confirm_checks": True}, format="json").status_code == 200
    assert paid(tenant, b) == [D("100")]


def test_a_voucher_corrected_keeps_its_payment_number_and_its_bills(api, tenant, maker):
    first, second = bill(tenant, maker, "100", due_in=10), bill(tenant, maker, "200", due_in=40)
    r = voucher(api, tenant, "120")
    [p] = payments(tenant)
    back = api.post(f"{JV}/{r.data['id']}/reset-to-draft", {}, format="json")
    assert back.status_code == 200, back.content
    assert paid(tenant, first, second) == [D("0"), D("0")], "off the bills while it is being corrected"
    assert payments(tenant)[0].status == "draft"
    in_step(tenant, maker)
    lines = [{**l, "debit": "250" if D(l["debit"]) else 0, "credit": "250" if D(l["credit"]) else 0} for l in back.data["lines"]]
    e = api.patch(f"{JV}/{r.data['id']}", {"lines": lines, "version": back.data["version"], "post": True, "confirm_checks": True}, format="json")
    assert e.status_code == 200, e.content
    assert api.get(f"{JV}/{r.data['id']}").data["status"] == "posted", "Save & post on a draft posts it"
    assert paid(tenant, first, second) == [D("100"), D("150")]
    [again] = payments(tenant)
    assert again.number == p.number and again.amount == D("250") and again.status == "posted"
    in_step(tenant, maker)


def test_a_voucher_posted_again_goes_back_on_the_bills_it_was_on(api, tenant, maker):
    """Its bills had been chosen, not the oldest first: correcting a word on the voucher must not move the money."""
    from apps.accounting.models import PaymentAllocation
    from apps.accounting.services import PaymentService

    old, chosen = bill(tenant, maker, "300", due_in=10), bill(tenant, maker, "100", due_in=40)
    r = voucher(api, tenant, "100")
    with tenant_context(tenant):
        a = PaymentAllocation.objects.get()
        PaymentService._apply(PaymentService._load("purchase_bill", old.pk), "purchase_bill", D("-100"))
        PaymentService._apply(PaymentService._load("purchase_bill", chosen.pk), "purchase_bill", D("100"))
        a.document_id, a.document_number = str(chosen.pk), chosen.number
        a.save()
    api.post(f"{JV}/{r.data['id']}/reset-to-draft", {}, format="json")
    assert paid(tenant, old, chosen) == [D("0"), D("0")]
    assert api.post(f"{JV}/{r.data['id']}/post", {"confirm_checks": True}, format="json").status_code == 200
    assert paid(tenant, old, chosen) == [D("0"), D("100")]
    in_step(tenant, maker)


def test_a_reversed_voucher_opens_its_bills_and_a_reversal_undone_pays_them_again(api, tenant, maker):
    b = bill(tenant, maker, "100")
    r = voucher(api, tenant, "100")
    rev = api.post(f"{JV}/{r.data['id']}/reverse", {}, format="json")
    assert rev.status_code == 201, rev.content
    assert paid(tenant, b) == [D("0")] and payments(tenant)[0].status == "cancelled"
    in_step(tenant, maker)
    again = api.post(f"{JV}/{rev.data['id']}/reverse", {}, format="json")
    assert again.status_code == 201, again.content
    assert paid(tenant, b) == [D("100")]
    assert payments(tenant, status="posted")[0].reference == f"Paid by {r.data['number']}"
    in_step(tenant, maker)


def test_deleting_a_draft_voucher_closes_its_payment(api, tenant, maker):
    bill(tenant, maker, "100")
    r = voucher(api, tenant, "100")
    api.post(f"{JV}/{r.data['id']}/reset-to-draft", {}, format="json")
    assert api.delete(f"{JV}/{r.data['id']}").status_code == 204
    [p] = payments(tenant)
    assert p.status == "cancelled" and "was deleted" in p.notes
    in_step(tenant, maker)


def test_cancelling_the_payment_reverses_its_voucher_once(api, tenant, maker):
    from apps.accounting.models import JournalEntry

    b = bill(tenant, maker, "100")
    r = voucher(api, tenant, "100")
    [p] = payments(tenant)
    c = api.post(f"{PAY}/{p.id}/cancel", {"reason": "entered twice"}, format="json")
    assert c.status_code == 200 and c.data["status"] == "cancelled", c.content
    with tenant_context(tenant):
        je = JournalEntry.objects.get(pk=r.data["id"])
        assert je.status == "reversed" and JournalEntry.objects.filter(source_type="JournalEntry", source_id=str(je.pk)).count() == 1
    assert paid(tenant, b) == [D("0")]
    in_step(tenant, maker)


def test_a_payment_waiting_on_its_draft_voucher_is_not_cancelled_by_itself(api, tenant, maker):
    bill(tenant, maker, "100")
    r = voucher(api, tenant, "100")
    api.post(f"{JV}/{r.data['id']}/reset-to-draft", {}, format="json")
    [p] = payments(tenant)
    c = api.post(f"{PAY}/{p.id}/cancel", {}, format="json")
    assert c.status_code == 422 and c.data["type"] == "held_payment", c.content


def test_a_voucher_above_the_bills_asks_and_the_rest_goes_on_the_next_bill(api, tenant, maker):
    b = bill(tenant, maker, "100")
    r = voucher(api, tenant, "160", confirm=False)
    assert r.status_code == 422 and r.data["type"] == "payment_check", r.content
    assert "100.00 of unpaid bills" in r.data["errors"]["checks"][0] and "60.00" in r.data["errors"]["checks"][0]
    assert api.get(JV, {"voucher_type": "cpv"}).data["count"] == 0, "nothing is left behind by a question"
    assert voucher(api, tenant, "160").status_code == 201
    assert paid(tenant, b) == [D("100")] and payments(tenant)[0].unallocated == D("60")
    in_step(tenant, maker)
    nxt = bill(tenant, maker, "500")
    assert nxt.paid_amount == D("60") and nxt.status == "partially_paid"
    assert payments(tenant)[0].unallocated == 0
    in_step(tenant, maker)


def test_two_suppliers_on_one_payables_account_the_voucher_says_which(api, tenant, maker):
    from apps.accounting.services import account_for
    from apps.partners.models import Supplier

    with tenant_context(tenant, tenant.owner):
        other = Supplier.objects.create(code="S-2", name="Second Maker")
        ap = account_for("ap")
    mine, theirs = bill(tenant, maker, "100"), bill(tenant, other, "100")
    assert [s["name"] for s in api.get(f"{JV}/suppliers", {"account": str(ap.id)}).data] == ["Maker", "Second Maker"]
    asked = voucher(api, tenant, "100", confirm=False)
    assert asked.status_code == 422 and "No supplier is picked" in asked.data["detail"], asked.content
    assert voucher(api, tenant, "100", partner=other, confirm=False).status_code == 201
    assert paid(tenant, mine, theirs) == [D("0"), D("100")]
    in_step(tenant, maker), in_step(tenant, other)


def test_the_shared_account_is_not_the_first_suppliers_once_a_second_uses_it(api, tenant, maker):
    """TDN: Keune's own account is also the company's shared one. A second supplier's voucher must not go on Keune's bills."""
    from apps.accounting.services import account_for
    from apps.partners.models import Supplier

    with tenant_context(tenant, tenant.owner):
        ap = account_for("ap")
        maker.account = ap
        maker.save()
    r = voucher(api, tenant, "10", post=False)
    assert r.data["lines"][0]["partner_id"] == str(maker.pk), "alone on it, it is Keune's"
    with tenant_context(tenant, tenant.owner):
        Supplier.objects.create(code="S-2", name="Second Maker")
    r = voucher(api, tenant, "10", post=False)
    assert r.data["lines"][0]["partner_id"] == ""


# ------------------------------------------------------------------------------ 2 · just paid
def test_a_supplier_just_paid_is_asked_about(api, tenant, maker):
    a, b = bill(tenant, maker, "100", due_in=5), bill(tenant, maker, "100", due_in=50)
    v = voucher(api, tenant, "100", confirm=False)
    assert v.status_code == 201, v.content
    asked = pay(api, maker, "100", [(b, "100")])
    assert asked.status_code == 422 and asked.data["type"] == "payment_check", asked.content
    assert v.data["number"] in asked.data["detail"] and "already paid" in asked.data["detail"]
    assert len(payments(tenant)) == 1
    ok = pay(api, maker, "100", [(b, "100")], confirm_checks=True)
    assert ok.status_code == 201, ok.content
    assert paid(tenant, a, b) == [D("100"), D("100")]
    # the other way round: a voucher after Make Payment
    bill(tenant, maker, "50")
    again = voucher(api, tenant, "50", confirm=False)
    assert again.status_code == 422 and ok.data["number"] in again.data["detail"], again.content


def test_a_payment_of_weeks_ago_or_a_claim_is_not_a_payment_just_made(api, tenant, maker):
    from apps.accounting.models import Payment

    b = bill(tenant, maker, "300")
    assert voucher(api, tenant, "100", date=timezone.localdate() - timedelta(days=8), confirm=False).status_code == 201
    with tenant_context(tenant, tenant.owner):
        Payment.objects.create(number="SET-OFF", direction="out", partner_type="supplier", partner_id=str(maker.pk), partner_name=maker.name, amount=D("1"), unallocated=D("1"), method="adjustment")
    r = pay(api, maker, "50", [(b, "50")])
    assert r.status_code == 201, r.content


# ------------------------------------------------------------------------------ 3 · more than the bills
def test_a_payment_above_the_bills_is_stopped_unless_it_is_an_advance(api, tenant, maker):
    b = bill(tenant, maker, "100")
    r = pay(api, maker, "150", [(b, "100")])
    assert r.status_code == 422 and r.data["type"] == "over_bills" and "50.00" in r.data["detail"], r.content
    assert not payments(tenant) and paid(tenant, b) == [D("0")]
    ok = pay(api, maker, "150", [(b, "100")], advance=True)
    assert ok.status_code == 201, ok.content
    assert D(ok.data["unallocated"]) == D("50")
    in_step(tenant, maker)
    nxt = bill(tenant, maker, "80")
    assert nxt.paid_amount == D("50"), "the advance meets the bill it was waiting for"
    in_step(tenant, maker)


def test_the_trap_of_17_december(api, tenant, maker):
    """The whole balance in Amount, less typed on the bill: the rest went out as an advance without a word."""
    b = bill(tenant, maker, "693")
    assert pay(api, maker, "693", [(b, "205")]).data["type"] == "over_bills"
    assert pay(api, maker, "205", [(b, "205")]).status_code == 201


def test_paisa_of_a_rounded_payment_is_not_an_advance(api, tenant, maker):
    b = bill(tenant, maker, "99.6")
    r = pay(api, maker, "100", [(b, "99.6")])
    assert r.status_code == 201, r.content


def legs(api, supplier):
    """What the Make Payment screen is told about the supplier it pays."""
    return api.get(f"{PAY}/legs", {"direction": "out", "partner_type": "supplier", "partner_id": str(supplier.pk)}).data


def test_an_advance_kept_by_choice_stays_off_the_open_bills(api, tenant, maker):
    """The screen says which bills a payment goes on; on none of them is not "on the oldest one"."""
    b = bill(tenant, maker, "100")
    assert pay(api, maker, "60", auto_allocate=False).data["type"] == "over_bills"
    assert pay(api, maker, "60", auto_allocate=False, advance=True).status_code == 201
    assert paid(tenant, b) == [D("0")]
    in_step(tenant, maker)
    assert bill(tenant, maker, "80").paid_amount == D("60")


def test_a_bill_paid_to_the_paisa_is_paid(api, tenant, maker):
    """Bills carry four decimals, money two: 623,738.90 on a bill of 623,738.9014 left it open with 0.00 to pay."""
    b = bill(tenant, maker, "738.9014")
    assert pay(api, maker, "738.90", [(b, "738.90")]).status_code == 201
    assert paid(tenant, b) == [D("738.90")] and b.status == "paid"
    assert api.get(f"{PAY}/open-documents", {"direction": "out", "partner_type": "supplier", "partner_id": str(maker.pk)}).data == []
    in_step(tenant, maker)


def test_a_suppliers_account_is_not_paid_as_other(api, tenant, maker):
    from apps.accounting.services import account_for

    with tenant_context(tenant):
        payable, rent = str(account_for("ap").id), str(account_for("bank_charges").id)
    body = {"direction": "out", "partner_type": "other", "amount": "50", "method": "cash", "cash_account": cash_id(api)}
    r = api.post(PAY, {**body, "other_account": payable}, format="json")
    assert r.status_code == 422 and r.data["type"] == "supplier_account", r.content
    assert api.post(PAY, {**body, "other_account": rent}, format="json").status_code == 201


def test_an_opening_balance_is_owed_so_paying_it_is_no_advance(api, tenant, maker):
    from apps.partners.services import PartnerOpeningBalance

    with tenant_context(tenant, tenant.owner):
        PartnerOpeningBalance.set(maker, D("70"))
    in_step(tenant, maker)
    assert D(legs(api, maker)["opening_left"]) == D("70")
    assert pay(api, maker, "70").status_code == 201
    assert D(legs(api, maker)["opening_left"]) == 0
    in_step(tenant, maker)
    assert pay(api, maker, "10", confirm_checks=True).data["type"] == "over_bills"
    # the opening balance's money is not taken for a new bill
    assert bill(tenant, maker, "40").paid_amount == 0
    in_step(tenant, maker)


def test_a_cancelled_bill_gives_the_advance_back_and_keeps_a_direct_payment(api, tenant, maker):
    pay(api, maker, "50", advance=True)
    b = bill(tenant, maker, "80")
    assert b.paid_amount == D("50")
    c = api.post(f"/api/v1/purchase-bills/{b.id}/cancel", {"reason": "wrong bill"}, format="json")
    assert c.status_code == 200 and c.data["status"] == "cancelled", c.content
    assert payments(tenant)[0].unallocated == D("50")
    in_step(tenant, maker)
    right = bill(tenant, maker, "90")
    assert right.paid_amount == D("50"), "on the right bill by itself"
    direct = bill(tenant, maker, "30", due_in=60)
    assert pay(api, maker, "30", [(direct, "30")], confirm_checks=True).status_code == 201
    no = api.post(f"/api/v1/purchase-bills/{direct.id}/cancel", {}, format="json")
    assert no.status_code == 422 and no.data["type"] == "bill_paid", no.content
    in_step(tenant, maker)


def test_money_on_a_cancelled_bill_moves_to_the_next_open_one(api, tenant, maker):
    first, second = bill(tenant, maker, "100", due_in=10), bill(tenant, maker, "100", due_in=20)
    voucher(api, tenant, "60")
    assert paid(tenant, first, second) == [D("60"), D("0")]
    assert api.post(f"/api/v1/purchase-bills/{first.id}/cancel", {}, format="json").status_code == 200
    assert paid(tenant, second) == [D("60")]
    in_step(tenant, maker)


# ------------------------------------------------------------------------------ 4 · not enough money
def test_an_account_that_does_not_hold_that_much_is_asked_about(api, tenant, maker):
    b = bill(tenant, maker, "150000")
    r = pay(api, maker, "150000", [(b, "150000")])
    assert r.status_code == 422 and r.data["type"] == "payment_check", r.content
    assert "has 100,000.00" in r.data["detail"] and "-50,000.00" in r.data["detail"], r.data["detail"]
    v = voucher(api, tenant, "150000", confirm=False)
    assert v.status_code == 422 and "-50,000.00" in v.data["detail"], v.content
    assert pay(api, maker, "150000", [(b, "150000")], confirm_checks=True).status_code == 201, "asked, never refused"


def test_money_that_came_in_later_was_not_there_on_the_day(api, tenant, maker):
    b = bill(tenant, maker, "100")
    day = timezone.localdate() - timedelta(days=90)
    r = pay(api, maker, "100", [(b, "100")], date=str(day))
    assert r.status_code == 422 and "had only 0.00" in r.data["detail"], r.content


def test_money_coming_in_asks_nothing(api, tenant, maker):
    from apps.partners.models import Customer

    with tenant_context(tenant):
        shop = Customer.objects.get(code="C-1")
    r = api.post(PAY, {"direction": "in", "partner_type": "customer", "partner_id": str(shop.pk), "amount": "5", "method": "cash", "cash_account": cash_id(api)}, format="json")
    assert r.status_code == 201, r.content


# ------------------------------------------------------------------------------ 5 · claims and returns
def invoice_with_claim(tenant, n, pct="6"):
    """A posted invoice whose discount the maker shares: 6% of 1,000 = 60, half of it the maker's = 30, netted at once."""
    from apps.catalog.models import ProductVariant
    from apps.partners.models import Customer
    from apps.sales.models import SalesInvoice, SalesInvoiceLine
    from apps.sales.services import InvoiceService

    with tenant_context(tenant, tenant.owner):
        tenant.settings = {**(tenant.settings or {}), "claim_settlement": "auto_net_off"}
        tenant.save(update_fields=["settings"])
        disc = D("1000") * D(pct) / 100
        inv = SalesInvoice.objects.create(number=f"INV-C-{n}", customer=Customer.objects.get(code="C-1"), discount_pct=D(pct), subtotal=D("1000"), discount=disc, total=D("1000") - disc, status="draft")
        v = ProductVariant.objects.first()
        SalesInvoiceLine.objects.create(invoice=inv, variant=v, description=v.name, qty=D("10"), unit_price=D("100"), unit_cost=D("60"), discount_amount=disc, line_total=D("1000") - disc)
        return InvoiceService.post(inv)


def test_claims_come_off_the_oldest_bill_by_themselves(api, tenant, maker, django_capture_on_commit_callbacks):
    old, new = bill(tenant, maker, "40", due_in=5), bill(tenant, maker, "500", due_in=50)
    with django_capture_on_commit_callbacks(execute=True):
        invoice_with_claim(tenant, 1)
    assert paid(tenant, old, new) == [D("30"), D("0")]
    with django_capture_on_commit_callbacks(execute=True):
        invoice_with_claim(tenant, 2)
    assert paid(tenant, old, new) == [D("40"), D("20")], "the first bill closed, the rest on the next"
    [p] = payments(tenant, partner_type="supplier")
    assert p.amount == D("60") and p.journal_id is None, "one record for the month, with no entry of its own"
    assert p.reference == f"Discount claims and returns, {timezone.localdate():%B %Y}"
    assert api.get(f"{PAY}/{p.id}").data["kind"] == "set_off"
    in_step(tenant, maker)


def test_a_reopened_invoice_takes_its_claim_off_the_bill_and_puts_the_new_one_on(api, tenant, maker, django_capture_on_commit_callbacks):
    from apps.sales.services import InvoiceService

    b = bill(tenant, maker, "500")
    with django_capture_on_commit_callbacks(execute=True):
        inv = invoice_with_claim(tenant, 1)
    number = payments(tenant)[0].number
    with django_capture_on_commit_callbacks(execute=True), tenant_context(tenant, tenant.owner):
        InvoiceService.reopen(inv)
    assert paid(tenant, b) == [D("0")]
    assert payments(tenant)[0].status == "draft" and payments(tenant)[0].amount == 0
    in_step(tenant, maker)
    with django_capture_on_commit_callbacks(execute=True), tenant_context(tenant, tenant.owner):
        inv.refresh_from_db()
        InvoiceService.post(inv)
    assert paid(tenant, b) == [D("30")]
    [p] = payments(tenant)
    assert p.number == number and p.status == "posted" and p.amount == D("30"), "the same record, not a new one for every edit"
    in_step(tenant, maker)


def test_a_customers_return_puts_its_share_of_the_claim_back(api, tenant, maker, django_capture_on_commit_callbacks):
    from apps.sales.services import CreditNoteService

    b = bill(tenant, maker, "500")
    with django_capture_on_commit_callbacks(execute=True):
        inv = invoice_with_claim(tenant, 1)
    with django_capture_on_commit_callbacks(execute=True), tenant_context(tenant, tenant.owner):
        line = inv.lines.first()
        cn = CreditNoteService.create(customer=inv.customer, invoice=inv, lines=[{"variant": line.variant, "qty": D("5"), "restock": False}], reason="half came back")
        CreditNoteService.post(cn)
    assert paid(tenant, b) == [D("15")], "half the goods, half the claim"
    in_step(tenant, maker)
    with django_capture_on_commit_callbacks(execute=True), tenant_context(tenant, tenant.owner):
        CreditNoteService.delete_posted(cn, reason="entered by mistake")
    assert paid(tenant, b) == [D("30")]
    in_step(tenant, maker)


def test_goods_returned_to_the_supplier_come_off_its_bills(api, tenant, maker, django_capture_on_commit_callbacks):
    from apps.catalog.models import ProductVariant
    from apps.inventory.models import Warehouse
    from apps.purchasing.services import PurchaseReturnService

    b = bill(tenant, maker, "500")
    with django_capture_on_commit_callbacks(execute=True), tenant_context(tenant, tenant.owner):
        ret = PurchaseReturnService.create(supplier=maker, warehouse=Warehouse.objects.get(code="MAIN"), lines=[{"variant": ProductVariant.objects.first(), "qty": D("2"), "unit_cost": D("100")}], reason="broken")
        PurchaseReturnService.post(ret)
    assert paid(tenant, b) == [D("200")]
    in_step(tenant, maker)


def test_a_claim_with_no_open_bill_waits_for_the_next(api, tenant, maker, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        invoice_with_claim(tenant, 1)
    assert payments(tenant)[0].unallocated == D("30")
    in_step(tenant, maker)
    assert bill(tenant, maker, "500").paid_amount == D("30")
    in_step(tenant, maker)


def test_claims_are_not_cancelled_by_hand_and_do_not_lock_a_bill(api, tenant, maker, django_capture_on_commit_callbacks):
    first, second = bill(tenant, maker, "100", due_in=10), bill(tenant, maker, "100", due_in=20)
    with django_capture_on_commit_callbacks(execute=True):
        invoice_with_claim(tenant, 1)
    [p] = payments(tenant)
    no = api.post(f"{PAY}/{p.id}/cancel", {}, format="json")
    assert no.status_code == 422 and no.data["type"] == "set_off", no.content
    assert api.post(f"/api/v1/purchase-bills/{first.id}/cancel", {"reason": "wrong"}, format="json").status_code == 200
    assert paid(tenant, second) == [D("30")]
    in_step(tenant, maker)


def test_one_save_with_many_claims_brings_the_bills_up_to_date_once(tenant, maker, django_capture_on_commit_callbacks):
    bill(tenant, maker, "500")
    with django_capture_on_commit_callbacks() as calls:
        invoice_with_claim(tenant, 1)
        invoice_with_claim(tenant, 2)
    assert sum(1 for c in calls if getattr(c, "supplier_key", None)) == 1


def test_the_nightly_check_catches_up_and_says_when_bills_and_ledger_differ(tenant, maker):
    from apps.accounting.services import Line, PostingService, account_for
    from apps.accounting.tasks import nightly_reconciliation

    b = bill(tenant, maker, "500")
    invoice_with_claim(tenant, 1)   # its set-off missed: nothing ran after the save
    assert paid(tenant, b) == [D("0")]
    said = nightly_reconciliation()[tenant.slug]
    assert paid(tenant, b) == [D("30")] and not [x for x in said if "its bills say" in x], said
    with tenant_context(tenant, tenant.owner):
        PostingService.post([Line(account_for("cash"), debit=D("40")), Line(account_for("ap"), credit=D("40"), partner_type="supplier", partner_id=maker.pk)], memo="Money back")
    assert any("its bills say 470.00 is owed, its ledger 510.00" in x for x in nightly_reconciliation()[tenant.slug])


# ------------------------------------------------------------------------------ around them
def test_the_payment_register_lists_money_only(api, tenant, maker, django_capture_on_commit_callbacks):
    from apps.reports.operational import payment_register

    b = bill(tenant, maker, "500")
    with django_capture_on_commit_callbacks(execute=True):
        invoice_with_claim(tenant, 1)
    v = voucher(api, tenant, "100")
    held = voucher(api, tenant, "50")
    api.post(f"{JV}/{held.data['id']}/reset-to-draft", {}, format="json")
    pay(api, maker, "20", [(b, "20")], confirm_checks=True)
    with tenant_context(tenant):
        rep = payment_register()
    assert sorted((r["method"], D(r["amount"])) for r in rep["rows"]) == [("cash", D("20")), ("voucher", D("100"))]
    assert D(rep["totals"]["out"]) == D("120")
    assert v.data["number"] in [r["reference"].replace("Paid by ", "") for r in rep["rows"]]


def test_money_the_supplier_gives_back_pays_none_of_its_bills(api, tenant, maker):
    b = bill(tenant, maker, "100")
    assert api.get(f"{PAY}/open-documents", {"partner_type": "supplier", "partner_id": str(maker.pk), "direction": "in"}).data == []
    r = api.post(PAY, {"direction": "in", "partner_type": "supplier", "partner_id": str(maker.pk), "amount": "25", "method": "cash", "cash_account": cash_id(api)}, format="json")
    assert r.status_code == 201, r.content
    assert r.data["allocations"] == [] and paid(tenant, b) == [D("0")]
    in_step(tenant, maker)


def test_an_entry_that_undid_a_document_is_not_reversed_by_hand(api, tenant, maker):
    """Reversing it would bring the payment back in the ledger only."""
    b = bill(tenant, maker, "100")
    p = pay(api, maker, "100", [(b, "100")])
    api.post(f"{PAY}/{p.data['id']}/cancel", {"reason": "twice"}, format="json")
    undo = [j for j in api.get(JV, {"source_type": "JournalEntry"}).data["results"]]
    assert len(undo) == 1
    r = api.post(f"{JV}/{undo[0]['id']}/reverse", {}, format="json")
    assert r.status_code == 422 and r.data["type"] == "document_journal", r.content
    in_step(tenant, maker)
