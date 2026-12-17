"""
A supplier's bills kept in step with its ledger (owner, 17 Dec 2026).

Three payments to Keune were typed as vouchers. A voucher moved the ledger and left the bills open, so days later the
same bills were paid again with Make Payment, and the books read 8,970,400 too much paid. Discount claims netted off
what we owe had the same gap. Now everything that takes money off a supplier's payable is on its bills by itself:

  voucher   a manual entry (CPV, BPV, JV …) that debits the payable is a Payment of its own, linked to that entry and
            posting nothing: on the oldest open bills while the voucher is posted, off them when it goes back to draft,
            is reversed or is deleted.
  set-off   discount claims netted off what we owe, goods returned to the supplier, and what a customer's return puts
            back: one running Payment a month with no entry behind it, its amount always what the ledger says.
  advance   money paid ahead (marked so on Make Payment, or left over from a voucher) goes on the next bill posted.

So the open bills, less what is on no bill, are what the ledger says we owe: `difference()` is the check of it.
"""
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import F, Q, Sum
from django.utils import timezone

from apps.core.audit import AuditService
from apps.core.exceptions import DomainError
from apps.core.numbering import next_number
from apps.core.tenancy import get_current_tenant, get_current_user, tenant_context

from .models import GL_LIVE, BankAccount, CashAccount, JournalEntry, JournalLine, Payment, PaymentAllocation, PostingRule

ZERO = Decimal("0")
# the documents whose entries move a supplier's payable without money changing hands
SET_OFF_SOURCES = ("CompanyClaim", "CreditNote", "PurchaseReturn")
OPEN_BILL = ("posted", "partially_paid")
RECENT_DAYS = 7
# below a rupee it is the paisa of a rounded payment, not money paid ahead
ROUNDING = Decimal("1")


def _sum(qs, field):
    return qs.aggregate(s=Sum(field))["s"] or ZERO


