"""
PostingService: the ONLY place that creates JournalEntry rows (§10.2).
Every method builds balanced lines from the PostingRule mapping and posts atomically.
"""
from datetime import date
from decimal import Decimal

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from apps.core.audit import AuditService
from apps.core.exceptions import DomainError
from apps.core.numbering import next_number
from apps.core.tenancy import get_current_tenant, get_current_user

from .coa_template import ensure_fiscal_year
from .models import GL_LIVE, Account, AccountingPeriod, Expense, FiscalYear, JournalEntry, JournalLine, OpeningBalanceBatch, Payment, PaymentAllocation, PostingRule
from .supplier_bills import PaymentChecks, SupplierBills

Q4 = Decimal("0.0001")


def q4(v):
    return Decimal(v or 0).quantize(Q4)


class Line:
    __slots__ = ("account", "debit", "credit", "description", "partner_type", "partner_id", "cost_centre", "tax_type")

    def __init__(self, account, debit=0, credit=0, description="", partner_type="", partner_id="", cost_centre=None, tax_type=None):
        self.account, self.debit, self.credit = account, q4(debit), q4(credit)
        self.description, self.partner_type, self.partner_id, self.cost_centre, self.tax_type = description[:200], partner_type, str(partner_id or ""), cost_centre, tax_type


def account_for(role, document_type="*"):
    rule = PostingRule.objects.filter(role=role, document_type=document_type).select_related("account").first() or PostingRule.objects.filter(role=role, document_type="*").select_related("account").first()
    if rule is None:
        raise DomainError(f"No posting rule for role '{role}'. Configure Settings → Posting rules.")
    return rule.account


def account_or(role, fallback_role, document_type="*"):
    """account_for(role), or the fallback role's account while the tenant has no rule for `role` yet."""
    if PostingRule.objects.filter(role=role, document_type__in=(document_type, "*")).exists():
        return account_for(role, document_type)
    return account_for(fallback_role, document_type)


SALES_TAX_PAID_NAME = "Sales Tax (Paid To Supplier)"


def sales_tax_paid_account():
    """The income account a tax invoice's sales tax goes to when the company pays that tax inside its supplier's price
    (see PostingService.tax_paid_to_supplier). Made the first time it is needed, beside Sales, with its posting rule."""
    rule = PostingRule.objects.filter(role="sales_tax_paid", document_type="*").select_related("account").first()
    if rule is not None:
        return rule.account
    sales = account_for("sales")
    prefix = f"{sales.parent.code}-" if sales.parent_id else ""
    taken = set(Account.all_objects.filter(tenant_id=sales.tenant_id, code__startswith=prefix).values_list("code", flat=True))
    n = 1
    while f"{prefix}{n:04d}" in taken:
        n += 1
    acct = Account.objects.create(code=f"{prefix}{n:04d}", name=SALES_TAX_PAID_NAME, type="income", level=sales.level,
                                  parent=sales.parent, is_system=True, allow_manual_posting=False)
    PostingRule.objects.create(role="sales_tax_paid", document_type="*", account=acct)
    return acct


# the FBR taxes beside GST (owner 26 Oct 2026): (document field, role, fallback role, label). FED/Extra/Further
# are owed to FBR like GST; WHT is the part of it the BUYER withholds and deposits — the seller's claim against
# that deposit, so it is debited where the customer would otherwise have been.
OTHER_SALES_TAXES = [
    ("fed_total", "fed_out", "tax2_out", "FED"),
    ("extra_tax_total", "extra_tax_out", "tax2_out", "Extra tax"),
    ("further_tax_total", "further_tax_out", "tax2_out", "Further tax"),
]


def period_for(on_date, *, year_end=False):
    """The open period a journal dated `on_date` posts into. `year_end`: the year's own closing entry, which goes in after
    every period is closed — only the closed YEAR refuses it (7 Dec 2026: the close could never post before)."""
    tenant = get_current_tenant()
    fy = ensure_fiscal_year(tenant, on_date)
    period = AccountingPeriod.objects.filter(fiscal_year=fy, start__lte=on_date, end__gte=on_date).first()
    if period is None:
        raise DomainError(f"No accounting period covers {on_date:%d/%m/%Y}.")
    if (period.status == "closed" and not year_end) or fy.status == "closed":
        raise DomainError(f"Accounting period {period} is closed. Reopen it to post on {on_date:%d/%m/%Y}.", code="period_closed")
    return period


