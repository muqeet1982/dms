from decimal import Decimal

from django.db.models import Q, Sum
from django.utils import timezone
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.audit import AuditService
from apps.accounts.page_permissions import extra_perm, page_perms
from apps.core.exceptions import DomainError
from apps.core.numbering import next_number
from apps.core.permissions import IsTenantUser, require_perm
from apps.core.viewsets import DocumentViewSet, TenantModelViewSet
from apps.core.plan_limits import PlanLimitService

from .coa_template import ensure_fiscal_year
from .models import GL_LIVE, Account, AccountingPeriod, BankAccount, BankStatementLine, CashAccount, ChequeBook, ChequeLeaf, CostCentre, Expense, FiscalYear, JournalEntry, JournalLine, OpeningBalanceBatch, Payment, PostingRule
from .serializers import (
    AccountSerializer, AccountingPeriodSerializer, BankAccountSerializer, BankStatementLineSerializer, CashAccountSerializer,
    ChequeBookSerializer, ChequeLeafSerializer, CostCentreSerializer, ExpenseSerializer,
    FiscalYearSerializer, JournalEntrySerializer, OpeningBalanceBatchSerializer, PaymentSerializer, PostingRuleSerializer,
)
from django.db import transaction

from .services import BankOpeningBalance, ChequeBookService, ExpenseService, PaymentService, PeriodService, PostingService, ReconciliationService, ReportQueries
from .supplier_bills import PaymentChecks, SupplierBills


class AccountViewSet(TenantModelViewSet):
    serializer_class = AccountSerializer
    perm_map = page_perms("accounts", {"tree": "accounting.view_account", "ledger": "accounting.view_account"})
    filterset_fields = ["type", "level", "is_group", "is_active", "parent", "subtype"]
    search_fields = ["code", "name"]
    pagination_class = None
    queryset = Account.objects.select_related("parent")

    def perform_create(self, serializer):
        acct = serializer.save()
        # A posting account added under the Bank Accounts / Cash groups must also exist as the operational
        # bank/cash record, or it never appears in the payment forms — the owner added "Meezan Test" straight
        # into the chart and then could not pick it on a receipt. The wrapper is created here, both ways stay
        # usable, and the account gets the subtype the posting rules key on.
        if not acct.is_group:
            lineage = []
            p = acct.parent
            while p is not None:
                lineage.append(p.code)
                p = p.parent
            if "1-01-002" in lineage and not BankAccount.objects.filter(account=acct).exists():
                if not acct.subtype:
                    acct.subtype = "bank"
                    acct.save(update_fields=["subtype"])
                BankAccount.objects.create(name=acct.name, account=acct)
            elif "1-01-001" in lineage and not CashAccount.objects.filter(account=acct).exists():
                if not acct.subtype:
                    acct.subtype = "cash"
                    acct.save(update_fields=["subtype"])
                CashAccount.objects.create(name=acct.name, account=acct)

    def perform_destroy(self, instance):
        if instance.is_system:
            raise DomainError("System accounts cannot be deleted.")
        if instance.lines.exists() or instance.children.exists():
            raise DomainError("Account has postings or children; deactivate it instead.")
        instance.delete()

    @action(detail=False, methods=["get"])
    def tree(self, request):
        accounts = list(Account.objects.all().order_by("code"))
        by_parent = {}
        for a in accounts:
            by_parent.setdefault(a.parent_id, []).append(a)

        def build(parent_id):
            return [{**AccountSerializer(a, context={"view": self}).data, "children": build(a.id)} for a in by_parent.get(parent_id, [])]

        return Response(build(None))

    @action(detail=True, methods=["get"])
    def ledger(self, request, pk=None):
        from .reports import general_ledger

        return Response(general_ledger(account=pk, date_from=request.query_params.get("date_from"), date_to=request.query_params.get("date_to")))


def _own_partner(account):
    """
    ("supplier" | "customer", id) when this account is one supplier's (or one customer's) own account — a manual voucher
    on it is that partner's, and their ledger must show it. TDN's advances to Keune (BRV-00004/-00005, CPV-00059, 26-27 Nov
    2026) hit "Trade Payables Keune Pakistan" with no supplier named, so Keune's ledger read Rs 6.07M too high.

    The company's shared payables account is a supplier's only while that supplier alone uses it: with a second one on it
    the voucher form asks which (17 Dec 2026), or the second one's payments would go on the first one's bills.
    """
    from apps.partners.models import Customer

    pk = getattr(account, "pk", account)
    if not pk:
        return None
    for kind, owners in (("supplier", SupplierBills.suppliers_of(pk)), ("customer", Customer.objects.filter(account_id=pk))):
        ids = list(owners.values_list("id", flat=True)[:2])
        if len(ids) == 1:
            return kind, str(ids[0])
    return None