class SupplierBills:
    # ------------------------------------------------------------------ reading
    @staticmethod
    def lock(supplier_id):
        """
        One change to a supplier's bills at a time: two at once would read the same balance and one would be lost. Taken
        BEFORE any document number — a payment holds the supplier while it waits for its journal number, so nothing may
        hold the journal number while it waits for the supplier. `no_key`: new bills and claims may still point at it.
        """
        from apps.partners.models import Supplier

        return Supplier.objects.select_for_update(no_key=True).filter(pk=supplier_id).first() if supplier_id else None

    @staticmethod
    def payable_ids(supplier):
        """The accounts this supplier's payable sits on: its own, and the company's shared one."""
        ids = set(PostingRule.objects.filter(role="ap").values_list("account_id", flat=True))
        return ids | ({supplier.account_id} if supplier.account_id else set())

    @staticmethod
    def suppliers_of(account_id):
        """The suppliers whose payable this account is: those with it as their own, and those with none when it is the shared one."""
        from apps.partners.models import Supplier

        q = Q(account_id=account_id)
        if PostingRule.objects.filter(role="ap", account_id=account_id).exists():
            q |= Q(account=None, is_active=True)
        return Supplier.objects.filter(q).order_by("name")

    @staticmethod
    def open_bills(supplier_id):
        from apps.purchasing.models import PurchaseBill

        return PurchaseBill.objects.filter(supplier_id=supplier_id, status__in=OPEN_BILL).order_by("due_date", "bill_date", "created_at")

    @staticmethod
    def spare(supplier_id):
        """Money paid to the supplier that is on no bill, less what it paid back."""
        live = Payment.objects.filter(partner_type="supplier", partner_id=str(supplier_id), status="posted").exclude(cheque_status="bounced")
        return _sum(live.filter(direction="out"), "unallocated") - _sum(live.filter(direction="in"), "unallocated")

    @staticmethod
    def opening_left(supplier):
        """What is still owed from before DMS: money on no bill pays that first, as SupplierService.outstanding reads it."""
        return max(Decimal(supplier.opening_balance or 0) - max(SupplierBills.spare(supplier.pk), ZERO), ZERO)

    @staticmethod
    def free(supplier):
        """What may still go on a bill: the money on none, once the opening balance is paid."""
        return max(SupplierBills.spare(supplier.pk) - Decimal(supplier.opening_balance or 0), ZERO)

    @staticmethod
    def ledger(supplier):
        """What the books say we owe the supplier."""
        lines = JournalLine.objects.filter(partner_type="supplier", partner_id=str(supplier.pk), account_id__in=SupplierBills.payable_ids(supplier), entry__status__in=GL_LIVE)
        return _sum(lines, "credit") - _sum(lines, "debit")

    @staticmethod
    def owed(supplier):
        """What the bills say we owe: what is left of them and of the opening balance, less money on no bill."""
        from apps.purchasing.models import PurchaseBill

        # the paid ones too: one paid to the paisa still differs from its total by a fraction of one
        bills = PurchaseBill.objects.filter(supplier=supplier, status__in=(*OPEN_BILL, "paid")).aggregate(t=Sum("total"), p=Sum("paid_amount"))
        opening = JournalLine.objects.filter(partner_type="supplier", partner_id=str(supplier.pk), account_id__in=SupplierBills.payable_ids(supplier), entry__status__in=GL_LIVE, entry__type="opening")
        return (bills["t"] or ZERO) - (bills["p"] or ZERO) + _sum(opening, "credit") - _sum(opening, "debit") - SupplierBills.spare(supplier.pk)

    @staticmethod
    def difference(supplier):
        """The bills against the ledger: zero when they agree."""
        return SupplierBills.owed(supplier) - SupplierBills.ledger(supplier)

    # ------------------------------------------------------------------ money on and off bills
    @staticmethod
    def place(pay, bills=None, limit=None):
        """Put a payment's money that is on no bill on these bills (or the oldest open ones). Returns what went on."""
        from .services import PaymentService

        left = pay.unallocated if limit is None else min(pay.unallocated, limit)
        placed = ZERO
        for bill in SupplierBills.open_bills(pay.partner_id) if bills is None else bills:
            take = min(bill.total - bill.paid_amount, left)
            if take <= 0:
                if left <= 0:
                    break
                continue
            row = pay.allocations.filter(document_type="purchase_bill", document_id=str(bill.pk), auto=True).first()
            if row is None:
                PaymentAllocation.objects.create(payment=pay, document_type="purchase_bill", document_id=str(bill.pk), document_number=bill.number, amount=take, auto=True)
            else:
                row.amount += take
                row.save(update_fields=["amount", "updated_at"])
            PaymentService._apply(bill, "purchase_bill", take)
            left, placed = left - take, placed + take
        if placed:
            pay.unallocated -= placed
            pay.save(update_fields=["unallocated", "updated_at"])
        return placed

    @staticmethod
    def _adjustments(supplier_id):
        """The payments nobody typed on Make Payment: vouchers and set-offs."""
        return Payment.objects.filter(direction="out", partner_type="supplier", partner_id=str(supplier_id), method="adjustment")

    @staticmethod
    def settle(supplier):
        """Voucher and claim money that came off a bill goes on the oldest open ones. A marked advance waits for the next bill."""
        free = SupplierBills.free(supplier)
        for pay in SupplierBills._adjustments(supplier.pk).filter(status="posted", unallocated__gt=0).order_by("date", "created_at"):
            if free <= 0:
                break
            free -= SupplierBills.place(pay, limit=free)

    @staticmethod
    def bill_posted(bill):
        """Money already paid ahead goes on the bill it was waiting for."""
        supplier = SupplierBills.lock(bill.supplier_id)
        free, used = SupplierBills.free(supplier), {}
        paid_ahead = Payment.objects.filter(direction="out", partner_type="supplier", partner_id=str(supplier.pk), status="posted", unallocated__gt=0)
        for pay in paid_ahead.exclude(cheque_status="bounced").order_by("date", "created_at"):
            if free <= 0 or bill.total - bill.paid_amount <= 0:
                break
            took = SupplierBills.place(pay, [bill], limit=free)
            if took:
                free -= took
                used[pay.number] = str(took)
        if used:
            AuditService.log("bill.paid_ahead", bill, after={"payments": used, "paid": str(bill.paid_amount)})

    @staticmethod
    def release(bill):
        """
        A bill being cancelled lets go of the money the system put on it: an advance is an advance again, voucher and
        claim money moves to the next open bill. A payment somebody made on this very bill is theirs to cancel first.
        """
        from .services import PaymentService

        rows = list(PaymentAllocation.objects.filter(document_type="purchase_bill", document_id=str(bill.pk), payment__status="posted").select_related("payment"))
        direct = sorted({a.payment.number for a in rows if not a.auto and a.payment.method != "adjustment"})
        if direct:
            raise DomainError(f"{bill.number} was paid by {', '.join(direct)}. Cancel that payment first.", code="bill_paid")
        for a in rows:
            PaymentService._apply(bill, "purchase_bill", -a.amount)
            Payment.objects.filter(pk=a.payment_id).update(unallocated=F("unallocated") + a.amount)
            a.delete()
        if rows:
            AuditService.log("bill.money_released", bill, after={a.payment.number: str(a.amount) for a in rows})

    # ------------------------------------------------------------------ vouchers
    @staticmethod
    def debits(entry):
        """{supplier id: what this entry takes off its payable}, net of what it puts on."""
        net, payable = defaultdict(Decimal), {}
        for l in entry.lines.filter(partner_type="supplier").exclude(partner_id=""):
            if l.partner_id not in payable:
                from apps.partners.models import Supplier

                s = Supplier.objects.filter(pk=l.partner_id).first()
                payable[l.partner_id] = SupplierBills.payable_ids(s) if s is not None else set()
            if l.account_id in payable[l.partner_id]:
                net[l.partner_id] += (l.debit or ZERO) - (l.credit or ZERO)
        return {sid: amount for sid, amount in net.items() if amount > 0}

    @staticmethod
    def _of_voucher(entry):
        return Payment.objects.filter(journal=entry, direction="out", partner_type="supplier", method="adjustment")

    @staticmethod
    def lock_voucher(entry):
        """The suppliers a voucher names, always in one order, before its number or its reversal's is taken."""
        for sid in sorted(set(entry.lines.filter(partner_type="supplier").exclude(partner_id="").values_list("partner_id", flat=True))):
            SupplierBills.lock(sid)

    @staticmethod
    def voucher_posted(entry, paid_by=None):
        """
        What a voucher pays a supplier goes on that supplier's bills, under a payment number of its own. One that went
        back to draft to be corrected keeps its number, and the bills it was on as far as they are still open.
        """
        paid_by = paid_by or entry.number
        debits = SupplierBills.debits(entry)
        held = {p.partner_id: p for p in SupplierBills._of_voucher(entry).filter(status="draft")}
        for sid in sorted(set(debits) | set(held)):
            supplier, pay = SupplierBills.lock(sid), held.get(sid)
            if sid not in debits:
                SupplierBills._withdraw(pay, f"{paid_by} no longer pays {pay.partner_name}")
                continue
            was_on = []
            if pay is None:
                pay = Payment(number=next_number("payment_out"), direction="out", partner_type="supplier", partner_id=sid, method="adjustment", journal=entry)
            else:
                was_on = list(pay.allocations.all())
                pay.allocations.all().delete()
            pay.partner_name, pay.date, pay.reference, pay.status = supplier.name, entry.date, f"Paid by {paid_by}", "posted"
            pay.amount = pay.unallocated = debits[sid]
            pay.collected_by = entry.posted_by
            pay.save()
            for a in was_on:
                SupplierBills.place(pay, SupplierBills.open_bills(sid).filter(pk=a.document_id), limit=a.amount)
            SupplierBills.place(pay)
            AuditService.log("payment.from_voucher", pay, after={"voucher": paid_by, "amount": str(pay.amount), "on_no_bill": str(pay.unallocated),
                                                                 "bills": {a.document_number: str(a.amount) for a in pay.allocations.all()}})

    @staticmethod
    def voucher_held(entry):
        """Back to draft: off the bills. Its payment waits, remembering them, for the voucher to be posted again."""
        for pay in SupplierBills._of_voucher(entry).filter(status="posted"):
            supplier = SupplierBills.lock(pay.partner_id)
            SupplierBills._off_bills(pay)
            pay.status = "draft"
            pay.save(update_fields=["status", "updated_at"])
            AuditService.log("payment.held", pay, after={"voucher": entry.number})
            SupplierBills.settle(supplier)

    @staticmethod
    def voucher_gone(entry, why):
        """Reversed or deleted: its payment is cancelled and the bills it was on are open again."""
        for pay in SupplierBills._of_voucher(entry).filter(status__in=("posted", "draft")):
            supplier = SupplierBills.lock(pay.partner_id)
            SupplierBills._withdraw(pay, why)
            SupplierBills.settle(supplier)

    @staticmethod
    def voucher_reversed(entry, reversal):
        """A reversal undone brings its voucher back, and with it what that voucher paid."""
        root = SupplierBills.root(entry)
        SupplierBills.voucher_gone(entry, f"{entry.number} was reversed")
        if root.pk != entry.pk and not root.source_type and set(SupplierBills.debits(reversal)) & set(SupplierBills.debits(root)):
            SupplierBills.voucher_posted(reversal, paid_by=root.number)

    @staticmethod
    def root(entry):
        """The entry a reversal (or the reversal of a reversal) goes back to."""
        while entry.source_type == "JournalEntry":
            before = JournalEntry.objects.filter(pk=entry.source_id).first()
            if before is None:
                break
            entry = before
        return entry

    @staticmethod
    def _off_bills(pay):
        from .services import PaymentService

        for a in pay.allocations.all():
            PaymentService._apply(PaymentService._load(a.document_type, a.document_id), a.document_type, -a.amount)

    @staticmethod
    def _withdraw(pay, why):
        if pay.status == "posted":
            SupplierBills._off_bills(pay)
        pay.status, pay.notes = "cancelled", f"{pay.notes}\nCancelled: {why}".strip()
        pay.save(update_fields=["status", "notes", "updated_at"])
        AuditService.log("payment.cancelled", pay, after={"reason": why})

    # ------------------------------------------------------------------ claims and returns
    @staticmethod
    def set_offs(supplier_id):
        return SupplierBills._adjustments(supplier_id).filter(journal=None)

    @staticmethod
    def is_set_off(pay):
        return pay.method == "adjustment" and pay.direction == "out" and pay.partner_type == "supplier" and pay.journal_id is None and pay.status != "cancelled"

    @staticmethod
    def set_off_target(supplier):
        """What the books took off the supplier's payable without money: claims and returned goods, less what came back."""
        entries = JournalEntry.objects.filter(source_type__in=SET_OFF_SOURCES, status__in=GL_LIVE, lines__partner_type="supplier", lines__partner_id=str(supplier.pk))
        live = undone = set(entries.values_list("pk", flat=True))
        while undone:   # a reversed entry and the one that reversed it both stay on the books
            undone = set(JournalEntry.objects.filter(pk__in=undone, status="reversed").exclude(reversed_by_entry=None).values_list("reversed_by_entry_id", flat=True)) - live
            live = live | undone
        lines = JournalLine.objects.filter(entry_id__in=live, partner_type="supplier", partner_id=str(supplier.pk), account_id__in=SupplierBills.payable_ids(supplier))
        return _sum(lines, "debit") - _sum(lines, "credit")

    @staticmethod
    @transaction.atomic
    def sync(supplier_id):
        """Bring the set-off to what the ledger says, on the oldest open bills. Returns the change."""
        supplier = SupplierBills.lock(supplier_id)
        if supplier is None:
            return ZERO
        rows = list(SupplierBills.set_offs(supplier.pk).filter(status="posted").order_by("-date", "-created_at"))
        change = max(SupplierBills.set_off_target(supplier), ZERO) - sum((p.amount for p in rows), ZERO)
        if change > 0:
            SupplierBills._set_off_more(supplier, change)
        elif change < 0:
            SupplierBills._set_off_less(rows, -change)
        return change

    @staticmethod
    def _set_off_more(supplier, amount):
        today = timezone.localdate()
        # this month's, or the one of this month that had come down to nothing
        pay = SupplierBills.set_offs(supplier.pk).filter(status__in=("posted", "draft"), date__year=today.year, date__month=today.month).order_by("-date", "-created_at").first()
        before = pay.amount if pay is not None else ZERO
        if pay is None:
            pay = Payment(number=next_number("payment_out"), direction="out", partner_type="supplier", partner_id=str(supplier.pk), method="adjustment", amount=ZERO, unallocated=ZERO)
        pay.partner_name, pay.date, pay.status = supplier.name, today, "posted"
        pay.reference = f"Discount claims and returns, {today:%B %Y}"
        pay.amount += amount
        pay.unallocated += amount
        pay.save()
        SupplierBills.place(pay, limit=amount)
        AuditService.log("payment.set_off", pay, before={"amount": str(before)}, after={"amount": str(pay.amount)})

    @staticmethod
    def _set_off_less(rows, amount):
        """A claim came off the books: first what is on no bill, then off the newest bill of the newest set-off."""
        from .services import PaymentService

        before = {p.pk: p.amount for p in rows}
        for pay in rows:
            cut = min(pay.unallocated, amount)
            pay.unallocated, pay.amount, amount = pay.unallocated - cut, pay.amount - cut, amount - cut
        for pay in rows:
            for a in list(pay.allocations.order_by("-created_at")):
                cut = min(a.amount, amount)
                if cut <= 0:
                    break
                PaymentService._apply(PaymentService._load(a.document_type, a.document_id), a.document_type, -cut)
                pay.amount, amount = pay.amount - cut, amount - cut
                if a.amount > cut:
                    a.amount -= cut
                    a.save(update_fields=["amount", "updated_at"])
                else:
                    a.delete()
        for pay in rows:
            if pay.amount != before[pay.pk]:
                # come down to nothing: it waits, under its number, for the month's next claim
                pay.status = "posted" if pay.amount > 0 else "draft"
                pay.save(update_fields=["amount", "unallocated", "status", "updated_at"])
                AuditService.log("payment.set_off", pay, before={"amount": str(before[pay.pk])}, after={"amount": str(pay.amount)})

    @staticmethod
    def ledger_changed(entry):
        """
        A claim, a return or a credit note went on the books or came off them: its suppliers' set-offs follow, once it is
        saved. After the save, not inside it — an invoice holds the journal number while it posts, and may neither wait
        for a supplier's bills nor fail over them. What is missed is caught by the next one, or by the nightly check.
        """
        if entry is None or entry.source_type not in SET_OFF_SOURCES:
            return
        for sid in set(entry.lines.filter(partner_type="supplier").exclude(partner_id="").values_list("partner_id", flat=True)):
            SupplierBills.sync_later(sid)

    @staticmethod
    def sync_later(supplier_id):
        tenant, user = get_current_tenant(), get_current_user()
        if tenant is None:
            return
        key = ("supplier-bills", str(tenant.pk), str(supplier_id))
        if any(getattr(call[1], "supplier_key", None) == key for call in transaction.get_connection().run_on_commit):
            return   # already waiting for this save: one for all its claims

        def run():
            run.supplier_key = None   # no longer waiting: a later change asks again
            with tenant_context(tenant, user):
                SupplierBills.sync(supplier_id)

        run.supplier_key = key
        transaction.on_commit(run, robust=True)