class PostingService:
    # ------------------------------------------------------------------ core
    @staticmethod
    @transaction.atomic
    def post(lines, *, date_=None, memo="", source=None, type_="auto", status="posted", number=None):
        date_ = date_ or timezone.localdate()
        year_end = type_ == "closing"   # only close_fiscal_year posts these, into the year's last (closed) period
        lines = [l for l in lines if l.debit or l.credit]
        if not lines:
            return None
        total_d = sum((l.debit for l in lines), Decimal("0"))
        total_c = sum((l.credit for l in lines), Decimal("0"))
        if total_d != total_c:
            raise DomainError(f"Journal does not balance: debit {total_d} ≠ credit {total_c}.", code="unbalanced")
        period = period_for(date_, year_end=year_end) if status == "posted" else None
        held = PostingService._held_for(source, memo) if status == "posted" and number is None else None
        if held is not None:
            # the document was reopened and is posting again: its own entry is REWRITTEN under the same number
            # (owner, 27 Oct 2026: "it should update the existing" — not a fresh entry per edit)
            held.lines.all().delete()
            held.date, held.memo, held.type, held.status, held.period = date_, memo[:300], type_, "posted", period
            held.posted_by = get_current_user() if getattr(get_current_user(), "is_authenticated", False) else None
            held.posted_at, held.total_debit, held.total_credit = timezone.now(), total_d, total_c
            held.save()
            for i, l in enumerate(lines):
                if l.account.is_group:
                    raise DomainError(f"Cannot post to group account {l.account}.")
                JournalLine.objects.create(entry=held, account=l.account, debit=l.debit, credit=l.credit, description=l.description, partner_type=l.partner_type, partner_id=l.partner_id, cost_centre=l.cost_centre, tax_type=l.tax_type, sequence=i)
            AuditService.log("journal.updated", held, after={"debit": str(total_d), "memo": memo[:120]})
            SupplierBills.ledger_changed(held)
            return held
        entry = JournalEntry.objects.create(
            number=number or next_number("journal"), date=date_, type=type_, memo=memo[:300], status=status, period=period,
            source_type=source.__class__.__name__ if source is not None else "", source_id=str(source.pk) if source is not None else "", source_number=str(getattr(source, "number", "") or ""),
            posted_by=get_current_user() if getattr(get_current_user(), "is_authenticated", False) else None, posted_at=timezone.now() if status == "posted" else None,
            total_debit=total_d, total_credit=total_c,
        )
        for i, l in enumerate(lines):
            if l.account.is_group:
                raise DomainError(f"Cannot post to group account {l.account}.")
            JournalLine.objects.create(entry=entry, account=l.account, debit=l.debit, credit=l.credit, description=l.description, partner_type=l.partner_type, partner_id=l.partner_id, cost_centre=l.cost_centre, tax_type=l.tax_type, sequence=i)
        SupplierBills.ledger_changed(entry)
        return entry

    @staticmethod
    @transaction.atomic
    def post_draft(entry):
        if entry.status != "draft":
            raise DomainError("Only draft journals can be posted.")
        if entry.source_type and entry.type == "auto":
            # held while its document is being edited — posting it by hand would book the document twice
            raise DomainError(f"This entry belongs to {entry.source_type} {getattr(entry, 'source_number', '') or ''} and is posted with that document.".replace("  ", " "), code="held_entry")
        lines = list(entry.lines.select_related("account"))
        d = sum((l.debit for l in lines), Decimal("0"))
        c = sum((l.credit for l in lines), Decimal("0"))
        if d != c or not lines:
            raise DomainError(f"Journal does not balance: debit {d} ≠ credit {c}.", code="unbalanced")
        for l in lines:
            if l.account.is_group or not l.account.allow_manual_posting and entry.type == "manual":
                raise DomainError(f"Account {l.account} does not allow manual posting.")
        entry.period = period_for(entry.date)
        entry.status = "posted"
        entry.posted_by = get_current_user()
        entry.posted_at = timezone.now()
        entry.total_debit, entry.total_credit = d, c
        entry.save()
        AuditService.log("journal.posted", entry, after={"debit": str(d), "credit": str(c)})
        if not entry.source_type:
            # a voucher that pays a supplier is on its bills from here on (owner, 17 Dec 2026)
            SupplierBills.voucher_posted(entry)
        return entry

    @staticmethod
    def _kind(memo, source_number):
        """What an entry is FOR on its document — "Sales invoice", "COGS for", "Discount claim", "Claim" — so a held
        entry is reused only by the posting of the same kind (an invoice owns a sales entry AND a COGS entry)."""
        memo = memo or ""
        return memo.split(source_number, 1)[0].strip() if source_number and source_number in memo else memo[:24]

    @staticmethod
    def _held_for(source, memo):
        if source is None or getattr(source, "pk", None) is None:
            return None
        number = str(getattr(source, "number", "") or "")
        kind = PostingService._kind(memo, number)
        for e in JournalEntry.objects.filter(source_type=source.__class__.__name__, source_id=str(source.pk), status="draft", type="auto").order_by("created_at"):
            if PostingService._kind(e.memo, number) == kind:
                return e
        return None

    @staticmethod
    @transaction.atomic
    def hold(entry, memo=None):
        """
        Take a posted entry OFF the books while its document is being edited (owner, 27 Oct 2026): back to draft,
        same number, out of every balance — the document's next posting rewrites it in place (see post()). A
        closed period's books cannot change, so there the entry is reversed instead, as before.
        """
        if entry.status != "posted":
            raise DomainError("Only posted journals can be held for an edit.")
        period = entry.period
        if period is not None and (period.status == "closed" or period.fiscal_year.status == "closed"):
            return PostingService.reverse(entry, memo=memo)
        entry.status, entry.period, entry.posted_at = "draft", None, None
        entry.save(update_fields=["status", "period", "posted_at", "updated_at"])
        AuditService.log("journal.held", entry, after={"reason": memo or "document reopened for editing"})
        SupplierBills.ledger_changed(entry)
        return entry

    @staticmethod
    def purge_held(source):
        """Held entries the corrected posting no longer needed (a COGS or a claim that fell away) — drafts, off the books."""
        if source is None:
            return 0
        n = 0
        for e in JournalEntry.objects.filter(source_type=source.__class__.__name__, source_id=str(source.pk), status="draft", type="auto"):
            AuditService.log("journal.dropped", e, after={"memo": e.memo[:120]})
            e.delete()
            n += 1
        return n

    @staticmethod
    def is_closed(entry):
        period = entry.period
        return period is not None and (period.status == "closed" or period.fiscal_year.status == "closed")

    @staticmethod
    def reverse_for_repost(entry, memo=None):
        """
        Reverse an entry that a corrected one dated in the past replaces (an expense re-posted when paid, an opening
        balance corrected): the reversal goes on the old entry's own date, so no past month shows both. Reversed on
        today, the old and the new counted twice from the old date until today (accounting fixes, 13 Dec 2026). A
        closed month's books cannot change, so there it is reversed today, as hold() does.
        """
        return PostingService.reverse(entry, None if PostingService.is_closed(entry) else entry.date, memo=memo)

    @staticmethod
    @transaction.atomic
    def reverse(entry, date_=None, memo=None):
        if entry.status != "posted":
            raise DomainError("Only posted journals can be reversed.")
        by_hand = entry.source_type in ("", "JournalEntry")
        if by_hand:
            SupplierBills.lock_voucher(entry)
        lines = [Line(l.account, l.credit, l.debit, f"Reversal: {l.description}", l.partner_type, l.partner_id, l.cost_centre, l.tax_type) for l in entry.lines.select_related("account")]
        rev = PostingService.post(lines, date_=date_ or timezone.localdate(), memo=memo or f"Reversal of {entry.number}", source=entry, type_=entry.type)
        entry.status = "reversed"
        entry.reversed_by_entry = rev
        entry.save(update_fields=["status", "reversed_by_entry", "updated_at"])
        AuditService.log("journal.reversed", entry, after={"reversed_by": rev.number})
        if by_hand:
            SupplierBills.voucher_reversed(entry, rev)
        else:
            SupplierBills.ledger_changed(entry)
        return rev

    # --------------------------------------------------------------- purchasing
    @staticmethod
    def post_grn(grn):
        inv, grni = account_for("inventory", "grn"), account_for("grni", "grn")
        total = sum((q4(l.qty_accepted * l.unit_cost) + q4(l.landed_cost_share) for l in grn.lines.all()), Decimal("0"))
        if total == 0:
            return None
        lines = [Line(inv, debit=total, description=f"GRN {grn.number}"), Line(grni, credit=total, description=f"GRN {grn.number}", partner_type="supplier", partner_id=grn.supplier_id)]
        return PostingService.post(lines, date_=grn.date, memo=f"Goods receipt {grn.number} from {grn.supplier.name}", source=grn)

    @staticmethod
    def post_purchase_bill(bill):
        grni, ap, ppv = account_for("grni", "purchase_bill"), bill.supplier.account or account_for("ap", "purchase_bill"), account_for("ppv", "purchase_bill")
        lines = []
        grn_value = sum((q4(l.qty_accepted * l.unit_cost) + q4(l.landed_cost_share) for g in bill.grns.all() for l in g.lines.all()), Decimal("0")) if bill.grns.exists() else bill.subtotal
        lines.append(Line(grni, debit=grn_value, description=f"Bill {bill.number}", partner_type="supplier", partner_id=bill.supplier_id))
        variance = q4(bill.subtotal - grn_value)
        if variance > 0:
            lines.append(Line(ppv, debit=variance, description="Purchase price variance"))
        elif variance < 0:
            lines.append(Line(ppv, credit=-variance, description="Purchase price variance"))
        for idx, (amt, tt) in enumerate([(bill.tax1_total, bill.tax1_type), (bill.tax2_total, bill.tax2_type)]):
            if amt:
                acct = (tt.input_account if tt and tt.input_account_id else None) or account_for(f"tax{idx + 1}_in", "purchase_bill")
                lines.append(Line(acct, debit=amt, description=f"Input tax {tt.name if tt else idx + 1}", tax_type=tt))
        if bill.freight:
            lines.append(Line(account_for("freight_in", "purchase_bill"), debit=bill.freight, description="Freight"))
        lines.append(Line(ap, credit=bill.total, description=f"Bill {bill.number} {bill.supplier_invoice_no}", partner_type="supplier", partner_id=bill.supplier_id))
        return PostingService.post(lines, date_=bill.bill_date, memo=f"Purchase bill {bill.number} – {bill.supplier.name}", source=bill)

    @staticmethod
    def post_purchase_return(ret):
        ap, inv = ret.supplier.account or account_for("ap", "purchase_return"), account_for("inventory", "purchase_return")
        total = sum((q4(l.qty * l.unit_cost) for l in ret.lines.all()), Decimal("0"))
        lines = [Line(ap, debit=total, description=f"Return {ret.number}", partner_type="supplier", partner_id=ret.supplier_id), Line(inv, credit=total, description=f"Return {ret.number}")]
        return PostingService.post(lines, date_=ret.date, memo=f"Purchase return {ret.number} to {ret.supplier.name}", source=ret)

    @staticmethod
    def post_supplier_debit_note(supplier, amount, reason, on_date, source=None):
        lines = [Line(supplier.account or account_for("ap"), debit=amount, description=reason, partner_type="supplier", partner_id=supplier.pk), Line(account_for("damaged_goods"), credit=amount, description=reason)]
        return PostingService.post(lines, date_=on_date, memo=f"Supplier debit note – {supplier.name}: {reason}", source=source)

    # -------------------------------------------------------------------- sales
    @staticmethod
    def tax_paid_to_supplier(taxes, number):
        """Owner, 24 Dec 2026: "we do not pay tax to fbr because same tax we paying to keune". With the company's
        `sales_tax_paid_to_supplier` on, the sales tax of a tax invoice (GST and the FBR taxes beside it, all inside
        the T.P) is not owed to FBR: each tax line gets one that empties it, and the tax stays as income on Sales Tax
        (Paid To Supplier), because the cost already holds the tax paid to the supplier. A credit note mirrors it. The
        236G advance income tax (on top of the price) and the tax a customer withholds are not touched."""
        tenant = get_current_tenant()
        if not taxes or tenant is None or not tenant.setting("sales_tax_paid_to_supplier"):
            return []
        paid = sales_tax_paid_account()
        out = []
        for t in taxes:
            out.append(Line(t.account, debit=t.credit, credit=t.debit, description=f"Sales tax paid to supplier {number}", tax_type=t.tax_type))
            out.append(Line(paid, debit=t.debit, credit=t.credit, description=f"Sales tax paid to supplier {number}"))
        return out

    @staticmethod
    def post_sales_invoice(inv):
        ar = inv.customer.account or account_for("ar", "sales_invoice")
        lines = [Line(ar, debit=inv.total, description=f"Invoice {inv.number}", partner_type="customer", partner_id=inv.customer_id)]
        gross = inv.subtotal
        lines.append(Line(account_for("sales", "sales_invoice"), credit=gross, description=f"Sales {inv.number}", cost_centre=inv.cost_centre))
        if inv.discount:
            # the owner's rule (21 Oct 2026): Discounts Allowed carries ONLY the distributor's own share of
            # the discount (total% − company% from the discount table). The manufacturer-funded remainder
            # debits the Distribution Margin head, which the claim journal credits right back — so that head
            # shows the funded flow, the distributor's P&L bears only its own points, and the claim
            # receivable carries the manufacturer's debt until the payable is netted or a receipt arrives.
            from apps.sales.services import InvoiceService

            funded = sum((amt for items in InvoiceService.company_shares(inv).values() for _, _, amt in items), Decimal("0"))
            funded = min(funded, inv.discount)
            own = inv.discount - funded
            if own > 0:
                lines.append(Line(account_for("discount", "sales_invoice"), debit=own, description=f"Discount {inv.number} — own share"))
            if funded > 0:
                lines.append(Line(account_for("manufacturer_incentive", "company_claim"), debit=funded, description=f"Discount {inv.number} — manufacturer share"))
        taxes_from = len(lines)
        for idx, (amt, tt) in enumerate([(inv.tax1_total, inv.tax1_type), (inv.tax2_total, inv.tax2_type)]):
            if amt:
                acct = (tt.output_account if tt and tt.output_account_id else None) or account_for(f"tax{idx + 1}_out", "sales_invoice")
                lines.append(Line(acct, credit=amt, description=f"Output tax {tt.name if tt else idx + 1}", tax_type=tt))
        for field, role, fallback, label in OTHER_SALES_TAXES:
            amt = getattr(inv, field, 0) or 0
            if amt:
                lines.append(Line(account_or(role, fallback, "sales_invoice"), credit=amt, description=f"{label} {inv.number}"))
        lines += PostingService.tax_paid_to_supplier(lines[taxes_from:], inv.number)
        # advance income tax 236G/236H: collected from the customer with the invoice, owed to FBR (owner, 31 Oct 2026)
        if getattr(inv, "advance_tax_total", 0):
            lines.append(Line(account_for("advance_tax_out", "sales_invoice"), credit=inv.advance_tax_total,
                              description=f"Advance income tax {inv.advance_tax_rate.normalize():f}% (236G/236H) {inv.number}"))
        # the customer owes inv.total, which is already net of the sales tax they withhold at source
        if getattr(inv, "wht_total", 0):
            lines.append(Line(account_or("st_withheld", "withholding_receivable", "sales_invoice"), debit=inv.wht_total,
                              description=f"Sales tax withheld at source by {inv.customer.name} — {inv.number}"))
        je = PostingService.post(lines, date_=inv.date, memo=f"Sales invoice {inv.number} – {inv.customer.name}", source=inv)
        # COGS at the movement's average cost
        cogs_total = sum((q4((l.qty + l.free_qty) * l.unit_cost) for l in inv.lines.all()), Decimal("0"))
        if cogs_total:
            src = account_for("in_transit", "sales_invoice") if inv.from_transit else account_for("inventory", "sales_invoice")
            PostingService.post([Line(account_for("cogs", "sales_invoice"), debit=cogs_total, description=f"COGS {inv.number}", cost_centre=inv.cost_centre), Line(src, credit=cogs_total, description=f"COGS {inv.number}")], date_=inv.date, memo=f"COGS for {inv.number}", source=inv)
        return je

    @staticmethod
    def post_credit_note(cn):
        ar = cn.customer.account or account_for("ar", "credit_note")
        lines = [Line(account_for("sales_return", "credit_note"), debit=cn.subtotal, description=f"Credit note {cn.number}")]
        # the mirror of the invoice's discount on the returned goods (owner, 30 Oct 2026): the manufacturer's share
        # back to the incentive head (the claw-back reduces the claim by the same figure), the rest — the
        # distributor's own points — back to Discounts Allowed; the customer is credited only what they were charged
        if getattr(cn, "discount", 0):
            from apps.sales.services import returned_company_shares

            funded = min(sum((share for _c, share in returned_company_shares(cn).values()), Decimal("0")), cn.discount)
            own = cn.discount - funded
            if own > 0:
                lines.append(Line(account_for("discount", "credit_note"), credit=own, description=f"Discount on returned goods {cn.number} — own share"))
            if funded > 0:
                lines.append(Line(account_for("manufacturer_incentive", "company_claim"), credit=funded, description=f"Discount on returned goods {cn.number} — manufacturer share"))
        taxes_from = len(lines)
        for idx, (amt, tt) in enumerate([(cn.tax1_total, cn.tax1_type), (cn.tax2_total, cn.tax2_type)]):
            if amt:
                acct = (tt.output_account if tt and tt.output_account_id else None) or account_for(f"tax{idx + 1}_out", "credit_note")
                lines.append(Line(acct, debit=amt, description=f"Output tax reversal {tt.name if tt else idx + 1}", tax_type=tt))
        for field, role, fallback, label in OTHER_SALES_TAXES:
            amt = getattr(cn, field, 0) or 0
            if amt:
                lines.append(Line(account_or(role, fallback, "credit_note"), debit=amt, description=f"{label} reversal {cn.number}"))
        lines += PostingService.tax_paid_to_supplier(lines[taxes_from:], cn.number)
        if getattr(cn, "advance_tax_total", 0):
            lines.append(Line(account_for("advance_tax_out", "credit_note"), debit=cn.advance_tax_total,
                              description=f"Advance income tax reversed (236G/236H) {cn.number}"))
        if getattr(cn, "wht_total", 0):
            lines.append(Line(account_or("st_withheld", "withholding_receivable", "credit_note"), credit=cn.wht_total,
                              description=f"Sales tax withheld at source reversed — {cn.number}"))
        lines.append(Line(ar, credit=cn.total, description=f"Credit note {cn.number}", partner_type="customer", partner_id=cn.customer_id))
        je = PostingService.post(lines, date_=cn.date, memo=f"Credit note {cn.number} – {cn.customer.name}", source=cn)
        # COGS reversal: good stock the user restocked goes back into Inventory; broken goods are expensed to
        # Damaged Goods and expired goods to Expiry Loss. The restock test matches the stock routing in
        # CreditNoteService.post exactly, so the ledger and the warehouse never disagree.
        restock_value = expired_value = damaged_value = Decimal("0")
        for l in cn.lines.all():
            val = q4(l.qty * l.unit_cost)
            if l.stock_back or (l.restock and l.condition == "good"):
                # back in Stock in Hand — restocked by this return, or already there (refused at the door / order cancelled)
                restock_value += val
            elif l.condition == "expired":
                expired_value += val
            else:
                damaged_value += val
        cl = []
        if restock_value:
            cl += [Line(account_for("inventory", "credit_note"), debit=restock_value, description=f"Restock {cn.number}")]
        if expired_value:
            cl += [Line(account_for("expiry_loss", "credit_note"), debit=expired_value, description=f"Expired returns {cn.number}")]
        if damaged_value:
            cl += [Line(account_for("damaged_goods", "credit_note"), debit=damaged_value, description=f"Damaged returns {cn.number}")]
        if cl:
            cl.append(Line(account_for("cogs", "credit_note"), credit=restock_value + expired_value + damaged_value, description=f"COGS reversal {cn.number}"))
            PostingService.post(cl, date_=cn.date, memo=f"COGS reversal for {cn.number}", source=cn)
        return je

    @staticmethod
    def post_company_claim(claim):
        """The manufacturer owes us its share of the discount: Dr Manufacturer Claims Receivable, Cr incentive income."""
        recv = account_for("manufacturer_claim", "company_claim")
        income = account_for("manufacturer_incentive", "company_claim")
        lines = [
            Line(recv, debit=claim.total, description=f"Claim {claim.number} – {claim.supplier.name}", partner_type="supplier", partner_id=claim.supplier_id),
            Line(income, credit=claim.total, description=f"Manufacturer incentive {claim.invoice.number}"),
        ]
        return PostingService.post(lines, date_=claim.date, memo=f"Discount claim {claim.number} – {claim.supplier.name}", source=claim)

    @staticmethod
    def post_claim_netoff(claim, amount, on_date):
        """Settle a claim by netting it against what we owe the manufacturer: Dr Trade Payables, Cr Claims Receivable."""
        ap = (claim.supplier.account if claim.supplier.account_id else None) or account_for("ap", "company_claim")
        recv = account_for("manufacturer_claim", "company_claim")
        lines = [
            Line(ap, debit=amount, description=f"Claim {claim.number} netted against purchases", partner_type="supplier", partner_id=claim.supplier_id),
            Line(recv, credit=amount, description=f"Claim {claim.number} settled by net-off", partner_type="supplier", partner_id=claim.supplier_id),
        ]
        return PostingService.post(lines, date_=on_date, memo=f"Claim {claim.number} net-off – {claim.supplier.name}", source=claim)

    # ----------------------------------------------------------------- payments
    @staticmethod
    def _money_account(payment):
        if payment.method == "to_supplier" and payment.paid_to_id:
            # paid to our supplier for us: no money came, what we owe that supplier goes down (owner, 29 Dec 2026)
            s = payment.paid_to
            return s.account if s.account_id else account_for("ap", "payment")
        if payment.method == "cheque" and payment.direction == "in":
            return account_for("pdc_received", "payment")
        if payment.method == "cheque" and payment.direction == "out":
            return account_for("cheques_payable", "payment")
        if payment.bank_account_id:
            return payment.bank_account.account
        if payment.cash_account_id:
            return payment.cash_account.account
        return account_for("cash", "payment")

    @staticmethod
    def resolve_partner_account(direction, partner_type, partner_id=None, other_account=None):
        """The partner leg of a payment — the account the money is booked against. One resolver, used both to
        post the journal and to show the leg on the form before saving, so the two can never disagree."""
        if partner_type == "customer":
            from apps.partners.models import Customer

            c = Customer.objects.filter(pk=partner_id).first() if partner_id else None
            return c.account if c and c.account_id else account_for("ar", "payment")
        if partner_type == "supplier":
            from apps.partners.models import Supplier

            s = Supplier.objects.filter(pk=partner_id).first() if partner_id else None
            return s.account if s and s.account_id else account_for("ap", "payment")
        if partner_type == "rep":
            return account_for("rep_clearing", "payment")
        if partner_type == "company":
            # manufacturer reimbursing its discount share — settles the claims receivable, not AP
            return account_for("manufacturer_claim", "payment")
        if other_account is not None:
            # "other" with a chosen head: the user says what the money is (rent income, a loan, capital …)
            return other_account
        return account_for("other_income", "payment") if direction == "in" else account_for("bank_charges", "payment")

    @staticmethod
    def post_payment(payment):
        money = PostingService._money_account(payment)
        partner_acct = PostingService.resolve_partner_account(payment.direction, payment.partner_type, payment.partner_id, payment.other_account if payment.other_account_id else None)
        net = payment.amount - payment.withholding_amount
        # the manufacturer is a supplier on the ledger; "other" carries no partner tag
        jp = "supplier" if payment.partner_type == "company" else (payment.partner_type if payment.partner_type != "other" else "")
        to_supplier = payment.direction == "in" and payment.method == "to_supplier" and payment.paid_to_id
        if to_supplier:
            settled = sum((a.settlement or 0 for a in payment.allocations.all()), Decimal("0"))
            lines = [Line(money, debit=payment.amount, description=f"Paid by {payment.partner_name} for us — {payment.number} {payment.reference}".strip(),
                          partner_type="supplier", partner_id=str(payment.paid_to_id))]
            if settled:
                numbers = ", ".join(a.document_number for a in payment.allocations.all() if a.settlement)
                lines.append(Line(account_for("settlement_discount", "payment"), debit=settled, description=f"Settlement discount {numbers} — {payment.number}"))
            lines.append(Line(partner_acct, credit=payment.amount + settled, description=f"Paid to {payment.paid_to.name} — {payment.number} {payment.reference}".strip(), partner_type=jp, partner_id=payment.partner_id))
            entry = PostingService.post(lines, date_=payment.date, memo=f"Receipt {payment.number} – {payment.partner_name}, paid to {payment.paid_to.name}", source=payment)
            entry.voucher_type = "jv"   # no money moved: a journal voucher, never a cash payment voucher
            entry.save(update_fields=["voucher_type"])
            return entry
        if payment.direction == "in":
            lines = [Line(money, debit=net, description=f"Receipt {payment.number}")]
            if payment.withholding_amount:
                lines.append(Line(account_for("withholding_receivable", "payment"), debit=payment.withholding_amount, description="Withholding tax deducted by customer", tax_type=payment.withholding_tax))
            # what the receipt let go to close an invoice, to its own head (owner, 27 Nov 2026)
            settled = sum((a.settlement or 0 for a in payment.allocations.all()), Decimal("0"))
            if settled:
                numbers = ", ".join(a.document_number for a in payment.allocations.all() if a.settlement)
                lines.append(Line(account_for("settlement_discount", "payment"), debit=settled, description=f"Settlement discount {numbers} — {payment.number}"))
            lines.append(Line(partner_acct, credit=payment.amount + settled, description=f"Receipt {payment.number} {payment.reference}", partner_type=jp, partner_id=payment.partner_id))
        else:
            # paying a supplier may deduct manufacturer discount claims: the payable is settled for cash +
            # deductions, and the deducted part clears the claims receivable instead of the money account
            claim_ded = Decimal("0")
            if payment.partner_type == "supplier":
                claim_ded = sum((a.amount for a in payment.allocations.filter(document_type="company_claim")), Decimal("0"))
            lines = [Line(partner_acct, debit=payment.amount + claim_ded, description=f"Payment {payment.number} {payment.reference}", partner_type=jp, partner_id=payment.partner_id), Line(money, credit=net, description=f"Payment {payment.number}")]
            if claim_ded:
                lines.append(Line(account_for("manufacturer_claim", "payment"), credit=claim_ded, description=f"Discount claims deducted {payment.number}", partner_type="supplier", partner_id=payment.partner_id))
            if payment.withholding_amount:
                lines.append(Line(account_for("withholding_payable", "payment"), credit=payment.withholding_amount, description="Withholding tax withheld", tax_type=payment.withholding_tax))
        return PostingService.post(lines, date_=payment.date, memo=f"{'Receipt' if payment.direction == 'in' else 'Payment'} {payment.number} – {payment.partner_name}", source=payment)

    @staticmethod
    def post_cheque_event(payment, event, bank_account=None, charges=Decimal("0")):
        pdc = account_for("pdc_received", "payment") if payment.direction == "in" else account_for("cheques_payable", "payment")
        bank = (bank_account.account if bank_account else None) or (payment.bank_account.account if payment.bank_account_id else account_for("bank", "payment"))
        net = payment.amount - payment.withholding_amount
        if event == "cleared":
            if payment.direction == "in":
                lines = [Line(bank, debit=net, description=f"Cheque {payment.cheque_no} cleared"), Line(pdc, credit=net, description=f"Cheque {payment.cheque_no} cleared")]
            else:
                lines = [Line(pdc, debit=net, description=f"Cheque {payment.cheque_no} presented"), Line(bank, credit=net, description=f"Cheque {payment.cheque_no} presented")]
        elif event == "bounced":
            # the cheque's own receipt or payment undone line for line (7 Dec 2026): the partner's OWN account as the
            # receipt booked it (it was the generic receivable/payable), and its withholding, settlement discount and
            # claim deductions back — an outgoing cheque with withholding did not balance and could not bounce
            partner_acct = PostingService.resolve_partner_account(payment.direction, payment.partner_type, payment.partner_id, payment.other_account if payment.other_account_id else None)
            jp = "supplier" if payment.partner_type == "company" else (payment.partner_type if payment.partner_type != "other" else "")
            said = f"Cheque {payment.cheque_no} bounced"
            if payment.direction == "in":
                settled = sum((a.settlement or 0 for a in payment.allocations.all()), Decimal("0"))
                lines = [Line(partner_acct, debit=payment.amount + settled, description=said, partner_type=jp, partner_id=payment.partner_id), Line(pdc, credit=net, description=said)]
                if payment.withholding_amount:
                    lines.append(Line(account_for("withholding_receivable", "payment"), credit=payment.withholding_amount, description="Withholding reversal", tax_type=payment.withholding_tax))
                if settled:
                    lines.append(Line(account_for("settlement_discount", "payment"), credit=settled, description=f"Settlement discount reversed — {payment.number}"))
                if charges:
                    lines += [Line(account_for("bank_charges", "payment"), debit=charges, description="Bounce charges"), Line(bank, credit=charges, description="Bounce charges")]
            else:
                claim_ded = Decimal("0")
                if payment.partner_type == "supplier":
                    claim_ded = sum((a.amount for a in payment.allocations.filter(document_type="company_claim")), Decimal("0"))
                lines = [Line(pdc, debit=net, description=said), Line(partner_acct, credit=payment.amount + claim_ded, description=said, partner_type=jp, partner_id=payment.partner_id)]
                if payment.withholding_amount:
                    lines.append(Line(account_for("withholding_payable", "payment"), debit=payment.withholding_amount, description="Withholding reversal", tax_type=payment.withholding_tax))
                if claim_ded:
                    lines.append(Line(account_for("manufacturer_claim", "payment"), debit=claim_ded, description=f"Discount claims owed again — {payment.number}", partner_type="supplier", partner_id=payment.partner_id))
        else:
            return None
        return PostingService.post(lines, date_=timezone.localdate(), memo=f"Cheque {payment.cheque_no} {event} – {payment.number}", source=payment)

    # -------------------------------------------------------------- rep cash
    @staticmethod
    def post_rep_collection(col):
        ar = col.customer.account or account_for("ar", "rep_collection")
        lines = [Line(account_for("rep_clearing", "rep_collection"), debit=col.amount, description=f"Collected by rep {col.rep.name}", partner_type="rep", partner_id=col.rep_id), Line(ar, credit=col.amount, description=f"Rep collection {col.number}", partner_type="customer", partner_id=col.customer_id)]
        return PostingService.post(lines, date_=col.date, memo=f"Rep collection {col.number} – {col.customer.name} by {col.rep.name}", source=col)

    @staticmethod
    def post_rep_settlement_discount(col, inv, amount):
        """The few rupees a rep let go to close an invoice (owner, 27 Nov 2026): Settlement Discount against the customer."""
        ar = inv.customer.account if inv.customer.account_id else account_for("ar", "rep_collection")
        memo = f"Settlement discount {inv.number} — {col.number}"
        return PostingService.post([Line(account_for("settlement_discount", "rep_collection"), debit=amount, description=memo),
                                    Line(ar, credit=amount, description=memo, partner_type="customer", partner_id=inv.customer_id)], date_=col.date, memo=memo, source=col)

    @staticmethod
    def post_rep_settlement(st):
        money = st.cash_account.account if st.cash_account_id else (st.bank_account.account if st.bank_account_id else account_for("cash", "rep_settlement"))
        lines = [Line(money, debit=st.amount, description=f"Settlement {st.number} from {st.rep.name}"), Line(account_for("rep_clearing", "rep_settlement"), credit=st.amount, description=f"Settlement {st.number}", partner_type="rep", partner_id=st.rep_id)]
        return PostingService.post(lines, date_=st.date, memo=f"Rep settlement {st.number} – {st.rep.name}", source=st)

    # ---------------------------------------------------------------- inventory
    @staticmethod
    def post_stock_adjustment(adj):
        if adj.total_value == 0:
            return None
        inv = account_for("inventory", "stock_adjustment")
        expense = adj.reason.expense_account or account_for("shrinkage", "stock_adjustment")
        if adj.type == "decrease":
            lines = [Line(expense, debit=adj.total_value, description=f"{adj.reason.name} {adj.number}"), Line(inv, credit=adj.total_value, description=f"Adjustment {adj.number}")]
        else:
            lines = [Line(inv, debit=adj.total_value, description=f"Adjustment {adj.number}"), Line(expense, credit=adj.total_value, description=f"{adj.reason.name} {adj.number}")]
        je = PostingService.post(lines, date_=adj.date, memo=f"Stock adjustment {adj.number} ({adj.reason.name})", source=adj)
        adj.journal = je
        adj.save(update_fields=["journal"])
        return je

    @staticmethod
    def post_transfer_dispatch(tr):
        from apps.inventory.models import Warehouse

        if not Warehouse.objects.filter(type="van", vehicle__isnull=True, code="TRANSIT").exists():
            return None
        total = sum((q4(l.qty_sent * l.unit_cost) for l in tr.lines.all()), Decimal("0"))
        if not total:
            return None
        return PostingService.post([Line(account_for("in_transit"), debit=total, description=f"Transfer {tr.number} dispatched"), Line(account_for("inventory"), credit=total, description=f"Transfer {tr.number} dispatched")], date_=tr.date, memo=f"Stock transfer {tr.number} dispatched", source=tr)

    @staticmethod
    def post_transfer_receive(tr):
        from apps.inventory.models import Warehouse

        if not Warehouse.objects.filter(type="van", vehicle__isnull=True, code="TRANSIT").exists():
            return None
        total = sum((q4(l.qty_sent * l.unit_cost) for l in tr.lines.all()), Decimal("0"))
        if not total:
            return None
        return PostingService.post([Line(account_for("inventory"), debit=total, description=f"Transfer {tr.number} received"), Line(account_for("in_transit"), credit=total, description=f"Transfer {tr.number} received")], date_=timezone.localdate(), memo=f"Stock transfer {tr.number} received", source=tr)

    @staticmethod
    def post_trip_dispatch(trip, value):
        """Two-step dispatch setting: Stock in Transit / Stock in Hand."""
        if not value:
            return None
        return PostingService.post([Line(account_for("in_transit", "trip"), debit=value, description=f"Trip {trip.number} loaded"), Line(account_for("inventory", "trip"), credit=value, description=f"Trip {trip.number} loaded")], date_=trip.date, memo=f"Trip {trip.number} dispatched (stock to van)", source=trip)

    @staticmethod
    def post_trip_return(trip, value):
        if not value:
            return None
        return PostingService.post([Line(account_for("inventory", "trip"), debit=value, description=f"Trip {trip.number} returns"), Line(account_for("in_transit", "trip"), credit=value, description=f"Trip {trip.number} returns")], date_=timezone.localdate(), memo=f"Trip {trip.number} closed – returns to warehouse", source=trip)

    @staticmethod
    def post_opening_stock(warehouse, movement_ids):
        from apps.inventory.models import StockMovement

        total = sum((q4(m.qty * m.unit_cost) for m in StockMovement.objects.filter(id__in=movement_ids)), Decimal("0"))
        if not total:
            return None
        return PostingService.post([Line(account_for("inventory"), debit=total, description=f"Opening stock {warehouse.code}"), Line(account_for("opening_equity"), credit=total, description="Opening stock")], date_=timezone.localdate(), memo=f"Opening stock – {warehouse.name}", type_="opening")

    # ------------------------------------------------------------------ expenses
    @staticmethod
    def post_expense(exp):
        money = exp.paid_from_bank.account if exp.paid_from_bank_id else (exp.paid_from_cash.account if exp.paid_from_cash_id else None)
        credit_acct = money or Account.objects.filter(code="2-01-003-0001").first() or account_for("ap")
        lines = [Line(exp.category, debit=exp.amount, description=f"{exp.number} {exp.vendor}".strip(), cost_centre=exp.cost_centre)]
        if exp.tax_amount:
            acct = (exp.tax_type.input_account if exp.tax_type and exp.tax_type.input_account_id else None) or account_for("tax1_in")
            lines.append(Line(acct, debit=exp.tax_amount, description="Input tax on expense", tax_type=exp.tax_type))
        lines.append(Line(credit_acct, credit=exp.total, description=f"Expense {exp.number}"))
        je = PostingService.post(lines, date_=exp.date, memo=f"Expense {exp.number} – {exp.category.name}", source=exp)
        exp.journal = je
        exp.save(update_fields=["journal"])
        return je

    # ------------------------------------------------------------- opening bal
    @staticmethod
    @transaction.atomic
    def post_opening_balances(batch: OpeningBalanceBatch):
        if batch.posted:
            raise DomainError("Batch already posted.")
        lines = []
        for row in batch.lines:
            acct = Account.objects.get(pk=row["account"])
            lines.append(Line(acct, debit=row.get("debit", 0), credit=row.get("credit", 0), description="Opening balance", partner_type=row.get("partner_type", ""), partner_id=row.get("partner_id", "")))
        d = sum((l.debit for l in lines), Decimal("0"))
        c = sum((l.credit for l in lines), Decimal("0"))
        if d != c:
            eq = account_for("opening_equity")
            lines.append(Line(eq, debit=max(c - d, 0), credit=max(d - c, 0), description="Opening balance equity (balancing)"))
        je = PostingService.post(lines, date_=batch.date, memo=f"Opening balances {batch.number}", source=batch, type_="opening")
        batch.posted = True
        batch.journal = je
        batch.save(update_fields=["posted", "journal"])
        return je

    # ---------------------------------------------------------------- year end
    @staticmethod
    @transaction.atomic
    def close_fiscal_year(fy: FiscalYear):
        if fy.status == "closed":
            raise DomainError("Fiscal year already closed.")
        open_periods = fy.periods.filter(status="open")
        if open_periods.exists():
            raise DomainError("Close all periods before closing the year.")
        bal = JournalLine.objects.filter(entry__status__in=GL_LIVE, entry__date__gte=fy.start, entry__date__lte=fy.end, account__type__in=["income", "expense"]).exclude(
            entry__type="closing").values("account").annotate(d=Sum("debit"), c=Sum("credit"))
        lines, net = [], Decimal("0")
        for row in bal:
            acct = Account.objects.get(pk=row["account"])
            balance = (row["d"] or 0) - (row["c"] or 0)  # debit-positive
            if balance == 0:
                continue
            lines.append(Line(acct, debit=max(-balance, 0), credit=max(balance, 0), description=f"Year-end close {fy.name}"))
            net += -balance  # income (credit) positive
        re = account_for("retained_earnings")
        lines.append(Line(re, debit=max(-net, 0), credit=max(net, 0), description=f"Profit/(loss) {fy.name}"))
        je = PostingService.post(lines, date_=fy.end, memo=f"Year-end closing {fy.name}", type_="closing")
        fy.status = "closed"
        fy.closed_by = get_current_user()
        fy.closing_entry = je
        fy.save()
        AuditService.log("fiscal_year.closed", fy, after={"net_profit": str(net), "journal": je.number if je else None})
        return je