class JournalEntryViewSet(DocumentViewSet):
    serializer_class = JournalEntrySerializer
    perm_map = page_perms("journals", {
        "post": extra_perm("journals", "post"),
        "reverse": extra_perm("journals", "reverse"),
        "reset_to_draft": extra_perm("journals", "reverse"),
        "print": "accounting.view_journal",
        "pdf": "accounting.view_journal",
        "suppliers": "accounting.view_journal",
    })
    filterset_fields = ["status", "type", "voucher_type", "source_type", "period", "date"]
    search_fields = ["number", "memo", "source_number", "lines__description"]
    # the Excel / PDF of this list: the columns the screen shows, no ids
    export_fields = ["number", "date", "voucher_code", "type", "source_type", "source_number", "memo", "status", "total_debit", "total_credit",
                     "posted_by_name", "posted_at", "reversed_by_number", "created_by_name"]
    export_labels = {"voucher_code": "Voucher", "source_type": "Source", "source_number": "Source No.", "posted_by_name": "Posted By",
                     "reversed_by_number": "Reversed By", "created_by_name": "Created By"}
    ordering_fields = ["date", "number", "created_at", "total_debit"]
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]

    def get_queryset(self):
        qs = JournalEntry.objects.select_related("posted_by", "created_by", "reversed_by_entry").prefetch_related("lines__account", "lines__cost_centre")
        p = self.request.query_params
        if p.get("date_from"):
            qs = qs.filter(date__gte=p["date_from"])
        if p.get("date_to"):
            qs = qs.filter(date__lte=p["date_to"])
        if p.get("account"):
            qs = qs.filter(lines__account_id=p["account"])
        return qs.distinct()

    def perform_create(self, serializer):
        PlanLimitService.require_feature(self.request.tenant, "advanced_accounting")   # manual journals are advanced accounting
        d = serializer.validated_data
        lines = d.pop("lines")
        vt = str(self.request.data.get("voucher_type") or d.get("voucher_type") or "jv").lower()
        if vt not in dict(JournalEntry.VOUCHER_TYPES):
            raise DomainError(f"Unknown voucher type {vt!r}.")
        post = bool(self.request.data.get("post")) and self.request.membership.has_perm("accounting.post_journal")
        if post:
            # the suppliers it pays, before its number (see SupplierBills.lock)
            for sid in sorted({w[1] for w in (self._partner_of(l) for l in lines) if w is not None and w[0] == "supplier"}):
                SupplierBills.lock(sid)
        # each voucher family numbers its own series (CPV-00001 …); plain JV shares the journal series
        entry = JournalEntry.objects.create(number=next_number("journal" if vt == "jv" else f"journal_{vt}"), date=d.get("date", timezone.localdate()), type="manual", voucher_type=vt, memo=d.get("memo", ""), notes=d.get("notes", ""), status="draft")
        self._write_lines(entry, lines)
        serializer.instance = entry
        AuditService.log("journal.created", entry, request=self.request)
        if post:
            self._post(entry)

    def _post(self, entry):
        """Posted once the person has seen what there is to look at: the supplier just paid, not enough money … (17 Dec 2026)."""
        PaymentChecks.voucher(entry, confirmed=bool(self.request.data.get("confirm_checks")))
        return PostingService.post_draft(entry)

    @staticmethod
    def _partner_of(line):
        """(kind, id) of a voucher line: the partner typed on it, else whoever its account belongs to."""
        if line.get("partner_type") or line.get("partner_id"):
            return line.get("partner_type") or "", str(line.get("partner_id") or "")
        return _own_partner(line.get("account"))

    def _write_lines(self, entry, lines):
        from .models import ChequeLeaf

        # a draft's cheques are released first and re-claimed from the new lines, so a removed cheque
        # goes back to Available (the guide's §7.5 behaviour)
        held = set(entry.lines.exclude(cheque_leaf=None).values_list("cheque_leaf_id", flat=True))
        if held:
            ChequeLeaf.objects.filter(pk__in=held, status="issued", payment=None).update(status="available")
        entry.lines.all().delete()
        d = c = Decimal("0")
        seen_leaves = set()
        for i, l in enumerate(lines):
            leaf = l.get("cheque_leaf")
            if leaf is not None:
                leaf = ChequeLeaf.objects.select_for_update().get(pk=leaf.pk if hasattr(leaf, "pk") else leaf)
                account = l.get("account")
                if leaf.book.bank_account.account_id != (account.pk if hasattr(account, "pk") else account):
                    raise DomainError(f"Cheque {leaf.number} belongs to {leaf.book.bank_account.name}, not this account.")
                if leaf.pk in seen_leaves:
                    raise DomainError(f"Cheque {leaf.number} is on two lines.")
                if leaf.status != "available" and leaf.pk not in held:
                    raise DomainError(f"Cheque {leaf.number} is no longer available — pick another.")
                seen_leaves.add(leaf.pk)
                leaf.status = "issued"
                leaf.save(update_fields=["status"])
                l = {**l, "cheque_leaf": leaf}
            who = self._partner_of(l)
            if who is not None:
                l = {**l, "partner_type": who[0], "partner_id": who[1]}
            JournalLine.objects.create(entry=entry, sequence=i, **{k: v for k, v in l.items() if k != "sequence"})
            d += l.get("debit", 0) or 0
            c += l.get("credit", 0) or 0
        entry.total_debit, entry.total_credit = d, c
        entry.save(update_fields=["total_debit", "total_credit"])

    def perform_update(self, serializer):
        entry = serializer.instance
        if entry.status != "draft":
            raise DomainError("Posted journals cannot be edited; reverse them instead.")
        if entry.source_type:
            raise DomainError(f"This entry belongs to {entry.source_type} {entry.source_number or ''} — edit that document instead.".replace("  ", " "), code="document_entry")
        lines = serializer.validated_data.pop("lines", None)
        # a new voucher type moves the journal into that type's own numbering series (owner, 30 Oct 2026: "when edit
        # also give option to edit voucher type … update all records") — lines, ledgers, payments and cheques point
        # at the entry itself, so they follow; only the number changes
        old_vt, old_no = entry.voucher_type or "jv", entry.number
        vt = str(serializer.validated_data.get("voucher_type") or old_vt).lower()
        if vt not in dict(JournalEntry.VOUCHER_TYPES):
            raise DomainError(f"Unknown voucher type {vt!r}.")
        super().perform_update(serializer)
        if vt != old_vt:
            entry.voucher_type = vt
            entry.number = next_number("journal" if vt == "jv" else f"journal_{vt}")
            entry.save(update_fields=["voucher_type", "number", "updated_at"])
            AuditService.log("journal.voucher_type_changed", entry, before={"voucher_type": old_vt, "number": old_no},
                             after={"voucher_type": vt, "number": entry.number}, request=self.request)
        if lines is not None:
            self._write_lines(entry, lines)
        # "Save & post" on a draft being edited saved it and left it a draft (17 Dec 2026)
        if self.request.data.get("post") and self.request.membership.has_perm("accounting.post_journal"):
            self._post(entry)

    def perform_destroy(self, instance):
        if instance.status != "draft":
            raise DomainError("Only draft journals can be deleted.")
        SupplierBills.voucher_gone(instance, f"voucher {instance.number} was deleted")
        from .models import ChequeLeaf

        held = set(instance.lines.exclude(cheque_leaf=None).values_list("cheque_leaf_id", flat=True))
        if held:
            ChequeLeaf.objects.filter(pk__in=held, status="issued", payment=None).update(status="available")
        super().perform_destroy(instance)

    @action(detail=True, methods=["post"])
    @require_perm("accounting.post_journal")
    def post(self, request, pk=None):
        return Response(JournalEntrySerializer(self._post(self.get_object())).data)

    @action(detail=False, methods=["get"])
    def suppliers(self, request):
        """The suppliers on a payables account: with more than one, the voucher line asks which it pays."""
        account = request.query_params.get("account")
        return Response([{"id": str(s.pk), "name": s.name} for s in SupplierBills.suppliers_of(account)] if account else [])

    @action(detail=True, methods=["post"], url_path="reset-to-draft")
    @require_perm("accounting.reverse_journal")
    def reset_to_draft(self, request, pk=None):
        """
        Take a posted MANUAL journal back to draft — the owner's "remove the last post, no extra entries"
        (21 Oct 2026). A draft entry has no effect on any balance or report (everything reads
        entry__status__in=GL_LIVE), so un-posting it IS the removal; nothing reversing is written. A journal a
        document posted (invoice, payment, claim…) refuses: those books follow their document, and the way
        back there is cancelling the document or reversing.
        """
        e = self.get_object()
        if e.status != "posted":
            raise DomainError("Only a posted journal can go back to draft.")
        if e.source_type:
            raise DomainError(f"This journal belongs to {e.source_type} {e.source_number or ''} — cancel or reverse that document instead.".strip())
        if getattr(e, "reversed_by_entry", None):
            raise DomainError("This journal was already reversed — the reversal is the record now.")
        # a closed month's books do not change: un-posting there rewrote a month already closed (13 Dec 2026)
        if PostingService.is_closed(e):
            raise DomainError(f"{e.number} is in a closed month. Reverse it instead — the reversal goes in an open month.", code="period_closed")
        from apps.core.audit import AuditService

        e.status = "draft"
        e.posted_by = None
        e.posted_at = None
        e.period = None
        e.save(update_fields=["status", "posted_by", "posted_at", "period", "updated_at"])
        AuditService.log("journal.reset_to_draft", e, after={"by": request.user.email or str(request.user.pk)})
        SupplierBills.voucher_held(e)
        return Response(JournalEntrySerializer(e).data)

    @action(detail=True, methods=["post"])
    @require_perm("accounting.reverse_journal")
    def reverse(self, request, pk=None):
        je = self.get_object()
        # a journal a document posted is undone with that document (cancel, delete, reopen), never on its own: reversing
        # only the journal left TDN-CN-00006 crediting its invoice and TDN-RCPT-00045 paying one, with nothing in the ledger
        # behind either (14 Nov 2026)
        if je.source_type and je.source_type != "JournalEntry":
            raise DomainError(f"{je.number} belongs to {je.source_number or je.source_type}. Cancel or correct {je.source_number or 'that document'} on its own page "
                              "— reversing only its journal leaves the document counting.", code="document_journal")
        root = SupplierBills.root(je)
        if root.source_type and je.lines.filter(partner_type="supplier").exists():
            # it took a payment or a bill off the supplier's books: reversed, the ledger has it back and the bills do not
            raise DomainError(f"{je.number} took {root.source_number or root.source_type} off the books. Enter that document again instead.", code="document_journal")
        rev = PostingService.reverse(je, request.data.get("date"), request.data.get("memo"))
        return Response(JournalEntrySerializer(rev).data, status=201)

    @action(detail=True, methods=["get"])
    def print(self, request, pk=None):
        from apps.core.documents import render_doc

        from .vouchers import signature_boxes, voucher_code, voucher_title

        e = self.get_object()
        lines = list(e.lines.select_related("account", "cheque_leaf"))
        code = voucher_code(e, lines)
        return render_doc(request, "accounting/voucher.html",
                          {"e": e, "lines": lines, "voucher_code": code, "voucher_title": voucher_title(code), "signatures": signature_boxes(code),
                           # the cheques the voucher is written on, as its Reference; the memo heads the voucher only when no
                           # line shows it in its Description column
                           "reference": ", ".join(f"Chq# {l.cheque_leaf.number}" for l in lines if l.cheque_leaf_id),
                           "memo_alone": bool(e.memo) and all(l.description for l in lines)},
                          e.number, title=voucher_title(code), ref=e.number)

    @action(detail=True, methods=["get"])
    def pdf(self, request, pk=None):
        # every other document answers /pdf; the voucher print is the same document
        return self.print(request, pk=pk)