class PaymentChecks:
    """
    What is asked before money goes out (owner, 17 Dec 2026): has this supplier just been paid, does the bank or cash
    hold that much, is it more than the bills. Asked by the screens' own requests, not by services or scripts.
    """

    @staticmethod
    def recently_paid(supplier, on_date, entry=None):
        near = (Payment.objects.filter(direction="out", partner_type="supplier", partner_id=str(supplier.pk), status="posted",
                                       date__gte=on_date - timedelta(days=RECENT_DAYS), date__lte=on_date + timedelta(days=RECENT_DAYS))
                .exclude(cheque_status="bounced").exclude(method="adjustment", journal=None).select_related("journal").order_by("-date", "-created_at"))
        near = list(near.exclude(journal=entry) if entry is not None else near)
        if not near:
            return None
        said = [f"{p.amount:,.2f} on {p.date:%d/%m/%Y} ({p.journal.number if p.method == 'adjustment' else p.number})" for p in near[:4]]
        if len(near) > 4:
            said.append(f"and {len(near) - 4} more")
        return f"{supplier.name} was already paid in these days: {', '.join(said)}."

    @staticmethod
    def not_enough(account, amount, on_date):
        from .services import ReportQueries

        today = timezone.localdate()
        has = ReportQueries.account_balance(account, max(on_date, today))
        if has - amount < Decimal("-0.005"):
            return f"{account.name} has {has:,.2f}. Taking out {amount:,.2f} leaves it at {has - amount:,.2f}."
        if on_date < today:
            had = ReportQueries.account_balance(account, on_date)
            if had - amount < Decimal("-0.005"):
                return f"{account.name} had only {had:,.2f} on {on_date:%d/%m/%Y}, and this takes out {amount:,.2f}."
        return None

    @staticmethod
    def ask(found, confirmed):
        """Stop once with everything there is to look at; the screen sends it again when the person says go ahead."""
        found = [f for f in found if f]
        if found and not confirmed:
            raise DomainError(" ".join(found), code="payment_check", errors={"checks": found})

    @staticmethod
    def payment(*, partner_type, partner_id, amount, on_date, account, confirmed=False):
        """Make Payment, before it is recorded. The supplier is locked first, so a double click meets the first payment."""
        supplier = SupplierBills.lock(partner_id) if partner_type == "supplier" else None
        PaymentChecks.ask([PaymentChecks.recently_paid(supplier, on_date) if supplier is not None else None,
                           PaymentChecks.not_enough(account, amount, on_date) if account is not None else None], confirmed)

    @staticmethod
    def voucher(entry, confirmed=False):
        """A manual voucher, before it is posted."""
        from apps.partners.models import Supplier

        SupplierBills.lock_voucher(entry)
        found = []
        for sid, amount in SupplierBills.debits(entry).items():
            supplier = Supplier.objects.get(pk=sid)
            found.append(PaymentChecks.recently_paid(supplier, entry.date, entry))
            bills = SupplierBills.open_bills(sid).aggregate(t=Sum("total"), p=Sum("paid_amount"))
            unpaid = (bills["t"] or ZERO) - (bills["p"] or ZERO)
            if amount - unpaid - SupplierBills.opening_left(supplier) > ROUNDING:
                found.append(f"{supplier.name} has {unpaid:,.2f} of unpaid bills. The other {amount - unpaid:,.2f} will wait as an advance for its next bill.")
        nobody, money = defaultdict(Decimal), defaultdict(Decimal)
        bank_or_cash = set(BankAccount.objects.values_list("account_id", flat=True)) | set(CashAccount.objects.values_list("account_id", flat=True))
        for l in entry.lines.select_related("account"):
            if l.account_id in bank_or_cash:
                money[l.account] += (l.credit or ZERO) - (l.debit or ZERO)
            elif not l.partner_type:
                nobody[l.account] += (l.debit or ZERO) - (l.credit or ZERO)
        for account, amount in nobody.items():
            if amount > 0 and SupplierBills.suppliers_of(account.pk).exists():
                found.append(f"No supplier is picked for {amount:,.2f} on {account.name}, so it goes on nobody's bills.")
        for account, amount in money.items():
            if amount > 0:
                found.append(PaymentChecks.not_enough(account, amount, entry.date))
        PaymentChecks.ask(found, confirmed)

    @staticmethod
    def over_bills(supplier, over):
        """Make Payment pays the bills it is put on, or says it is an advance (owner: "Stop a payment that is more than the bills")."""
        over -= SupplierBills.opening_left(supplier)
        if over > ROUNDING:
            raise DomainError(f"{over:,.2f} of this payment is on no bill of {supplier.name}. Put it on a bill, lower the amount, or keep it as an advance.", code="over_bills", errors={"over": f"{over:.2f}"})