class ChequeBookService:
    """
    The cheque books the business writes from, and which leaf a payment used.

    The point of keeping leaves as rows rather than just a running number is that paper does not behave like a
    counter: a leaf gets spoiled, one is written out of order, and the stub has to be accounted for when the
    bank asks. Every leaf here can be pointed at — issued, void, or still in the book.
    """

    MAX_LEAVES = 500  # a chequebook is 25, 50 or 100 leaves; this is a guard against a typo in the range

    @staticmethod
    @transaction.atomic
    def create(*, bank_account, first_no, last_no, prefix="", issued_on=None, notes=""):
        from .models import ChequeBook, ChequeLeaf

        first_no, last_no = int(first_no), int(last_no)
        if last_no < first_no:
            raise DomainError("The last cheque number cannot be before the first one.")
        count = last_no - first_no + 1
        if count > ChequeBookService.MAX_LEAVES:
            raise DomainError(f"That range is {count} cheques. A book holds at most {ChequeBookService.MAX_LEAVES} — check the numbers.")
        book = ChequeBook.objects.create(bank_account=bank_account, prefix=(prefix or "").strip(),
                                         first_no=first_no, last_no=last_no, issued_on=issued_on, notes=notes)
        width = len(str(last_no))
        ChequeLeaf.objects.bulk_create([
            ChequeLeaf(book=book, tenant_id=book.tenant_id, serial=n, number=f"{book.prefix}{str(n).zfill(width)}")
            for n in range(first_no, last_no + 1)
        ])
        AuditService.log("cheque_book.added", book, after={"bank": bank_account.name, "range": str(book), "leaves": count})
        return book

    @staticmethod
    def available(bank_account=None):
        """Leaves that can still be written, nearest number first — the next one to use is simply the first."""
        from .models import ChequeLeaf

        qs = ChequeLeaf.objects.filter(status="available", book__status="active").select_related("book", "book__bank_account")
        if bank_account is not None:
            qs = qs.filter(book__bank_account=bank_account)
        return qs.order_by("book__first_no", "serial")

    @staticmethod
    @transaction.atomic
    def take(payment):
        """
        Attach the leaf a payment was written on, and fill in the number when the user did not pick one.

        Only for money going **out**: a cheque received from a customer is their paper, with their numbering, and
        has nothing to do with our books. Silence is the right answer when no book exists — plenty of businesses
        write cheques without recording the book, and refusing the payment over it would be absurd.
        """
        from .models import ChequeLeaf

        if payment.direction != "out" or payment.method != "cheque" or payment.bank_account_id is None:
            return None
        leaf = None
        if payment.cheque_no:
            leaf = ChequeLeaf.objects.filter(number=payment.cheque_no, book__bank_account_id=payment.bank_account_id).first()
            if leaf is None:
                return None  # a number typed by hand that belongs to no book we hold
            if leaf.status == "issued" and leaf.payment_id and leaf.payment_id != payment.pk:
                raise DomainError(f"Cheque {leaf.number} was already written on {leaf.payment.number}.", code="cheque_used", status_code=400)
            if leaf.status == "void":
                raise DomainError(f"Cheque {leaf.number} is marked spoiled and cannot be written.", code="cheque_void", status_code=400)
        else:
            leaf = ChequeBookService.available(payment.bank_account).first()
            if leaf is None:
                return None
            payment.cheque_no = leaf.number
            payment.save(update_fields=["cheque_no"])
        leaf.status, leaf.payment = "issued", payment
        leaf.save(update_fields=["status", "payment"])
        ChequeBookService._close_if_done(leaf.book)
        return leaf

    @staticmethod
    @transaction.atomic
    def void(leaf, reason=""):
        if leaf.status == "issued":
            raise DomainError(f"Cheque {leaf.number} was written on {leaf.payment.number if leaf.payment_id else 'a payment'} — cancel that payment first.",
                              code="cheque_issued", status_code=400)
        leaf.status, leaf.void_reason = "void", (reason or "")[:200]
        leaf.save(update_fields=["status", "void_reason"])
        AuditService.log("cheque.voided", leaf.book, after={"cheque": leaf.number, "reason": leaf.void_reason})
        ChequeBookService._close_if_done(leaf.book)
        return leaf

    @staticmethod
    def _close_if_done(book):
        """A book with nothing left in it stops offering itself, without anybody having to remember."""
        if book.status == "active" and not book.leaves.filter(status="available").exists():
            book.status = "exhausted"
            book.save(update_fields=["status"])