class FiscalYearViewSet(TenantModelViewSet):
    serializer_class = FiscalYearSerializer
    perm_map = page_perms("periods", {"close": "accounting.change_period", "checks": "accounting.view_period"})
    pagination_class = None
    queryset = FiscalYear.objects.all()
    http_method_names = ["get", "post", "head", "options"]

    def list(self, request, *args, **kwargs):
        ensure_fiscal_year(request.tenant, timezone.localdate())
        return super().list(request, *args, **kwargs)

    @action(detail=True, methods=["post"])
    def close(self, request, pk=None):
        je = PostingService.close_fiscal_year(self.get_object())
        return Response({"closing_entry": je.number if je else None})


class PeriodViewSet(viewsets.ReadOnlyModelViewSet):
    permission_classes = [IsTenantUser]
    serializer_class = AccountingPeriodSerializer
    # checks was open to anyone in the company (7 Dec 2026)
    perm_map = page_perms("periods", {"close": "accounting.change_period", "reopen": "accounting.change_period", "checks": "accounting.view_period"})
    pagination_class = None
    filterset_fields = ["fiscal_year", "status"]

    def get_queryset(self):
        ensure_fiscal_year(self.request.tenant, timezone.localdate())
        return AccountingPeriod.objects.select_related("fiscal_year")

    @action(detail=True, methods=["get"])
    def checks(self, request, pk=None):
        return Response(PeriodService.checks(self.get_object()))

    @action(detail=True, methods=["post"])
    def close(self, request, pk=None):
        return Response(AccountingPeriodSerializer(PeriodService.close(self.get_object(), force=bool(request.data.get("force")))).data)

    @action(detail=True, methods=["post"])
    def reopen(self, request, pk=None):
        return Response(AccountingPeriodSerializer(PeriodService.reopen(self.get_object(), request.data.get("reason", ""))).data)


