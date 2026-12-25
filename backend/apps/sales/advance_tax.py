"""
Advance income tax, section 236G/236H, that a customer pays to FBR himself (owner, 26 Dec 2026: "some time customer pay
advance income tax and some time it does not and hold and pay by himself. give option to handle that as well").

The bill charged the tax, so the books said: the customer owes it to us, and we owe it to FBR. When the customer keeps
it back and deposits it himself, both go: Dr Advance Income Tax Payable / Cr the customer, on the bill's own date, as if
the bill had never carried it for us — so every month's books, the tax register and the tax summary agree. The bill
keeps its total (what was printed and given); the amount is part of paid_amount, never money (cash_paid). Its proof is
the customer's CPR number: section 161(1B) spares the collector a tax the buyer himself paid.

What we must pay FBR, what is paid and what is left, by bill and by customer: figures() below, read by the Advance
income tax register and the Advance income tax by customer report, so the two always agree.
"""
from collections import defaultdict
from decimal import Decimal

from django.db import transaction
from django.db.models import Sum

from apps.core.audit import AuditService
from apps.core.exceptions import DomainError

Z = Decimal("0")
PAISA = Decimal("0.01")
SOLD = ("posted", "partially_paid", "paid", "overdue", "returned")


def tax_on_bill(inv):
    """The advance income tax still on the bill: what it charged, less what its posted returns gave back."""
    from .models import CreditNote

    back = CreditNote.objects.filter(invoice=inv, status="posted").aggregate(s=Sum("advance_tax_total"))["s"] or Z
    return max((inv.advance_tax_total or Z) - back, Z)


class AdvanceTaxService:
    @staticmethod
    @transaction.atomic
    def customer_pays(inv, reference="", actor=None):
        """The customer pays this bill's advance income tax to FBR himself: off what he owes us, off what we owe FBR."""
        from apps.accounting.services import Line, PostingService, account_for

        from .models import SalesInvoice
        from .services import InvoiceService

        inv = SalesInvoice.objects.select_for_update(of=("self",)).select_related("customer").get(pk=inv.pk)
        reference = (reference or "").strip()[:100]
        if inv.status not in ("posted", "partially_paid", "overdue", "paid"):
            raise DomainError(f"{inv.number} is not a posted bill.", code="advance_tax_not_posted", status_code=400)
        if inv.advance_tax_by_customer:
            raise DomainError(f"{inv.customer.name} already pays the advance income tax of {inv.number} to FBR.", code="advance_tax_already", status_code=400)
        amount = tax_on_bill(inv)
        if amount <= 0:
            raise DomainError(f"{inv.number} has no advance income tax.", code="advance_tax_none", status_code=400)
        if inv.balance < amount - Decimal("0.005"):
            raise DomainError(f"{inv.customer.name} has paid this tax to you: only {max(inv.balance, Z):,.2f} is left on {inv.number}, "
                              f"less than its advance income tax {amount:,.2f}. You pay it to FBR.", code="advance_tax_paid_to_us", status_code=400)
        memo = f"{inv.customer.name} pays the advance income tax of {inv.number} to FBR himself" + (f", CPR {reference}" if reference else "")
        ar = inv.customer.account or account_for("ar", "sales_invoice")
        lines = [Line(account_for("advance_tax_out", "sales_invoice"), debit=amount, description=memo),
                 Line(ar, credit=amount, description=memo, partner_type="customer", partner_id=inv.customer_id)]
        try:
            je = PostingService.post(lines, date_=inv.date, memo=memo, source=inv)
        except DomainError as e:   # the bill's month is closed: today, as any late correction
            if getattr(e, "code", "") != "period_closed":
                raise
            je = PostingService.post(lines, memo=memo, source=inv)
        inv.advance_tax_by_customer, inv.advance_tax_by_customer_ref, inv.advance_tax_by_customer_journal = amount, reference, je
        inv.paid_amount = (inv.paid_amount or Z) + amount
        inv.status = InvoiceService.settle_status(inv)
        inv.save(update_fields=["advance_tax_by_customer", "advance_tax_by_customer_ref", "advance_tax_by_customer_journal", "paid_amount", "status", "updated_at"])
        AuditService.log("invoice.advance_tax_by_customer", inv, after={"amount": str(amount), "cpr": reference, "journal": je.number}, actor=actor)
        return inv

    @staticmethod
    @transaction.atomic
    def undo(inv, reason="", actor=None):
        """Back to us: the customer owes the tax again and we owe it to FBR (its journal reversed on its own date)."""
        from apps.accounting.services import PostingService

        from .models import SalesInvoice
        from .services import InvoiceService

        inv = SalesInvoice.objects.select_for_update(of=("self",)).select_related("customer", "advance_tax_by_customer_journal").get(pk=inv.pk)
        amount = inv.advance_tax_by_customer or Z
        if not amount:
            raise DomainError(f"{inv.customer.name} does not pay the advance income tax of {inv.number} himself.", code="advance_tax_not_by_customer", status_code=400)
        je = inv.advance_tax_by_customer_journal
        rev = None
        if je is not None and je.status == "posted":
            rev = PostingService.reverse_for_repost(je, memo=f"Advance income tax of {inv.number} back on the bill" + (f": {reason}" if reason else ""))
        inv.advance_tax_by_customer, inv.advance_tax_by_customer_ref, inv.advance_tax_by_customer_journal = Z, "", None
        inv.paid_amount = max((inv.paid_amount or Z) - amount, Z)
        inv.status = InvoiceService.settle_status(inv)
        inv.save(update_fields=["advance_tax_by_customer", "advance_tax_by_customer_ref", "advance_tax_by_customer_journal", "paid_amount", "status", "updated_at"])
        AuditService.log("invoice.advance_tax_by_customer_undone", inv, after={"amount": str(amount), "reversal": rev.number if rev else None, "reason": reason}, actor=actor)
        return inv