class PaymentService:
    @staticmethod
    def money_account(value):
        """ "cash:<id>" / "bank:<id>" — the payment form's money-accounts pick — as (cash account, bank account)."""
        from .models import BankAccount, CashAccount

        kind, _, pk = str(value or "").partition(":")
        if kind == "cash" and pk:
            return CashAccount.objects.filter(pk=pk).first(), None
        if kind == "bank" and pk:
            return None, BankAccount.objects.filter(pk=pk).first()
        return None, None

    @staticmethod
    def ask_money_account(value, amount):
        """Money taken in must say where it went — never Cash in Hand by itself (owner, 6 Dec 2026: "do not do auto cash in
        hand. always ask when receive payment")."""
        if amount and amount > 0 and PaymentService.money_account(value) == (None, None):
            raise DomainError("Pick where the cash collected went — a cash or bank account.", code="money_account")

    @staticmethod
    def settles(direction, partner_type):
        """Whether a payment goes on the partner's documents: only money a customer pays us, or we pay a supplier. Money
        going the other way is owed again: put on the open invoices or bills, it marked them paid (17 Dec 2026)."""
        return (direction, partner_type) in (("in", "customer"), ("out", "supplier"))

    @staticmethod
    def _open_documents(partner_type, partner_id):
        if partner_type == "customer":
            from apps.sales.models import SalesInvoice

            return [(d, d.total - d.paid_amount, "sales_invoice") for d in SalesInvoice.objects.filter(customer_id=partner_id, status__in=["posted", "partially_paid", "overdue"]).order_by("date")]
        if partner_type == "supplier":
            return [(d, d.total - d.paid_amount, "purchase_bill") for d in SupplierBills.open_bills(partner_id)]
        if partner_type == "company":
            from apps.sales.models import CompanyClaim

            return [(d, d.total - d.paid_amount, "company_claim") for d in CompanyClaim.objects.filter(supplier_id=partner_id, status__in=["posted", "partially_paid"]).order_by("date")]
        return []

    @staticmethod
    def _refund_undone(payment):
        """A refund that did not happen (cancelled, or its cheque bounced): the credit is the customer's again."""
        if payment.credit_note_id and payment.direction == "out":
            cn = payment.credit_note
            cn.refunded_amount = max(cn.refunded_amount - payment.amount, Decimal("0"))
            cn.save(update_fields=["refunded_amount", "updated_at"])
            AuditService.log("credit.refund_undone", cn, after={"payment": payment.number, "amount": str(payment.amount)})

    @staticmethod
    def _apply(document, doc_type, amount):
        document.paid_amount = (document.paid_amount or Decimal("0")) + amount
        if doc_type == "sales_invoice":
            # the invoice's own rule: returns are not money, and an unpaid one past its due date is overdue
            from apps.sales.services import InvoiceService

            document.status = InvoiceService.settle_status(document)
            document.save(update_fields=["paid_amount", "status", "updated_at"])
            return
        # an invoice's rule too: bills carry four decimals and money two, and a bill paid to the paisa stayed open (17 Dec 2026)
        if document.paid_amount >= document.total - Decimal("0.005"):
            document.status = "paid"
        elif document.paid_amount > 0:
            document.status = "partially_paid"
        else:
            document.status = "posted"
        document.save(update_fields=["paid_amount", "status", "updated_at"])

    @staticmethod
    @transaction.atomic
    def record(*, direction, partner_type, partner_id="", partner_name="", amount, method="cash", date_=None, bank_account=None, cash_account=None, allocations=None, cheque_no="", cheque_date=None, cheque_bank="", reference="", notes="", withholding_tax=None, withholding_amount=Decimal("0"), trip=None, delivery_note=None, collected_by=None, claim_deductions=None, other_account=None, auto_allocate=True, settle_over_limit=False, advance=True, paid_to=None):
        """`advance=False` (the Make Payment screen): a supplier's payment goes on its bills, and what is over them is
        refused unless somebody says it is paid ahead (owner, 17 Dec 2026).

        `paid_to` (method "to_supplier"): the customer paid that supplier straight for us (owner, 29 Dec 2026: "for some
        customer pay directly to keune ... keune payable account adjusted"). His invoices are paid as by any receipt; no
        cash or bank moves, what we owe the supplier goes down instead, on its oldest open bills as a voucher's payment is
        (SupplierBills.voucher_posted). The supplier's receipt number is required, to match its statement."""
        amount = q4(amount)
        if amount <= 0:
            raise DomainError("Amount must be positive.")
        if method == "to_supplier" or paid_to is not None:
            if paid_to is None or direction != "in" or partner_type != "customer":
                raise DomainError("Only money a customer paid to a supplier for us is recorded this way.", code="paid_to_supplier")
            if not (reference or "").strip():
                raise DomainError(f"Write {paid_to.name}'s receipt number.", code="supplier_receipt_no", status_code=400)
            if withholding_amount and q4(withholding_amount) > 0:
                raise DomainError("No withholding tax on money paid to a supplier for us.", code="paid_to_supplier")
            method, bank_account, cash_account = "to_supplier", None, None
            SupplierBills.lock(paid_to.pk)   # before any number, as every change to a supplier's bills
        supplier = SupplierBills.lock(partner_id) if partner_type == "supplier" else None
        # Paying a manufacturer for purchases may deduct their outstanding discount-share claims: the bills are
        # settled for cash + deductions, the claims receivable is cleared for the deducted part (post_payment).
        deduction_total = Decimal("0")
        claim_allocs = []
        if claim_deductions:
            if direction != "out" or partner_type != "supplier":
                raise DomainError("Discount claims can only be deducted when paying a supplier.")
            if method == "cheque":
                raise DomainError("Claims cannot be deducted on a cheque payment — the bounce path cannot restore them. Pay by bank/cash, or settle the claim from its own page.")
            from apps.sales.models import CompanyClaim

            for cd in claim_deductions:
                claim = CompanyClaim.objects.filter(pk=cd.get("claim_id") or cd.get("claim")).first()
                if claim is None:
                    raise DomainError("Unknown discount claim.")
                if str(claim.supplier_id) != str(partner_id):
                    raise DomainError(f"Claim {claim.number} belongs to another company.")
                if claim.status not in ("posted", "partially_paid"):
                    raise DomainError(f"Claim {claim.number} is not open.")
                amt = q4(cd.get("amount") or (claim.total - claim.paid_amount))
                if amt <= 0:
                    continue
                deduction_total += amt
                claim_allocs.append({"document_type": "company_claim", "document_id": str(claim.pk), "amount": amt})
        if method in ("bank_transfer", "online") and bank_account is None:
            raise DomainError("Select a bank account for bank/online payments.")
        if method == "cash" and cash_account is None:
            from .models import CashAccount

            cash_account = CashAccount.objects.filter(is_petty=False).first()
        number = next_number("payment_in" if direction == "in" else "payment_out")
        if partner_type in ("customer", "supplier", "company") and partner_id and not partner_name:
            from apps.partners.models import Customer, Supplier

            obj = (Customer if partner_type == "customer" else Supplier).objects.filter(pk=partner_id).first()
            partner_name = obj.name if obj else ""
        pay = Payment.objects.create(
            number=number, direction=direction, partner_type=partner_type, partner_id=str(partner_id or ""), partner_name=partner_name, date=date_ or timezone.localdate(), amount=amount, method=method,
            bank_account=bank_account, cash_account=cash_account if method == "cash" else None, collected_by=collected_by or (get_current_user() if getattr(get_current_user(), "is_authenticated", False) else None),
            cheque_no=cheque_no, cheque_date=cheque_date, cheque_bank=cheque_bank, cheque_status="pending" if method == "cheque" else "", reference=reference, notes=notes,
            withholding_tax=withholding_tax, withholding_amount=q4(withholding_amount), trip=trip, delivery_note=delivery_note, status="posted", other_account=other_account if partner_type == "other" else None,
            paid_to=paid_to if method == "to_supplier" else None,
        )
        if method == "cheque":
            ChequeBookService.take(pay)
        remaining = amount + deduction_total  # deducted claims settle bills just like cash does
        allocations = allocations or []
        if allocations and partner_type in ("customer", "supplier") and not PaymentService.settles(direction, partner_type):
            raise DomainError("Money a supplier gives back is not put on a bill." if partner_type == "supplier" else "Money given back to a customer is not put on an invoice.", code="wrong_way")
        # auto_allocate=False keeps the money on account — COD cash against a DRAFT invoice waits for that
        # invoice's posting (InvoiceService.post applies it) instead of settling the customer's older ones
        if not allocations and auto_allocate and PaymentService.settles(direction, partner_type) and partner_id:
            # FIFO by default (§6.1)
            for doc, balance, dtype in PaymentService._open_documents(partner_type, partner_id):
                if remaining <= 0:
                    break
                take = min(balance, remaining)
                if take <= 0:
                    continue
                allocations.append({"document_type": dtype, "document_id": str(doc.pk), "amount": take})
                remaining -= take
        allocations = allocations + claim_allocs
        remaining = PaymentService._allocate_into(pay, allocations, amount + deduction_total, settle_over_limit)
        if not advance and direction == "out" and supplier is not None:
            PaymentChecks.over_bills(supplier, remaining)
        pay.unallocated = max(remaining, Decimal("0"))
        pay.journal = PostingService.post_payment(pay)
        pay.save(update_fields=["unallocated", "journal"])
        if pay.method == "to_supplier":
            SupplierBills.voucher_posted(pay.journal, paid_by=f"{pay.partner_name}, {pay.number}")
        AuditService.log("payment.recorded", pay, after={"amount": str(amount), "method": method, "partner": partner_name, "allocations": len(allocations),
                                                         **({"paid_to": pay.paid_to.name, "supplier_receipt": reference} if pay.method == "to_supplier" else {})})
        from apps.core.events import emit

        emit("payment.received" if direction == "in" else "payment.made", payment=pay)
        return pay

    @staticmethod
    def _allocate_into(pay, allocations, budget, settle_over_limit):
        """Settle these documents from the payment (and a settlement discount where asked); what is left of `budget`."""
        remaining = budget
        # a supplier payment's deducted claims are inside the budget already (they settle bills like cash does)
        taken = sum((q4(a["amount"]) for a in allocations if q4(a["amount"]) > 0 and not (pay.direction == "out" and a["document_type"] == "company_claim")), Decimal("0"))
        if taken > budget + Decimal("0.01"):
            raise DomainError(f"The invoices take more than the {budget:,.2f} received." if pay.direction == "in" else f"The bills take more than the {budget:,.2f} paid.", code="over_allocated")
        for a in allocations:
            amt = q4(a["amount"])
            if amt <= 0:
                continue
            doc = PaymentService._load(a["document_type"], a["document_id"])
            if getattr(doc, "status", "") in ("draft", "cancelled"):
                raise DomainError(f"{doc.number} is {doc.status} — post it before receiving money against it.", code="not_posted")
            balance = doc.total - doc.paid_amount
            if amt > balance + Decimal("0.01"):
                raise DomainError(f"{doc.number} has only {balance:,.2f} left to pay, not {amt:,.2f}.", code="over_balance")
            settle = q4(a.get("settlement") or 0)
            if settle:
                PaymentService._check_settlement(pay, a["document_type"], doc, amt, settle, balance, settle_over_limit)
            PaymentAllocation.objects.create(payment=pay, document_type=a["document_type"], document_id=str(doc.pk), document_number=doc.number, amount=amt, settlement=settle)
            PaymentService._apply(doc, a["document_type"], amt + settle)
            if settle:
                doc.settled_amount = (doc.settled_amount or 0) + settle
                doc.save(update_fields=["settled_amount"])
            remaining -= amt
        PaymentService._no_discount_with_money_left(allocations, remaining)
        return remaining

    @staticmethod
    def _no_discount_with_money_left(allocations, remaining):
        """
        A settlement discount lets go money NOT received. With money of the receipt still on no invoice one of the two is
        wrong (TDN-RCPT-00700, 3 Dec 2026: 4,582.80 booked, 4,560 on the bill, 22.80 let go — the shop paid 4,560; owner
        25 Dec: "add check so do not happen again").
        """
        if remaining > Decimal("0.01") and any(q4(a.get("settlement") or 0) > 0 for a in allocations):
            raise DomainError(f"{remaining:,.2f} of this receipt is on no invoice. Lower the amount received, or put it on the invoice instead of a settlement discount.",
                              code="settlement_money_left", status_code=400)

    @staticmethod
    @transaction.atomic
    def edit(payment, *, amount, date_=None, money_account=None, method=None, reference=None, notes=None, withholding_amount=None,
             allocations=None, settle_over_limit=False, actor=None):
        """
        Put a posted receipt right in place (owner, 6 Dec 2026: "Payment receipt edit option just for Owner Account or whoever
        has permission in role"): its invoices get back what it paid, its journal is reversed on its own date, and it is
        entered again with the new amount, date, cash or bank account and invoices — the same number, the change in its
        history. A cheque is cancelled and entered again (its deposit and clearing have their own entries).
        """
        from .models import BankStatementLine

        pay = Payment.objects.select_for_update().get(pk=payment.pk)
        if pay.direction != "in":
            raise DomainError("Only a receipt can be edited — cancel a payment and enter it again.", code="not_receipt")
        if pay.status != "posted":
            raise DomainError(f"{pay.number} is {pay.get_status_display().lower()} — only a posted receipt can be edited.", code="not_posted")
        if pay.method == "cheque" or method == "cheque":
            raise DomainError("A cheque receipt cannot be edited — cancel it and enter it again.", code="cheque")
        if pay.method == "to_supplier":
            raise DomainError(f"Money paid to {pay.paid_to.name if pay.paid_to_id else 'a supplier'} cannot be edited — cancel it and enter it again.", code="paid_to_supplier")
        live = JournalEntry.objects.filter(source_type="Payment", source_id=str(pay.pk), status="posted")
        if BankStatementLine.objects.filter(reconciled=True, matched_line__entry__in=live).exists():
            raise DomainError(f"{pay.number} is matched on a bank statement — unmatch it first.", code="reconciled")
        cash_acc, bank_acc = PaymentService.money_account(money_account) if money_account else (pay.cash_account, pay.bank_account)
        if cash_acc is None and bank_acc is None:
            raise DomainError("Pick where the money went — a cash or bank account.", code="money_account")
        method = "cash" if cash_acc is not None else (method if method in ("bank_transfer", "online") else (pay.method if pay.method in ("bank_transfer", "online") else "bank_transfer"))
        amount = q4(amount)
        if amount <= 0:
            raise DomainError("Amount must be positive.")
        shape = lambda p: {"amount": str(p.amount), "date": str(p.date), "method": p.method,   # noqa: E731
                           "account": (p.cash_account.name if p.cash_account_id else p.bank_account.name if p.bank_account_id else ""),
                           "reference": p.reference, "invoices": {a.document_number: str(a.amount + (a.settlement or 0)) for a in p.allocations.all()}}
        before = shape(pay)
        old_amount, old_date = pay.amount, pay.date
        for a in pay.allocations.all():
            doc = PaymentService._load(a.document_type, a.document_id)
            PaymentService._unsettle(doc, a)
            PaymentService._apply(doc, a.document_type, -(a.amount + (a.settlement or 0)))
        pay.allocations.all().delete()
        for je in live:
            PostingService.reverse(je, date_=old_date, memo=f"Edited {pay.number}")
        pay.amount, pay.date, pay.method = amount, date_ or pay.date, method
        pay.cash_account, pay.bank_account = (cash_acc, None) if cash_acc is not None else (None, bank_acc)
        if reference is not None:
            pay.reference = reference
        if notes is not None:
            pay.notes = notes
        if withholding_amount is not None:
            pay.withholding_amount = q4(withholding_amount or 0)
        pay.save()
        remaining = PaymentService._allocate_into(pay, list(allocations or []), amount, settle_over_limit)
        pay.unallocated = max(remaining, Decimal("0"))
        pay.journal = PostingService.post_payment(pay)
        pay.save(update_fields=["unallocated", "journal", "updated_at"])
        if amount != old_amount and pay.delivery_note_id:
            # cash taken at a stop: the stop and its trip say what the receipt says
            dn = pay.delivery_note
            dn.cash_collected = max((dn.cash_collected or 0) + amount - old_amount, Decimal("0"))
            dn.save(update_fields=["cash_collected"])
            if dn.trip_id:
                dn.trip.cash_collected = max((dn.trip.cash_collected or 0) + amount - old_amount, Decimal("0"))
                dn.trip.save(update_fields=["cash_collected"])
        AuditService.log("payment.edited", pay, before=before, after=shape(pay), actor=actor)
        return pay

    @staticmethod
    def _check_settlement(pay, doc_type, doc, amt, settle, balance, over_limit_allowed):
        """
        A receipt may let a customer's last few rupees go to close an invoice — 604 billed, 600 paid, 4 to Settlement
        Discount (owner, 27 Nov 2026). Only on a customer's invoice, only what closes it, never on a cheque (a bounce
        would leave the discount behind: let it go once the cheque clears), and above the limit (Settings, Rs 50) only
        for the owner or a user given the right.
        """
        if settle < 0:
            raise DomainError("A settlement discount cannot be negative.", status_code=400)
        if pay.direction != "in" or doc_type != "sales_invoice":
            raise DomainError("A settlement discount closes a customer's invoice on a receipt.", code="settlement_not_here", status_code=400)
        if pay.method == "cheque":
            raise DomainError("No settlement discount on a cheque — record it when the cheque has cleared.", code="settlement_cheque", status_code=400)
        if abs(amt + settle - balance) > Decimal("0.01"):
            raise DomainError(f"The settlement discount closes {doc.number}: {balance:,.2f} due, {amt:,.2f} received — {balance - amt:,.2f} to let go, not {settle:,.2f}.",
                              code="settlement_not_closing", status_code=400)
        limit = Decimal(str(get_current_tenant().setting("settlement_discount_limit") or 0))
        if settle > limit and not over_limit_allowed:
            raise DomainError(f"A settlement discount above Rs {limit:,.0f} needs the owner or the right to allow it.", code="settlement_over_limit", status_code=403)

    @staticmethod
    def _load(doc_type, doc_id):
        if doc_type == "sales_invoice":
            from apps.sales.models import SalesInvoice

            return SalesInvoice.objects.get(pk=doc_id)
        if doc_type == "purchase_bill":
            from apps.purchasing.models import PurchaseBill

            return PurchaseBill.objects.get(pk=doc_id)
        if doc_type == "company_claim":
            from apps.sales.models import CompanyClaim

            return CompanyClaim.objects.get(pk=doc_id)
        raise DomainError(f"Unknown document type {doc_type}")

    @staticmethod
    @transaction.atomic
    def allocate(payment, allocations):
        if payment.partner_type == "supplier":
            SupplierBills.lock(payment.partner_id)
            payment.refresh_from_db(fields=["unallocated", "status"])
        if allocations and not PaymentService.settles(payment.direction, payment.partner_type):
            raise DomainError(f"{payment.number} gives money back: it settles no document.", code="wrong_way")
        remaining = payment.unallocated
        for a in allocations:
            amt = q4(a["amount"])
            if amt > remaining:
                raise DomainError("Allocation exceeds unallocated amount.")
            doc = PaymentService._load(a["document_type"], a["document_id"])
            # a draft (or cancelled) document is not on the books: settling it would mark it paid without it ever
            # having been posted — the receipt stays on account until the document is posted
            if getattr(doc, "status", "") in ("draft", "cancelled"):
                raise DomainError(f"{doc.number} is {doc.status} — post it before receiving money against it.", code="not_posted")
            if amt > doc.total - doc.paid_amount + Decimal("0.01"):
                raise DomainError(f"Allocation exceeds balance of {doc.number}.")
            PaymentAllocation.objects.create(payment=payment, document_type=a["document_type"], document_id=str(doc.pk), document_number=doc.number, amount=amt)
            PaymentService._apply(doc, a["document_type"], amt)
            remaining -= amt
        payment.unallocated = remaining
        payment.save(update_fields=["unallocated"])
        return payment

    @staticmethod
    def take_back_settlement(inv, reason=""):
        """
        A bill credited in full (its delivery cancelled) gives back the few rupees let go on it: the customer is owed what
        they PAID — TDN-INV-01231-2, 4,320 cash + 5 let go, is 4,320 of credit, not 4,325. settle_remaining in reverse:
        on the receipt, at its date (the reports count a settlement discount by its receipt's date), so cancelling that
        receipt later reverses both and still comes out right.
        """
        allocs = (PaymentAllocation.objects.select_for_update().filter(document_type="sales_invoice", document_id=str(inv.pk), settlement__gt=0, payment__direction="in")
                  .exclude(payment__status="cancelled").select_related("payment"))
        for alloc in allocs:
            amt, pay = alloc.settlement, alloc.payment
            alloc.settlement = Decimal("0")
            alloc.save(update_fields=["settlement"])
            PaymentService._apply(inv, "sales_invoice", -amt)
            inv.settled_amount = max((inv.settled_amount or 0) - amt, Decimal("0"))
            inv.save(update_fields=["settled_amount"])
            ar = inv.customer.account if inv.customer.account_id else account_for("ar", "payment")
            memo = f"Settlement discount taken back {inv.number} — {pay.number}" + (f" ({reason})" if reason else "")
            je = PostingService.post([
                Line(ar, debit=amt, description=memo, partner_type="customer", partner_id=inv.customer_id),
                Line(account_for("settlement_discount", "payment"), credit=amt, description=memo),
            ], date_=pay.date, memo=memo, source=pay)
            AuditService.log("invoice.settlement_taken_back", inv, after={"amount": str(amt), "receipt": pay.number, "journal": je.number, "reason": reason})
        return inv

    @staticmethod
    @transaction.atomic
    def settle_remaining(inv, *, over_limit_allowed=False, reason=""):
        """
        Close an invoice already paid a few rupees short (owner, 27 Nov 2026: "check current invoice and its payment … if
        same reason for partial, then close them and update accounting"): what is left goes to Settlement Discount, on the
        last receipt against it and at its date — so cancelling that receipt brings it back, as one taken at the receipt does.
        """
        from apps.sales.models import SalesInvoice

        inv = SalesInvoice.objects.select_for_update().get(pk=inv.pk)
        left = q4(inv.total - inv.paid_amount)
        if inv.status in ("draft", "cancelled") or left <= 0:
            raise DomainError(f"{inv.number} has nothing left to settle.", code="nothing_left", status_code=400)
        alloc = (PaymentAllocation.objects.select_for_update().filter(document_type="sales_invoice", document_id=str(inv.pk), payment__direction="in")
                 .exclude(payment__status="cancelled").select_related("payment").order_by("-payment__date", "-payment__created_at").first())
        if alloc is None:
            raise DomainError(f"No money has been received on {inv.number} — a settlement discount closes an invoice paid short.", code="settlement_no_receipt", status_code=400)
        pay = alloc.payment
        if pay.method == "cheque" and pay.cheque_status != "cleared":
            raise DomainError(f"{pay.number} is a cheque not cleared yet — settle once it clears.", code="settlement_cheque", status_code=400)
        if (pay.unallocated or 0) > Decimal("0.01"):
            raise DomainError(f"{pay.number} still has {pay.unallocated:,.2f} on no invoice. Put it on {inv.number} instead of a settlement discount.",
                              code="settlement_money_left", status_code=400)
        limit = Decimal(str(get_current_tenant().setting("settlement_discount_limit") or 0))
        if left > limit and not over_limit_allowed:
            raise DomainError(f"A settlement discount above Rs {limit:,.0f} needs the owner or the right to allow it.", code="settlement_over_limit", status_code=403)
        alloc.settlement = (alloc.settlement or 0) + left
        alloc.save(update_fields=["settlement"])
        PaymentService._apply(inv, "sales_invoice", left)
        inv.settled_amount = (inv.settled_amount or 0) + left
        inv.save(update_fields=["settled_amount"])
        ar = inv.customer.account if inv.customer.account_id else account_for("ar", "payment")
        je = PostingService.post([
            Line(account_for("settlement_discount", "payment"), debit=left, description=f"Settlement discount {inv.number} — {pay.number}"),
            Line(ar, credit=left, description=f"Settlement discount {inv.number} — {pay.number}", partner_type="customer", partner_id=inv.customer_id),
        ], date_=pay.date, memo=f"Settlement discount {inv.number} — {pay.number}", source=pay)
        AuditService.log("invoice.settlement_discount", inv, after={"amount": str(left), "receipt": pay.number, "journal": je.number, "reason": reason})
        return inv

    @staticmethod
    def _unsettle(doc, allocation):
        """A cancelled receipt's settlement discount is owed again."""
        if allocation.settlement:
            doc.settled_amount = max((doc.settled_amount or 0) - allocation.settlement, Decimal("0"))
            doc.save(update_fields=["settled_amount"])

    @staticmethod
    @transaction.atomic
    def cancel(payment, reason=""):
        supplier = None
        if payment.partner_type == "supplier":
            supplier = SupplierBills.lock(payment.partner_id)
            payment = Payment.objects.get(pk=payment.pk)
        elif payment.method == "to_supplier" and payment.paid_to_id:
            supplier = SupplierBills.lock(payment.paid_to_id)   # its bills open again, below
            payment = Payment.objects.get(pk=payment.pk)
        if payment.status == "cancelled":
            raise DomainError("Already cancelled.")
        if SupplierBills.is_set_off(payment):
            raise DomainError(f"{payment.number} is {payment.partner_name}'s discount claims and returns. It changes with them, and is not cancelled by hand.", code="set_off")
        if payment.status == "draft":
            raise DomainError(f"{payment.number} follows {payment.journal.number if payment.journal_id else 'its voucher'}, which is a draft. Post or delete that voucher.", code="held_payment")
        # a bounced cheque was undone by its bounce — allocations, entries and any refund — so cancelling it only
        # closes the record; undoing it again would credit the customer twice (review, 30 Oct 2026)
        if payment.cheque_status != "bounced":
            for a in payment.allocations.all():
                doc = PaymentService._load(a.document_type, a.document_id)
                PaymentService._unsettle(doc, a)
                PaymentService._apply(doc, a.document_type, -(a.amount + (a.settlement or 0)))
            # cancelled before its entry is reversed: reversing a voucher cancels what it paid, and this one is done already
            payment.status = "cancelled"
            payment.save(update_fields=["status", "updated_at"])
            if payment.journal_id:
                PostingService.reverse(payment.journal, memo=f"Cancelled {payment.number}: {reason}")
                if payment.method == "to_supplier":
                    # what we owed the supplier is owed again: off its bills (owner, 29 Dec 2026)
                    SupplierBills.voucher_gone(payment.journal, f"{payment.number} was cancelled")
            # a cleared cheque also moved the bank: that comes off too, or the cheque account is left holding it
            for je in JournalEntry.objects.filter(source_type="Payment", source_id=str(payment.pk), status="posted").exclude(pk=payment.journal_id):
                PostingService.reverse(je, memo=f"Cancelled {payment.number}: {reason}")
            PaymentService._refund_undone(payment)
        payment.status = "cancelled"
        payment.notes = (payment.notes + f"\nCancelled: {reason}").strip()
        payment.save(update_fields=["status", "notes", "updated_at"])
        AuditService.log("payment.cancelled", payment, after={"reason": reason})
        if supplier is not None:
            SupplierBills.settle(supplier)
        return payment

    @staticmethod
    @transaction.atomic
    def cheque_event(payment, event, bank_account=None, charges=Decimal("0")):
        if payment.method != "cheque":
            raise DomainError("Not a cheque payment.")
        if payment.status == "cancelled":
            raise DomainError(f"{payment.number} is cancelled — its cheque is no longer tracked.")
        supplier = SupplierBills.lock(payment.partner_id) if payment.partner_type == "supplier" else None
        order = ["pending", "deposited", "cleared"]
        if event == "deposited" and payment.cheque_status != "pending":
            raise DomainError("Cheque is not pending.")
        if event == "cleared" and payment.cheque_status not in ("deposited", "pending"):
            raise DomainError("Cheque must be deposited first.")
        if event == "bounced" and payment.cheque_status in ("cleared", "bounced"):
            raise DomainError("Cheque already cleared/bounced.")
        je = PostingService.post_cheque_event(payment, event, bank_account, charges)
        if event == "deposited" and bank_account is not None:
            payment.bank_account = bank_account
        payment.cheque_status = event
        payment.save(update_fields=["cheque_status", "bank_account", "updated_at"])
        if event == "bounced" and payment.direction == "out":
            PaymentService._refund_undone(payment)
        if event == "bounced":
            for a in payment.allocations.all():
                doc = PaymentService._load(a.document_type, a.document_id)
                PaymentService._unsettle(doc, a)
                PaymentService._apply(doc, a.document_type, -(a.amount + (a.settlement or 0)))
            payment.allocations.all().delete()
            payment.unallocated = Decimal("0")
            payment.save(update_fields=["unallocated"])
            if supplier is not None:
                SupplierBills.settle(supplier)
        AuditService.log(f"cheque.{event}", payment, after={"journal": je.number if je else None})
        return payment