class CostCentreViewSet(TenantModelViewSet):
    serializer_class = CostCentreSerializer
    perm_map = page_perms("accounts")
    pagination_class = None
    queryset = CostCentre.objects.all()

    def perform_create(self, serializer):
        PlanLimitService.require_feature(self.request.tenant, "advanced_accounting")   # cost centres are advanced accounting
        super().perform_create(serializer)


class BankAccountViewSet(TenantModelViewSet):
    serializer_class = BankAccountSerializer
    perm_map = page_perms("bank_cash", {
        "import_statement": "accounting.add_reconciliation",
        "statement": "accounting.view_reconciliation",
        "reconciliation": "accounting.view_reconciliation",
        "match": "accounting.add_reconciliation",
    })
    pagination_class = None
    queryset = BankAccount.objects.select_related("account")

    def perform_create(self, serializer):
        if not serializer.validated_data.get("account"):
            group = Account.objects.filter(code="1-01-002").first()
            n = Account.objects.filter(parent=group).count() + 1
            acct = Account.objects.create(code=f"1-01-002-{n:04d}", name=serializer.validated_data["name"], level=4, parent=group, type="asset", subtype="bank", is_group=False, currency=self.request.tenant.base_currency)
            serializer.validated_data["account"] = acct
        amount, as_of = serializer.validated_data.pop("opening_balance", 0), serializer.validated_data.pop("opening_balance_date", None)
        with transaction.atomic():
            super().perform_create(serializer)
            if amount:
                BankOpeningBalance.set(serializer.instance, amount, as_of)

    def perform_update(self, serializer):
        data = serializer.validated_data
        touched = "opening_balance" in data or "opening_balance_date" in data
        ba = serializer.instance
        amount, as_of = data.pop("opening_balance", ba.opening_balance), data.pop("opening_balance_date", ba.opening_balance_date)
        with transaction.atomic():
            super().perform_update(serializer)
            if touched:
                BankOpeningBalance.set(serializer.instance, amount, as_of)

    @action(detail=True, methods=["post"], url_path="statement/import")
    def import_statement(self, request, pk=None):
        import csv
        import io

        ba = self.get_object()
        rows = request.data.get("rows")
        if rows is None and request.FILES.get("file"):
            text = request.FILES["file"].read().decode("utf-8-sig")
            reader = csv.DictReader(io.StringIO(text))
            rows = []
            for r in reader:
                amt = Decimal(str(r.get("amount") or 0) or 0)
                if not amt and (r.get("credit") or r.get("debit")):
                    amt = Decimal(str(r.get("credit") or 0) or 0) - Decimal(str(r.get("debit") or 0) or 0)
                rows.append({"date": r.get("date"), "description": r.get("description", ""), "reference": r.get("reference", ""), "amount": amt})
        created = ReconciliationService.import_statement(ba, rows or [])
        matched = ReconciliationService.auto_match(ba)
        return Response({"imported": len(created), "auto_matched": matched})

    @action(detail=True, methods=["get"])
    def statement(self, request, pk=None):
        qs = BankStatementLine.objects.filter(bank_account_id=pk)
        if request.query_params.get("unreconciled") == "1":
            qs = qs.filter(reconciled=False)
        return Response(BankStatementLineSerializer(qs[:1000], many=True).data)

    @action(detail=True, methods=["get"])
    def reconciliation(self, request, pk=None):
        as_of = request.query_params.get("as_of") or timezone.localdate()
        ba = self.get_object()
        return Response({**ReconciliationService.report(ba, as_of), "unmatched_gl_lines": [{"id": str(l.id), "date": l.entry.date, "journal": l.entry.number, "description": l.description or l.entry.memo, "debit": str(l.debit), "credit": str(l.credit)} for l in JournalLine.objects.filter(account=ba.account, entry__status__in=GL_LIVE).exclude(id__in=BankStatementLine.objects.filter(matched_line__isnull=False).values_list("matched_line_id", flat=True)).select_related("entry")[:500]]})

    @action(detail=True, methods=["post"], url_path=r"statement/(?P<line_id>[^/.]+)/match")
    def match(self, request, pk=None, line_id=None):
        sl = BankStatementLine.objects.get(pk=line_id, bank_account_id=pk)
        jl = JournalLine.objects.filter(pk=request.data.get("journal_line")).first()
        sl.matched_line = jl
        sl.reconciled = jl is not None
        sl.reconciled_at = timezone.now() if jl else None
        sl.save()
        return Response(BankStatementLineSerializer(sl).data)