def _window(qs, field, date_from, date_to):
    if date_from:
        qs = qs.filter(**{f"{field}__gte": date_from})
    if date_to:
        qs = qs.filter(**{f"{field}__lte": date_to})
    return qs


def figures(date_from=None, date_to=None, customers=None):
    """
    Every bill and return of the dates that carried advance income tax, one row each, with the same fields for both
    reports. A bill: Advance Income Tax it charged; Customer Pays FBR Himself; We Pay FBR (the rest, less its returns'
    give-back, which the return's own row shows); Received From Customer and Not Yet Received (the tax's share of what
    is still unpaid on the bill, in proportion). A return: its give-back in minus, all of it ours to give.
    And the cards: also Paid To FBR in the dates, and Left To Pay FBR — the books' balance at the end date, all dates.
    """
    from apps.reports import scope

    from .models import CreditNote, SalesInvoice

    rows = []
    bills = _window(SalesInvoice.objects.filter(status__in=SOLD).filter(scope.invoice_q()), "date", date_from, date_to).filter(advance_tax_total__gt=0).select_related("customer")
    returns = _window(CreditNote.objects.filter(status="posted").filter(scope.credit_q()), "date", date_from, date_to).filter(advance_tax_total__gt=0).select_related("customer", "invoice")
    if customers:
        bills, returns = bills.filter(customer_id__in=customers), returns.filter(customer_id__in=customers)
    given_back = defaultdict(lambda: Z)
    for inv_id, s in CreditNote.objects.filter(status="posted", invoice_id__in=[b.pk for b in bills]).values_list("invoice_id").annotate(s=Sum("advance_tax_total")).values_list("invoice_id", "s"):
        given_back[inv_id] = s or Z

    def who(c):
        return {"customer": c.name, "customer_id": str(c.pk), "ntn_cnic": (c.ntn or c.cnic or "").strip(), "registration": c.fbr_registration_type or ""}

    for b in bills:
        charged, by_customer = b.advance_tax_total or Z, b.advance_tax_by_customer or Z
        ours = max(charged - given_back[b.pk] - by_customer, Z)   # what this bill leaves us to collect for FBR
        # what is still unpaid on the bill, its tax's share by proportion of what the shop still has to pay us
        owed = b.total - (b.credited_amount or Z) - (b.settled_amount or Z) - by_customer
        unpaid = max(b.balance, Z)
        not_yet = (ours * unpaid / owed).quantize(Decimal("0.0001")) if owed > 0 and ours > 0 else Z
        rows.append({"date": b.date, "doc": "Invoice", "number": b.number, "invoice_id": str(b.pk), **who(b.customer),
                     "grand_total": str(b.total + (b.wht_total or Z) - charged), "rate": str(b.advance_tax_rate), "advance_tax": str(charged),
                     "by_customer": str(by_customer), "for_fbr": str(charged - by_customer), "received": str(charged - by_customer - not_yet),
                     "not_received": str(not_yet), "cpr": b.advance_tax_by_customer_ref})
    for c in returns:
        back = c.advance_tax_total or Z
        rows.append({"date": c.date, "doc": "Credit note", "number": c.number + (f" (against {c.invoice.number})" if c.invoice_id else ""), **who(c.customer),
                     "grand_total": str(-(c.total + (c.wht_total or Z) - back)), "rate": str(c.advance_tax_rate), "advance_tax": str(-back),
                     "by_customer": "0", "for_fbr": str(-back), "received": str(-back), "not_received": "0", "cpr": ""})
    rows.sort(key=lambda r: (str(r["date"]), r["number"]))

    return rows, (books(date_from, date_to) if not customers and not scope.active() else None)