class ExpenseService:
    @staticmethod
    @transaction.atomic
    def submit(exp):
        if exp.status != "draft":
            raise DomainError("Only drafts can be submitted.")
        from apps.accounts.models import TenantMembership

        user = get_current_user()
        m = TenantMembership.objects.filter(user=user, tenant=exp.tenant).first() if getattr(user, "is_authenticated", False) else None
        if m and m.has_perm("cash.approve_expense"):
            limit = m.approval_limit("expense")
            if limit is None or exp.total <= Decimal(str(limit)):
                return ExpenseService.approve(exp, force=True)
        exp.status = "submitted"
        exp.save(update_fields=["status", "updated_at"])
        from apps.core.notifications import notify_permission

        notify_permission("cash.approve_expense", "approval.pending", f"Expense {exp.number} needs approval", f"{exp.category.name} · {exp.total:.2f}", {"expense_id": str(exp.id)})
        return exp

    @staticmethod
    @transaction.atomic
    def approve(exp, force=False):
        if exp.status not in ("draft", "submitted"):
            raise DomainError("Expense cannot be approved from this status.")
        exp.status = "approved"
        exp.approved_by = get_current_user() if getattr(get_current_user(), "is_authenticated", False) else None
        exp.save(update_fields=["status", "approved_by", "updated_at"])
        if exp.paid_from_bank_id or exp.paid_from_cash_id:
            exp.status = "paid"
            exp.save(update_fields=["status"])
        PostingService.post_expense(exp)
        AuditService.log("status.approved", exp, after={"status": exp.status, "total": str(exp.total)})
        return exp

    @staticmethod
    @transaction.atomic
    def pay(exp, bank_account=None, cash_account=None):
        if exp.status != "approved":
            raise DomainError("Expense must be approved first.")
        if exp.journal_id:
            PostingService.reverse_for_repost(exp.journal, memo=f"Re-post {exp.number} on payment")
        exp.paid_from_bank, exp.paid_from_cash = bank_account, cash_account if bank_account is None else None
        exp.status = "paid"
        exp.save()
        PostingService.post_expense(exp)
        return exp

    @staticmethod
    def reject(exp, reason=""):
        exp.status = "rejected"
        exp.notes = (exp.notes + f"\nRejected: {reason}").strip()
        exp.save(update_fields=["status", "notes", "updated_at"])
        return exp