class CashAccountViewSet(TenantModelViewSet):
    serializer_class = CashAccountSerializer
    perm_map = page_perms("bank_cash", {"create": extra_perm("bank_cash", "petty_cash"), "update": extra_perm("bank_cash", "petty_cash"), "partial_update": extra_perm("bank_cash", "petty_cash"), "destroy": extra_perm("bank_cash", "petty_cash")})
    pagination_class = None
    queryset = CashAccount.objects.select_related("account", "custodian")

    def perform_create(self, serializer):
        if not serializer.validated_data.get("account"):
            group = Account.objects.filter(code="1-01-001").first()
            n = Account.objects.filter(parent=group).count() + 1
            acct = Account.objects.create(code=f"1-01-001-{n:04d}", name=serializer.validated_data["name"], level=4, parent=group, type="asset", subtype="cash", is_group=False, currency=self.request.tenant.base_currency)
            serializer.validated_data["account"] = acct
        super().perform_create(serializer)


class PaymentViewSet(DocumentViewSet):
    """Receipts (direction=in) and payments (direction=out) for customers, suppliers, reps, other."""

    serializer_class = PaymentSerializer
    perm_map = page_perms("payments", {
        "cancel": "accounting.delete_payment",
        "allocate": "accounting.change_payment",
        "cheque": "accounting.change_cheque",
        "cheques": "accounting.view_cheque",
        "open_documents": "accounting.view_payment",
        "money_accounts": "accounting.view_payment",
        "legs": "accounting.view_payment",
        "print": "accounting.view_payment",
        "edit": extra_perm("payments", "edit_receipt"),   # the owner has every switch; checked again in the action
    }, also={"create": [extra_perm("payments", "receive"), extra_perm("payments", "pay")]})
    filterset_fields = ["direction", "partner_type", "partner_id", "method", "status", "cheque_status", "bank_account", "cash_account", "collected_by", "trip", "journal"]
    search_fields = ["number", "partner_name", "reference", "cheque_no", "notes"]
    ordering_fields = ["date", "amount", "number", "created_at"]
    http_method_names = ["get", "post", "patch", "head", "options"]
    queryset = Payment.objects.select_related("bank_account", "cash_account", "collected_by", "journal", "paid_to").prefetch_related("allocations")

    def get_queryset(self):
        qs = super().get_queryset()
        p = self.request.query_params
        if p.get("date_from"):
            qs = qs.filter(date__gte=p["date_from"])
        if p.get("date_to"):
            qs = qs.filter(date__lte=p["date_to"])
        return qs

    def perform_create(self, serializer):
        d = dict(serializer.validated_data)
        m = self.request.membership
        # Add covers both directions; the "Receive money" / "Pay out" extras let a role do only one of them
        if not m.has_perm("accounting.add_payment"):
            needed = extra_perm("payments", "receive") if d["direction"] == "in" else extra_perm("payments", "pay")
            if not m.has_perm(needed):
                raise DomainError("You cannot receive payments." if d["direction"] == "in" else "You cannot make payments.", code="forbidden", status_code=403)
        # paid to our supplier for us (owner, 29 Dec 2026): no money came in, so no cash or bank account; its own switch
        paid_to = d.pop("paid_to", None)
        if paid_to is not None:
            if not (m.is_owner or m.has_perm(extra_perm("payments", "paid_to_supplier"))):
                raise DomainError("You cannot record money paid to a supplier.", code="forbidden", status_code=403)
            if d["direction"] != "in" or d["partner_type"] != "customer":
                raise DomainError("Only money a customer paid to a supplier for us is recorded this way.", code="paid_to_supplier")
            d["cash_account"] = d["bank_account"] = None
            d["method"] = "to_supplier"
        # never Cash in Hand by itself: the person recording it says where the money went (owner, 6 Dec 2026: "do not do
        # auto cash in hand. always ask when receive payment")
        elif not d.get("cash_account") and not d.get("bank_account"):
            raise DomainError("Pick where the money went — a cash or bank account." if d["direction"] == "in" else "Pick where the money came from — a cash or bank account.", code="money_account")
        # "Other" on a supplier's own account would move its ledger and leave its bills open (17 Dec 2026)
        if d["partner_type"] == "other" and d.get("other_account") and SupplierBills.suppliers_of(d["other_account"].pk).exists():
            raise DomainError(f"{d['other_account'].name} is a supplier's account. Pick Partner Type Supplier, so it goes on that supplier's bills.", code="supplier_account")
        allocations = [{"document_type": a["document_type"], "document_id": a["document_id"], "amount": a["amount"], "settlement": a.get("settlement") or 0} for a in d.pop("allocations", [])]
        claim_deductions = self.request.data.get("claim_deductions") or []
        if claim_deductions and not (m.has_perm("sales.settle_company_claim") or m.is_owner):
            raise DomainError("You cannot settle company discount claims.", code="forbidden", status_code=403)
        if d["direction"] == "out":
            # the supplier just paid, or more than the bank or cash holds: asked once, recorded when the person goes ahead
            PaymentChecks.payment(partner_type=d["partner_type"], partner_id=d.get("partner_id", ""), amount=(d["amount"] or 0) - (d.get("withholding_amount") or 0), on_date=d.get("date") or timezone.localdate(),
                                  account=(d.get("bank_account") or d.get("cash_account")).account, confirmed=bool(self.request.data.get("confirm_checks")))
        serializer.instance = PaymentService.record(
            direction=d["direction"], partner_type=d["partner_type"], partner_id=d.get("partner_id", ""), amount=d["amount"], method=d.get("method", "cash"), date_=d.get("date"),
            bank_account=d.get("bank_account"), cash_account=d.get("cash_account"), allocations=allocations or None, cheque_no=d.get("cheque_no", ""), cheque_date=d.get("cheque_date"), cheque_bank=d.get("cheque_bank", ""),
            reference=d.get("reference", ""), notes=d.get("notes", ""), withholding_tax=d.get("withholding_tax"), withholding_amount=d.get("withholding_amount", 0), trip=d.get("trip"), delivery_note=d.get("delivery_note"), collected_by=d.get("collected_by"),
            claim_deductions=claim_deductions or None, other_account=d.get("other_account"), paid_to=paid_to,
            settle_over_limit=bool(m.is_owner or m.has_perm("cash.settlement_over_limit")),
            advance=bool(self.request.data.get("advance")),
            # the screen shows which bills it goes on, and says so when it is on none: then it is not put on the oldest
            auto_allocate=self.request.data.get("auto_allocate") is not False,
        )

    def perform_update(self, serializer):
        raise DomainError("Payments are immutable; cancel and re-enter.")

    @action(detail=True, methods=["post"])
    def edit(self, request, pk=None):
        """Edit a posted receipt — the owner, or a role given "Edit a receipt" (owner, 6 Dec 2026)."""
        m = request.membership
        if not (m.is_owner or m.has_perm("cash.edit_receipt")):
            raise DomainError("Only the owner, or a role given Edit a receipt, can edit a receipt.", code="forbidden", status_code=403)
        d = request.data
        allocations = [{"document_type": a.get("document_type"), "document_id": a.get("document_id"), "amount": a.get("amount") or 0, "settlement": a.get("settlement") or 0}
                       for a in (d.get("allocations") or [])]
        pay = PaymentService.edit(
            self.get_object(), amount=d.get("amount") or 0, date_=d.get("date") or None, money_account=d.get("money_account") or None, method=d.get("method") or None,
            reference=d.get("reference"), notes=d.get("notes"), withholding_amount=d.get("withholding_amount"), allocations=allocations,
            settle_over_limit=bool(m.is_owner or m.has_perm("cash.settlement_over_limit")), actor=request.user)
        return Response(PaymentSerializer(Payment.objects.get(pk=pay.pk)).data)

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        return Response(PaymentSerializer(PaymentService.cancel(self.get_object(), request.data.get("reason", ""))).data)

    @action(detail=True, methods=["post"])
    def allocate(self, request, pk=None):
        return Response(PaymentSerializer(PaymentService.allocate(self.get_object(), request.data.get("allocations", []))).data)

    @action(detail=True, methods=["post"], url_path=r"cheque/(?P<event>deposited|cleared|bounced)")
    def cheque(self, request, pk=None, event=None):
        ba = BankAccount.objects.filter(pk=request.data.get("bank_account")).first() if request.data.get("bank_account") else None
        return Response(PaymentSerializer(PaymentService.cheque_event(self.get_object(), event, ba, Decimal(str(request.data.get("charges", 0) or 0)))).data)

    @action(detail=False, methods=["get"])
    def cheques(self, request):
        qs = self.get_queryset().filter(method="cheque").exclude(status="cancelled")
        if request.query_params.get("cheque_status"):
            qs = qs.filter(cheque_status=request.query_params["cheque_status"])
        return Response(PaymentSerializer(qs[:500], many=True).data)

    @action(detail=False, methods=["get"], url_path="open-documents")
    def open_documents(self, request):
        pt, pid = request.query_params.get("partner_type"), request.query_params.get("partner_id")
        direction = request.query_params.get("direction")
        docs = PaymentService._open_documents(pt, pid) if not direction or PaymentService.settles(direction, pt) else []
        if request.query_params.get("payment"):
            # editing a receipt: its own invoices are open again by what it paid them, even one it paid off
            pay = Payment.objects.filter(pk=request.query_params["payment"], status="posted").prefetch_related("allocations").first()
            back = {a.document_id: a.amount + (a.settlement or 0) for a in pay.allocations.all()} if pay else {}
            seen = {str(d.pk) for d, _b, _t in docs}
            docs = [(d, b + back.get(str(d.pk), 0), t) for d, b, t in docs]
            for a in (pay.allocations.all() if pay else []):
                if a.document_id not in seen:
                    seen.add(a.document_id)
                    d = PaymentService._load(a.document_type, a.document_id)
                    docs.append((d, d.total - d.paid_amount + back[a.document_id], a.document_type))
            docs.sort(key=lambda x: (getattr(x[0], "date", None) or getattr(x[0], "bill_date", None), x[0].number))
        from apps.sales.advance_tax import tax_on_bill

        def tax_left(d, t):   # a customer may pay a bill's advance income tax to FBR himself (owner, 26 Dec 2026)
            if t != "sales_invoice" or not getattr(d, "advance_tax_total", 0) or getattr(d, "advance_tax_by_customer", 0):
                return "0"
            return str(tax_on_bill(d))
        return Response([{"document_type": t, "document_id": str(d.pk), "number": d.number, "date": getattr(d, "date", None) or getattr(d, "bill_date", None), "due_date": d.due_date, "total": str(d.total), "paid": str(d.paid_amount), "balance": str(b),
                          "advance_tax_left": tax_left(d, t)} for d, b, t in docs])

    @action(detail=False, methods=["get"], url_path="money-accounts")
    def money_accounts(self, request):
        """Every place money can sit, in one searchable list: the payment form's debit (in) / credit (out) leg."""
        needle = (request.query_params.get("search") or "").lower()
        rows = []
        for c in CashAccount.objects.filter(is_active=True).select_related("account"):
            rows.append({"id": f"cash:{c.pk}", "label": c.name, "sub": f"Cash · {c.account.code if c.account_id else ''}", "kind": "cash"})
        for b in BankAccount.objects.filter(is_active=True).select_related("account"):
            rows.append({"id": f"bank:{b.pk}", "label": b.name, "sub": f"Bank · {b.account.code if b.account_id else ''} {b.account_no or ''}".strip(), "kind": "bank"})
        # a customer paid our supplier straight for us (owner, 29 Dec 2026): receipts only, for those with the switch
        m = request.membership
        if request.query_params.get("direction") == "in" and m and (m.is_owner or m.has_perm(extra_perm("payments", "paid_to_supplier"))):
            from apps.partners.models import Supplier

            for sup in Supplier.objects.filter(is_active=True).select_related("account"):
                rows.append({"id": f"supplier:{sup.pk}", "label": f"Paid To {sup.name}", "sub": f"Supplier · {sup.account.code if sup.account_id else ''}".strip(), "kind": "supplier"})
        if needle:
            rows = [r for r in rows if needle in r["label"].lower() or needle in r["sub"].lower()]
        return Response(rows)

    @action(detail=False, methods=["get"])
    def legs(self, request):
        """What the partner side of this payment will hit — shown on the form so both Dr and Cr are visible
        before saving, resolved by the same code that posts the journal."""
        from apps.partners.models import Supplier

        p = request.query_params
        other = None
        if p.get("other_account"):
            other = Account.objects.filter(pk=p["other_account"]).first()
        acct = PostingService.resolve_partner_account(p.get("direction", "in"), p.get("partner_type", "customer"), p.get("partner_id") or None, other)
        locked = p.get("partner_type", "customer") != "other"
        supplier = Supplier.objects.filter(pk=p["partner_id"]).first() if p.get("direction") == "out" and p.get("partner_type") == "supplier" and p.get("partner_id") else None
        m = request.membership
        return Response({"account": f"{acct.code} {acct.name}", "account_id": str(acct.id), "locked": locked,
                         "why": "allocating to invoices/bills must move this control account, or the ledger and the document balances drift apart" if locked else "your choice of head",
                         # how much a receipt may let go to close an invoice, and whether this user may let more go (owner, 27 Nov 2026)
                         "settlement_limit": str(request.tenant.setting("settlement_discount_limit") or 0) if getattr(request, "tenant", None) else "0",
                         "settle_over_limit": bool(m and (m.is_owner or m.has_perm("cash.settlement_over_limit"))),
                         # owed from before DMS: money on no bill pays that before it is an advance (17 Dec 2026)
                         "opening_left": str(SupplierBills.opening_left(supplier) if supplier is not None else 0)})

    @action(detail=True, methods=["get"])
    def print(self, request, pk=None):
        from django.http import HttpResponse
        from django.template.loader import render_to_string
        from weasyprint import HTML

        p = self.get_object()
        html = render_to_string("accounting/receipt.html", {"p": p, "tenant": request.tenant})
        resp = HttpResponse(HTML(string=html).write_pdf(), content_type="application/pdf")
        resp["Content-Disposition"] = f'inline; filename="{p.number}.pdf"'
        return resp