DOCS = ("SalesInvoice", "CreditNote")


def books(date_from=None, date_to=None):
    """
    The Advance Income Tax Payable account, split the one way every report reads it: Collected (its bills, returns and
    the tax customers pay FBR themselves, with their reversals) and Paid To FBR (everything else on it: Make Payment to
    the account, a voucher by hand, and their reversals) in the dates; Left To Pay FBR, its balance at the end date.
    """
    from apps.accounting.models import JournalLine, PostingRule

    rule = PostingRule.objects.filter(role="advance_tax_out", document_type="*").select_related("account").first()
    if rule is None:
        return {"collected": Z, "paid": Z, "payments": 0, "left": Z, "account": None}
    lines = JournalLine.objects.filter(entry__status__in=("posted", "reversed"), account=rule.account)
    of_docs = {str(e) for e in lines.filter(entry__source_type__in=DOCS).values_list("entry_id", flat=True)}
    collected = paid = left = Z
    payments = set()
    for l in lines.select_related("entry"):
        e = l.entry
        on = e.date
        if date_to and on > _day(date_to):
            continue
        left += l.credit - l.debit
        if date_from and on < _day(date_from):
            continue
        if e.source_type in DOCS or (e.source_type == "JournalEntry" and e.source_id in of_docs):
            collected += l.credit - l.debit
        else:
            paid += l.debit - l.credit
            payments.add(e.pk)
    return {"collected": collected, "paid": paid, "payments": len(payments), "left": left, "account": rule.account}


def _day(d):
    from django.utils.dateparse import parse_date

    return d if hasattr(d, "year") else parse_date(str(d))


TAX_COLUMNS = ("advance_tax", "by_customer", "for_fbr", "received", "not_received")
TAX_LABELS = {"advance_tax": "Advance Income Tax", "by_customer": "Customer Pays FBR Himself", "for_fbr": "We Pay FBR",
              "received": "Received From Customer", "not_received": "Not Yet Received", "cpr": "CPR No.", "ntn_cnic": "NTN / CNIC",
              "grand_total": "Grand Total", "rate": "Rate %"}


def cards(rows, whole):
    """The same cards on both reports: from the rows, and the FBR side from the books (`whole`, books()) when the report
    is not narrowed to some customers, a customer type or a sale person."""
    s = lambda k, doc=None: sum((Decimal(r[k]) for r in rows if doc is None or r["doc"] == doc), Z)  # noqa: E731
    out = [
        {"label": "Advance Income Tax On Bills", "value": str(s("advance_tax", "Invoice")), "sub": f"{sum(1 for r in rows if r['doc'] == 'Invoice')} invoices"},
        {"label": "Given Back On Returns", "value": str(-s("advance_tax", "Credit note")), "tone": "warning"},
        {"label": "Customer Pays FBR Himself", "value": str(s("by_customer")), "tone": "warning"},
        {"label": "We Pay FBR", "value": str(s("for_fbr")), "sub": "for these dates", "tone": "danger"},
        {"label": "Received From Customers", "value": str(s("received")), "tone": "success"},
        {"label": "Not Yet Received", "value": str(s("not_received")), "sub": "on unpaid bills", "tone": "warning"},
    ]
    if whole is not None:
        out += [{"label": "Paid To FBR", "value": str(whole["paid"]), "sub": f"{whole['payments']} payments", "tone": "success"},
                {"label": "Left To Pay FBR", "value": str(whole["left"]), "sub": "all dates, as the books", "tone": "danger"}]
    return out


def pay_fbr(whole):
    """The report's one button: Make Payment to the Advance Income Tax Payable account, for what is left to pay FBR."""
    if whole is None or whole["account"] is None or whole["left"] <= 0:
        return None
    return {"label": "pay FBR", "icon": "ti-building-bank",
            "to": f"/app/accounting/payments/new?direction=out&partner_type=other&other_account={whole['account'].pk}&amount={whole['left'].quantize(PAISA)}"}