class PeriodService:
    @staticmethod
    def checks(period):
        """Pre-close checks (§6.8)."""
        from apps.inventory.models import StockLevel
        from apps.purchasing.models import GoodsReceipt
        from apps.sales.models import RepCollection, SalesInvoice

        issues = []
        n = GoodsReceipt.objects.filter(status="draft", date__lte=period.end).count()
        if n:
            issues.append({"level": "error", "message": f"{n} unposted goods receipt(s) dated on/before {period.end}."})
        n = SalesInvoice.objects.filter(status="draft", date__lte=period.end).count()
        if n:
            issues.append({"level": "error", "message": f"{n} draft invoice(s) dated on/before {period.end}."})
        n = JournalEntry.objects.filter(status="draft", date__lte=period.end).count()
        if n:
            issues.append({"level": "warning", "message": f"{n} draft journal(s) not posted."})
        from .models import BankStatementLine

        n = BankStatementLine.objects.filter(reconciled=False, date__lte=period.end).count()
        if n:
            issues.append({"level": "warning", "message": f"{n} bank statement line(s) unreconciled."})
        inv_value = sum((lv.qty_on_hand * (lv.variant.avg_cost or lv.variant.cost_price) for lv in StockLevel.objects.filter(qty_on_hand__gt=0).select_related("variant")), Decimal("0"))
        gl_inv = ReportQueries.account_balance(account_for("inventory"), period.end)
        if abs(inv_value - gl_inv) > Decimal("1"):
            issues.append({"level": "warning", "message": f"Inventory value {inv_value:.2f} ≠ GL stock account {gl_inv:.2f}."})
        from apps.partners.models import Supplier

        for s in Supplier.objects.all():
            off = SupplierBills.difference(s)
            if abs(off) > Decimal("1"):
                issues.append({"level": "warning", "message": f"{s.name}: its bills say {SupplierBills.owed(s):,.2f} is owed, its ledger {SupplierBills.ledger(s):,.2f}."})
        days = get_current_tenant().setting("rep_unsettled_alert_days")
        n = RepCollection.objects.filter(status="held_by_rep", date__lte=period.end - timezone.timedelta(days=days or 3)).count()
        if n:
            issues.append({"level": "warning", "message": f"{n} rep collection(s) unsettled for more than {days} days."})
        return issues

    @staticmethod
    @transaction.atomic
    def close(period, force=False):
        if period.status == "closed":
            raise DomainError("Period already closed.")
        issues = PeriodService.checks(period)
        if any(i["level"] == "error" for i in issues) and not force:
            raise DomainError("Period cannot be closed.", errors={"issues": issues})
        period.status = "closed"
        period.closed_by = get_current_user()
        period.closed_at = timezone.now()
        period.save()
        AuditService.log("period.closed", period, after={"issues": issues})
        return period

    @staticmethod
    def reopen(period, reason=""):
        if period.fiscal_year.status == "closed":
            raise DomainError("Fiscal year is closed.")
        period.status = "open"
        period.save(update_fields=["status"])
        AuditService.log("period.reopened", period, after={"reason": reason})
        return period