class ExpenseViewSet(DocumentViewSet):
    serializer_class = ExpenseSerializer
    perm_map = page_perms("expenses", {
        "submit": "accounting.add_expense",
        "approve": extra_perm("expenses", "approve"),
        "reject": extra_perm("expenses", "approve"),
        "pay": "accounting.change_expense",
    })
    filterset_fields = ["status", "category", "cost_centre", "is_recurring"]
    search_fields = ["number", "vendor", "notes"]
    ordering_fields = ["date", "amount", "created_at"]
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]
    queryset = Expense.objects.select_related("category", "cost_centre", "approved_by", "created_by", "journal")

    def perform_create(self, serializer):
        serializer.validated_data["number"] = next_number("expense")
        super().perform_create(serializer)
        if self.request.data.get("submit"):
            ExpenseService.submit(serializer.instance)

    def perform_update(self, serializer):
        if serializer.instance.status not in ("draft", "rejected"):
            raise DomainError("Only draft expenses can be edited.")
        serializer.instance.status = "draft"
        super().perform_update(serializer)

    @action(detail=True, methods=["post"])
    def submit(self, request, pk=None):
        return Response(ExpenseSerializer(ExpenseService.submit(self.get_object())).data)

    @action(detail=True, methods=["post"])
    @require_perm("cash.approve_expense")
    def approve(self, request, pk=None):
        return Response(ExpenseSerializer(ExpenseService.approve(self.get_object())).data)

    @action(detail=True, methods=["post"])
    @require_perm("cash.approve_expense")
    def reject(self, request, pk=None):
        return Response(ExpenseSerializer(ExpenseService.reject(self.get_object(), request.data.get("reason", ""))).data)

    @action(detail=True, methods=["post"])
    @require_perm("cash.make_payment")
    def pay(self, request, pk=None):
        ba = BankAccount.objects.filter(pk=request.data.get("bank_account")).first() if request.data.get("bank_account") else None
        ca = CashAccount.objects.filter(pk=request.data.get("cash_account")).first() if request.data.get("cash_account") else None
        return Response(ExpenseSerializer(ExpenseService.pay(self.get_object(), ba, ca)).data)


class OpeningBalanceViewSet(DocumentViewSet):
    serializer_class = OpeningBalanceBatchSerializer
    perm_map = page_perms("opening_balances", {"post": "accounting.add_opening_balance"})
    queryset = OpeningBalanceBatch.objects.all()
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]

    def perform_create(self, serializer):
        serializer.validated_data["number"] = next_number("opening_balance")
        super().perform_create(serializer)

    @action(detail=True, methods=["post"])
    @require_perm("accounting.post_journal")
    def post(self, request, pk=None):
        je = PostingService.post_opening_balances(self.get_object())
        return Response({"journal": je.number if je else None})


class PostingRuleViewSet(TenantModelViewSet):
    serializer_class = PostingRuleSerializer
    # no Add switch: a new rule needs Edit, not View (7 Dec 2026)
    perm_map = page_perms("settings_posting_rules", {"create": "settings.change_posting_rule"})
    pagination_class = None
    queryset = PostingRule.objects.select_related("account")
    http_method_names = ["get", "post", "patch", "head", "options"]


class AccountingDashboardView(APIView):
    permission_classes = [IsTenantUser]
    required_perm = "accounting.view_payment"  # the Accounting dashboard sits on the Payments page's View switch

    def get(self, request):
        from apps.purchasing.models import PurchaseBill
        from apps.sales.models import RepCollection, SalesInvoice, awaiting_q, past_due_q

        today = timezone.localdate()
        week = today + timezone.timedelta(days=7)
        cash = [{"name": c.name, "balance": str(ReportQueries.account_balance(c.account))} for c in CashAccount.objects.select_related("account")]
        bank = [{"name": b.name, "balance": str(ReportQueries.account_balance(b.account))} for b in BankAccount.objects.select_related("account")]
        # delivered bills only; the rest are Awaiting Delivery (owner, 30 Dec 2026)
        open_bills = SalesInvoice.objects.filter(status__in=["posted", "partially_paid", "overdue"])
        rec = open_bills.exclude(awaiting_q())
        pay = PurchaseBill.objects.filter(status__in=["posted", "partially_paid"])

        def bal(qs):
            a = qs.aggregate(t=Sum("total"), p=Sum("paid_amount"))
            return str((a["t"] or 0) - (a["p"] or 0))

        return Response({
            "cash": cash, "bank": bank,
            "receivables": {"total": bal(rec), "due_today": bal(rec.filter(due_date=today)), "due_week": bal(rec.filter(due_date__lte=week, due_date__gte=today)), "overdue": bal(rec.filter(past_due_q(today))), "awaiting": bal(open_bills.filter(awaiting_q()))},
            "payables": {"total": bal(pay), "due_today": bal(pay.filter(due_date=today)), "due_week": bal(pay.filter(due_date__lte=week, due_date__gte=today)), "overdue": bal(pay.filter(due_date__lt=today))},
            "cash_with_reps": str(RepCollection.objects.filter(status="held_by_rep").aggregate(s=Sum("amount"))["s"] or 0),
            "unreconciled_bank_lines": BankStatementLine.objects.filter(reconciled=False).count(),
            "pending_cheques": Payment.objects.filter(method="cheque", cheque_status__in=["pending", "deposited"], status="posted").count(),
            "pending_expenses": Expense.objects.filter(status="submitted").count(),
            "draft_journals": JournalEntry.objects.filter(status="draft").count(),
        })