class BankOpeningBalance:
    """
    A bank account's opening balance, posted: Dr the bank / Cr Opening Balance Equity (an overdraft the other way
    round), dated the opening day — the way customer and supplier openings are posted (PartnerOpeningBalance).

    It used to be added on top of the ledger by the bank screen, the reconciliation and the dashboard only, so the
    trial balance, balance sheet, bank book and cash flow never saw it (accounting fixes, 13 Dec 2026). Changing the
    amount or the day reverses the old entry on its own date and posts the new one.
    """

    @staticmethod
    @transaction.atomic
    def set(ba, amount, as_of=None):
        amount = q4(Decimal(str(amount or 0)))
        as_of = as_of or ba.opening_balance_date or timezone.localdate()
        old = ba.opening_journal if ba.opening_journal_id else None
        if old is not None and old.status == "posted" and q4(ba.opening_balance) == amount and old.date == as_of:
            return ba
        if amount:
            # an opening batch (demo's DD-OB-00001) may already have put this bank's opening in: never a second one
            other = (JournalLine.objects.filter(account=ba.account, entry__type="opening", entry__status="posted")
                     .exclude(entry=old).select_related("entry").first())
            if other is not None:
                raise DomainError(f"{ba.name} already has an opening balance in {other.entry.number}. Correct it there, or leave this at 0.", code="opening_exists", status_code=400)
        if old is not None and old.status == "posted":
            PostingService.reverse_for_repost(old, memo=f"Opening balance corrected — {ba.name}")
        entry = None
        if amount:
            equity, memo = account_for("opening_equity"), f"Opening balance — {ba.name}"
            if amount > 0:
                lines = [Line(ba.account, debit=amount, description=memo), Line(equity, credit=amount, description=memo)]
            else:
                lines = [Line(equity, debit=-amount, description=memo), Line(ba.account, credit=-amount, description=memo)]
            entry = PostingService.post(lines, date_=as_of, memo=memo, type_="opening", source=ba)
        ba.opening_balance, ba.opening_balance_date, ba.opening_journal = amount, (as_of if amount else None), entry
        ba.save(update_fields=["opening_balance", "opening_balance_date", "opening_journal"])
        AuditService.log("bank.opening_balance", ba, after={"amount": str(amount), "as_of": str(as_of), "journal": entry.number if entry else ""})
        return ba