class ChequeBookViewSet(TenantModelViewSet):
    """
    The cheque books the business writes from. Creating one lays out its leaves, so every cheque in it can be
    pointed at from the day the bank hands it over.
    """

    serializer_class = ChequeBookSerializer
    perm_map = page_perms("cheque_books", {"leaves": "accounting.view_cheque_book", "void": "accounting.change_cheque_book"})
    filterset_fields = ["bank_account", "status"]
    search_fields = ["prefix", "notes", "bank_account__name"]
    pagination_class = None
    queryset = ChequeBook.objects.select_related("bank_account").prefetch_related("leaves")

    def perform_create(self, serializer):
        d = serializer.validated_data
        serializer.instance = ChequeBookService.create(
            bank_account=d["bank_account"], first_no=d["first_no"], last_no=d["last_no"],
            prefix=d.get("prefix", ""), issued_on=d.get("issued_on"), notes=d.get("notes", ""),
        )

    def perform_destroy(self, instance):
        if instance.leaves.filter(status="issued").exists():
            raise DomainError("Cheques from this book have been written, so it is part of the record. Mark it cancelled instead.",
                              code="in_use", status_code=400)
        instance.delete()

    @action(detail=True, methods=["get"])
    def leaves(self, request, pk=None):
        qs = self.get_object().leaves.select_related("payment").order_by("serial")
        if request.query_params.get("status"):
            qs = qs.filter(status=request.query_params["status"])
        return Response(ChequeLeafSerializer(qs, many=True).data)

    @action(detail=True, methods=["post"], url_path="leaves/(?P<leaf_id>[^/.]+)/void")
    def void(self, request, pk=None, leaf_id=None):
        """Mark a leaf spoiled — torn, misprinted, or cancelled before it went out."""
        leaf = self.get_object().leaves.get(pk=leaf_id)
        return Response(ChequeLeafSerializer(ChequeBookService.void(leaf, request.data.get("reason", ""))).data)


class ChequeLeafViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Every cheque the business has, across its books — the register the bank asks about, and the picker the
    payment screen uses. `?available=1&bank_account=…` is the one a payment needs: nearest number first, so the
    first row is the one to write next.
    """

    permission_classes = [IsTenantUser]
    serializer_class = ChequeLeafSerializer
    perm_map = page_perms("cheque_books", {"export": "accounting.view_cheque_book"})
    filterset_fields = ["status", "book"]
    search_fields = ["number"]
    pagination_class = None

    @action(detail=False, methods=["get"])
    def export(self, request):
        """The register as a file — `?format=csv|xlsx`, through the same writers the reports use."""
        from django.http import HttpResponse

        from apps.reports.exporters import to_csv, to_xlsx

        rows = [{
            "Bank": l.book.bank_account.name,
            "Book": str(l.book),
            "Cheque": l.number,
            "Status": l.get_status_display(),
            "Payment": l.payment.number if l.payment_id else "",
            "Date": l.payment.date if l.payment_id else "",
            "Paid to": l.payment.partner_name if l.payment_id else "",
            "Amount": str(l.payment.amount) if l.payment_id else "",
            "Note": l.void_reason,
        } for l in self.filter_queryset(self.get_queryset())]
        result = {"columns": list(rows[0].keys()) if rows else ["Bank", "Book", "Cheque", "Status"], "rows": rows}
        fmt = request.query_params.get("format", "csv")
        if fmt == "xlsx":
            data, ct, ext = to_xlsx(result, "Cheque register"), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "xlsx"
        else:
            data, ct, ext = to_csv(result, "Cheque register"), "text/csv", "csv"
        resp = HttpResponse(data, content_type=ct)
        resp["Content-Disposition"] = f'attachment; filename="cheque-register.{ext}"'
        return resp

    def get_queryset(self):
        qs = ChequeLeaf.objects.select_related("book", "book__bank_account", "payment")
        p = self.request.query_params
        if p.get("bank_account"):
            qs = qs.filter(book__bank_account_id=p["bank_account"])
        if p.get("available") == "1":
            qs = qs.filter(status="available", book__status="active")
        return qs.order_by("book__first_no", "serial")