class ReconciliationService:
    @staticmethod
    @transaction.atomic
    def import_statement(bank_account, rows):
        from .models import BankStatementLine

        created = []
        for r in rows:
            created.append(BankStatementLine.objects.create(bank_account=bank_account, date=r["date"], description=r.get("description", ""), reference=r.get("reference", ""), amount=q4(r["amount"])))
        return created

    @staticmethod
    def auto_match(bank_account, days_tolerance=3):
        from .models import BankStatementLine

        matched = 0
        for sl in BankStatementLine.objects.filter(bank_account=bank_account, reconciled=False):
            cand = JournalLine.objects.filter(account=bank_account.account, entry__status__in=GL_LIVE, entry__date__gte=sl.date - timezone.timedelta(days=days_tolerance), entry__date__lte=sl.date + timezone.timedelta(days=days_tolerance)).exclude(id__in=BankStatementLine.objects.filter(matched_line__isnull=False).values_list("matched_line_id", flat=True))
            amt = sl.amount
            cand = cand.filter(debit=amt) if amt > 0 else cand.filter(credit=-amt)
            if sl.reference:
                pref = cand.filter(entry__memo__icontains=sl.reference) | cand.filter(description__icontains=sl.reference)
                if pref.exists():
                    cand = pref
            line = cand.first()
            if line:
                sl.matched_line, sl.reconciled, sl.reconciled_at = line, True, timezone.now()
                sl.save()
                matched += 1
        return matched

    @staticmethod
    def report(bank_account, as_of):
        from .models import BankStatementLine

        gl = ReportQueries.account_balance(bank_account.account, as_of)  # the opening balance is posted (BankOpeningBalance)
        unrec = BankStatementLine.objects.filter(bank_account=bank_account, reconciled=False, date__lte=as_of)
        unrec_total = unrec.aggregate(s=Sum("amount"))["s"] or Decimal("0")
        return {"gl_balance": str(gl), "unreconciled_statement_total": str(unrec_total), "unreconciled_count": unrec.count(), "statement_balance_estimate": str(gl - unrec_total)}


class ReportQueries:
    @staticmethod
    def account_balance(account, as_of=None, from_date=None):
        qs = JournalLine.objects.filter(account=account, entry__status__in=GL_LIVE)
        if as_of:
            qs = qs.filter(entry__date__lte=as_of)
        if from_date:
            qs = qs.filter(entry__date__gte=from_date)
        agg = qs.aggregate(d=Sum("debit"), c=Sum("credit"))
        return (agg["d"] or Decimal("0")) - (agg["c"] or Decimal("0")) + (account.opening_balance if not from_date else Decimal("0"))
