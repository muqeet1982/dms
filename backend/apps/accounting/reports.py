"""Financial reports (§8.5). Each returns {columns, rows, totals, meta}."""
from collections import defaultdict
from decimal import Decimal

from django.db.models import Q, Sum
from django.utils import timezone

from .models import GL_LIVE, Account, JournalEntry, JournalLine
from apps.reports.exporters import phone_shape

Z = Decimal("0")


def _balances(date_from=None, date_to=None, cost_centre=None, closing=True):
    """{account_id: (debit_sum, credit_sum)} for posted lines in the window. `closing=False` leaves out the year-end
    closing entry, which empties income and expense into retained earnings: the income statement reports the year's
    trading, not its closing (7 Dec 2026)."""
    qs = JournalLine.objects.filter(entry__status__in=GL_LIVE)
    if not closing:
        qs = qs.exclude(entry__type="closing")
    if date_from:
        qs = qs.filter(entry__date__gte=date_from)
    if date_to:
        qs = qs.filter(entry__date__lte=date_to)
    if cost_centre:
        qs = qs.filter(cost_centre_id=cost_centre)
    out = {}
    for r in qs.values("account_id").annotate(d=Sum("debit"), c=Sum("credit")):
        out[r["account_id"]] = (r["d"] or Z, r["c"] or Z)
    return out


def _roll_up(accounts, leaf_values):
    """Sum leaf values up the tree; returns {account_id: value}."""
    by_id = {a.id: a for a in accounts}
    totals = defaultdict(Decimal)
    for aid, v in leaf_values.items():
        node = by_id.get(aid)
        while node is not None:
            totals[node.id] += v
            node = by_id.get(node.parent_id)
    return totals


def trial_balance(date_from=None, date_to=None, level=4, **_):
    accounts = list(Account.objects.all().order_by("code"))
    opening = _balances(None, date_from - timezone.timedelta(days=1)) if date_from else {}
    period = _balances(date_from, date_to)
    rows, td, tc = [], Z, Z
    leaf_open, leaf_d, leaf_c = {}, {}, {}
    for a in accounts:
        if a.is_group:
            continue
        od, oc = opening.get(a.id, (Z, Z))
        ob = od - oc + a.opening_balance
        d, c = period.get(a.id, (Z, Z))
        leaf_open[a.id], leaf_d[a.id], leaf_c[a.id] = ob, d, c
    ro, rd, rc = _roll_up(accounts, leaf_open), _roll_up(accounts, leaf_d), _roll_up(accounts, leaf_c)
    parents = {a.parent_id for a in accounts if a.parent_id}
    for a in accounts:
        if a.level > level:
            continue
        ob, d, c = ro.get(a.id, Z), rd.get(a.id, Z), rc.get(a.id, Z)
        closing = ob + d - c
        if not a.is_group and ob == 0 and d == 0 and c == 0:
            continue
        if a.is_group and ob == 0 and d == 0 and c == 0:
            continue
        rows.append({"account_id": str(a.id), "code": a.code, "name": a.name, "level": a.level, "is_group": a.is_group, "type": a.type, "opening_debit": str(max(ob, Z)), "opening_credit": str(max(-ob, Z)), "debit": str(d), "credit": str(c), "closing_debit": str(max(closing, Z)), "closing_credit": str(max(-closing, Z))})
        # the totals add the deepest row shown for each branch: an account with nothing under it, or a group at the
        # level asked for (it carries everything below). Leaves alone left out whatever sat below the level shown
        # and counted a parent and its sub-account twice when both were shown.
        if a.id not in parents or a.level == level:
            td += max(closing, Z)
            tc += max(-closing, Z)
        elif not a.is_group:  # a posting account whose sub-accounts show on their own rows: only its own amount
            own = leaf_open[a.id] + leaf_d[a.id] - leaf_c[a.id]
            td += max(own, Z)
            tc += max(-own, Z)
    return {"columns": ["code", "name", "opening_debit", "opening_credit", "debit", "credit", "closing_debit", "closing_credit"], "rows": rows, "totals": {"closing_debit": str(td), "closing_credit": str(tc), "balanced": td == tc}}


def general_ledger(account=None, date_from=None, date_to=None, partner_type=None, partner_id=None, **_):
    qs = JournalLine.objects.filter(entry__status__in=GL_LIVE).select_related("entry", "account", "cost_centre").order_by("entry__date", "entry__created_at", "sequence")
    opening = Z
    acct = Account.objects.filter(pk=account).first() if account else None
    if acct:
        qs = qs.filter(account=acct)
        opening = acct.opening_balance
    if partner_type and partner_id:
        qs = qs.filter(partner_type=partner_type, partner_id=partner_id)
    if date_from:
        agg = qs.filter(entry__date__lt=date_from).aggregate(d=Sum("debit"), c=Sum("credit"))
        opening += (agg["d"] or Z) - (agg["c"] or Z)
        qs = qs.filter(entry__date__gte=date_from)
    if date_to:
        qs = qs.filter(entry__date__lte=date_to)
    rows, bal = [], opening
    # every line: the ledger used to stop at 5,000 and its closing balance with it (TDN had 8,489 lines by 13 Dec 2026)
    lines = list(qs)
    # the voucher code per entry (CPV, BPV, JV …) — derived once per entry, as the owner's old ERP showed it
    from .vouchers import voucher_code

    by_entry = {}
    for l in lines:
        by_entry.setdefault(l.entry_id, []).append(l)
    # an account-filtered ledger hides the entry's other side, and the code depends on it (bank vs cash) —
    # so the undecided entries get their full line sets in one bulk query
    need = [eid for eid, ls in by_entry.items() if not ls[0].entry.voucher_type and ls[0].entry.type not in ("opening", "closing")]
    full = {}
    for l in JournalLine.objects.filter(entry_id__in=need).select_related("account"):
        full.setdefault(l.entry_id, []).append(l)
    codes = {eid: voucher_code(ls[0].entry, full.get(eid, ls)) for eid, ls in by_entry.items()}
    for l in lines:
        bal += l.debit - l.credit
        rows.append({"date": l.entry.date, "type": codes.get(l.entry_id, "JV"), "journal": l.entry.number, "journal_id": str(l.entry_id), "source": f"{l.entry.source_type} {l.entry.source_number}".strip(), "account": f"{l.account.code} {l.account.name}", "description": l.description or l.entry.memo, "partner": f"{l.partner_type}:{l.partner_id}" if l.partner_type else "", "cost_centre": l.cost_centre.name if l.cost_centre else "", "debit": str(l.debit), "credit": str(l.credit), "balance": str(bal)})
    return {"columns": ["date", "type", "journal", "source", "account", "description", "debit", "credit", "balance"], "rows": rows, "totals": {"opening": str(opening), "closing": str(bal)}}


def journal_register(date_from=None, date_to=None, type=None, status=None, **_):
    qs = JournalEntry.objects.all().prefetch_related("lines__account")
    if date_from:
        qs = qs.filter(date__gte=date_from)
    if date_to:
        qs = qs.filter(date__lte=date_to)
    if type:
        qs = qs.filter(type=type)
    if status:
        qs = qs.filter(status=status)
    rows = [{"id": str(e.id), "number": e.number, "date": e.date, "type": e.type, "status": e.status, "memo": e.memo, "source": f"{e.source_type} {e.source_number}".strip(), "debit": str(e.total_debit), "credit": str(e.total_credit)} for e in qs[:2000]]
    return {"columns": ["number", "date", "type", "status", "memo", "source", "debit", "credit"], "rows": rows, "totals": {}}


def day_book(date=None, **_):
    date = date or timezone.localdate()
    return general_ledger(date_from=date, date_to=date)


# the chart's heads the income statement is built on; any other expense head reads as a section of its own
_REVENUE_HEAD = "4-01"
_COST_OF_SALES_HEAD = "5-01"
_EXPENSE_SECTIONS = {
    "5-02": ("selling_distribution", "Selling and Distribution Expenses"),
    "5-03": ("administrative", "Administrative Expenses"),
    "5-04": ("financial", "Financial Expenses"),
}


# the taxes that sit INSIDE the T.P: GST and the FBR taxes beside it. Not the 236G/236H advance income tax, which is
# charged on top of the grand total, and not the sales tax a customer withholds (the output tax already holds all of it)
_SALES_TAX_ROLES = ("tax1_out", "tax2_out", "fed_out", "extra_tax_out", "further_tax_out")


def _sales_tax(date_from, date_to, cost_centre):
    """The sales tax the period's invoices charged, less what their credit notes took back.

    A tax invoice books the T.P less its tax as the sale and the tax as owed to FBR, while its cost is Keune's full
    price: so tax came off the sale and not off the cost, and every tax invoice read as a loss. The owner, 24 Dec 2026:
    "do not remove tax in income statement" — sales and gross profit keep this tax, and one line takes it off just
    above the net profit, which stays what the books say. Only what invoices and credit notes posted counts, with
    their reversals; a payment to FBR or a hand-made voucher on the tax account is not a sale."""
    from apps.catalog.models import TaxType

    from .models import PostingRule

    accounts = set(PostingRule.objects.filter(role__in=_SALES_TAX_ROLES).values_list("account_id", flat=True))
    accounts |= set(TaxType.objects.exclude(output_account=None).values_list("output_account_id", flat=True))
    sales = JournalEntry.objects.filter(source_type__in=("SalesInvoice", "CreditNote"))
    qs = JournalLine.objects.filter(entry__status__in=GL_LIVE, account_id__in=accounts).filter(
        Q(entry__in=sales) | Q(entry__in=sales.exclude(reversed_by_entry=None).values("reversed_by_entry")))
    if date_from:
        qs = qs.filter(entry__date__gte=date_from)
    if date_to:
        qs = qs.filter(entry__date__lte=date_to)
    if cost_centre:
        # the tax line carries no cost centre; the sale beside it in the same journal does
        qs = qs.filter(entry__in=JournalLine.objects.filter(cost_centre_id=cost_centre).values("entry_id"))
    r = qs.aggregate(d=Sum("debit"), c=Sum("credit"))
    return (r["c"] or Z) - (r["d"] or Z)


def _income_statement(date_from, date_to, cost_centre, closing=False):
    """
    One period's income statement as rows in reading order (owner, 5 Nov 2026): revenue less cost of sales is the gross
    profit; selling and distribution, then any other expenses, come off that; what is left is the net profit. The page,
    the report screen, the PDF and the spreadsheet all print these rows, so they read the same.

    An account belongs to the head it SITS UNDER in the chart, not the one its code looks like: TDN's Packing Material
    reads 5-01-007-0001 but sits under Selling & Distribution. Other income is not revenue, so it stays out of the gross
    profit and comes in just above the net profit, which is unchanged: all income less all expenses.

    Revenue holds the sales tax of the period's tax invoices and "Less: Sales Tax" takes it off before the net profit
    (owner, 24 Dec 2026; see _sales_tax).
    """
    bal = _balances(date_from, date_to, cost_centre, closing=closing)
    accounts = list(Account.objects.filter(type__in=["income", "expense"]).order_by("code"))
    by_id = {a.id: a for a in accounts}
    revenue, cost, other_income = [], [], []
    named_lines, other_lines = defaultdict(list), defaultdict(list)
    for a in accounts:
        if a.is_group:
            continue
        d, c = bal.get(a.id, (Z, Z))
        amount = c - d if a.type == "income" else d - c
        if not amount:
            continue
        head = a
        while head.parent_id in by_id and by_id[head.parent_id].parent_id:
            head = by_id[head.parent_id]
        if a.type == "income":
            (revenue if head.code == _REVENUE_HEAD else other_income).append((a, amount))
        elif head.code == _COST_OF_SALES_HEAD:
            cost.append((a, amount))
        elif head.code in _EXPENSE_SECTIONS:
            named_lines[head.code].append((a, amount))
        else:
            # a head the company added to its chart is a section of its own; an account under no head, Other Expenses
            other_lines[(head.code, head.name) if head.is_group else ("", "Other Expenses")].append((a, amount))

    rows = []

    def section(heading, title, lines, extra=()):
        total = sum((v for _a, v in lines), Z) + sum((v for _n, v in extra), Z)
        rows.append({"code": "", "name": f"{heading}{title}", "amount": "", "level": 1, "is_group": True, "kind": "heading"})
        rows.extend({"account_id": str(a.id), "code": a.code, "name": a.name, "amount": str(v), "level": 2, "is_group": False, "kind": "account", "type": a.type} for a, v in lines)
        rows.extend({"code": "", "name": n, "amount": str(v), "level": 2, "is_group": False, "kind": "account"} for n, v in extra)
        rows.append({"code": "", "name": f"Total {title}", "amount": str(total), "level": 1, "is_group": True, "kind": "subtotal"})
        return total

    def result(kind, profit, loss, value):
        rows.append({"code": "", "name": profit if value >= 0 else loss, "amount": str(abs(value)), "level": 1, "is_group": True, "kind": kind})

    sales_tax = _sales_tax(date_from, date_to, cost_centre)
    revenue_total = section("", "Revenue", revenue, [("Sales Tax", sales_tax)] if sales_tax else ())
    cost_total = section("Less: ", "Cost of Sales", cost)
    gross = revenue_total - cost_total
    result("profit", "Gross Profit", "Gross Loss", gross)

    # the selling and distribution section always shows, even at nothing; the others only when they hold something
    named = {key: section("Less: ", title, named_lines[code]) for code, (key, title) in _EXPENSE_SECTIONS.items() if code == "5-02" or named_lines[code]}
    other_expenses = sum((section("Less: ", title, other_lines[(code, title)]) for code, title in sorted(other_lines)), Z)
    other_income_total = section("Add: ", "Other Income", other_income) if other_income else Z

    if sales_tax:
        rows.append({"code": "", "name": "Less: Sales Tax", "amount": str(sales_tax), "level": 1, "is_group": True, "kind": "subtotal"})

    expense_total = sum(named.values(), Z) + other_expenses
    net = gross - expense_total + other_income_total - sales_tax
    result("net", "Net Profit", "Net Loss", net)
    totals = {
        "revenue": str(revenue_total), "cost_of_sales": str(cost_total), "gross_profit": str(gross),
        **{key: str(named.get(key, Z)) for key, _title in _EXPENSE_SECTIONS.values()},
        "other_expenses": str(other_expenses), "other_income": str(other_income_total), "sales_tax": str(sales_tax),
        "income": str(revenue_total + other_income_total), "expenses": str(cost_total + expense_total + sales_tax), "net_profit": str(net),
    }
    return rows, totals


def profit_and_loss(date_from=None, date_to=None, cost_centre=None, compare_from=None, compare_to=None, **_):
    rows, totals = _income_statement(date_from, date_to, cost_centre)
    # the rows already carry every total, in its place: the exports print them there and not again underneath
    out = {"columns": ["code", "name", "amount"], "rows": rows, "totals": totals, "totals_in_rows": True}
    if compare_from and compare_to:
        crows, ctotals = _income_statement(compare_from, compare_to, cost_centre)
        out["compare"] = {"rows": crows, "totals": ctotals}
    return out


def balance_sheet(as_of=None, **_):
    as_of = as_of or timezone.localdate()
    bal = _balances(None, as_of)
    accounts = list(Account.objects.all().order_by("code"))
    leaf = {}
    for a in accounts:
        if a.is_group:
            continue
        d, c = bal.get(a.id, (Z, Z))
        net = d - c + a.opening_balance
        leaf[a.id] = net if a.type in ("asset",) else -net  # liabilities/equity credit-positive
    # current-year profit = income − expense to date not yet closed: a closed year's closing entry has moved its profit
    # into retained earnings, so it counts here (the income statement itself leaves it out)
    net_profit = Decimal(_income_statement(None, as_of, None, closing=True)[1]["net_profit"])
    rolled = _roll_up(accounts, {k: v for k, v in leaf.items() if Account.objects.get(pk=k).type in ("asset", "liability", "equity")})
    rows = [{"account_id": str(a.id), "code": a.code, "name": a.name, "level": a.level, "is_group": a.is_group, "type": a.type, "amount": str(rolled.get(a.id, Z))} for a in accounts if a.type in ("asset", "liability", "equity") and (rolled.get(a.id, Z) != 0 or a.level <= 2)]
    assets = sum((v for k, v in leaf.items() if Account.objects.get(pk=k).type == "asset"), Z)
    liabilities = sum((v for k, v in leaf.items() if Account.objects.get(pk=k).type == "liability"), Z)
    equity = sum((v for k, v in leaf.items() if Account.objects.get(pk=k).type == "equity"), Z)
    rows.append({"account_id": "", "code": "", "name": "Current year profit (unclosed)", "level": 4, "is_group": False, "type": "equity", "amount": str(net_profit)})
    return {"columns": ["code", "name", "amount"], "rows": rows, "totals": {"assets": str(assets), "liabilities": str(liabilities), "equity": str(equity + net_profit), "liabilities_and_equity": str(liabilities + equity + net_profit), "balanced": abs(assets - (liabilities + equity + net_profit)) < Decimal("0.01")}}


def cash_flow(date_from=None, date_to=None, **_):
    """Indirect method (simplified): net profit ± working-capital changes + investing/financing from GL."""
    pl = profit_and_loss(date_from, date_to)
    net = Decimal(pl["totals"]["net_profit"])

    def delta(prefixes):
        accts = Account.objects.filter(is_group=False).filter(code__regex="^(" + "|".join(prefixes) + ")")
        total = Z
        for a in accts:
            d, c = _balances(date_from, date_to).get(a.id, (Z, Z))
            total += d - c
        return total

    ar = delta(["1-01-003"])
    inv = delta(["1-01-004"])
    adv = delta(["1-01-005"])
    ap = delta(["2-01-001", "2-01-002", "2-01-003"])
    fixed = delta(["1-02"])
    loans = delta(["2-02"])
    equity = delta(["3-01-001-0001", "3-01-001-0002"])
    operating = net - ar - inv - adv - ap
    investing = -fixed
    financing = -loans - equity
    cash_accounts = Account.objects.filter(is_group=False, code__startswith="1-01-00").filter(code__regex="^1-01-00[12]")
    cash_open = sum((__import__("apps.accounting.services", fromlist=["ReportQueries"]).ReportQueries.account_balance(a, date_from - timezone.timedelta(days=1)) if date_from else Z for a in cash_accounts), Z)
    cash_close = sum((__import__("apps.accounting.services", fromlist=["ReportQueries"]).ReportQueries.account_balance(a, date_to) for a in cash_accounts), Z)
    rows = [
        {"section": "Operating", "item": "Net profit", "amount": str(net)}, {"section": "Operating", "item": "(Increase)/decrease in receivables", "amount": str(-ar)},
        {"section": "Operating", "item": "(Increase)/decrease in inventory", "amount": str(-inv)}, {"section": "Operating", "item": "(Increase)/decrease in advances", "amount": str(-adv)},
        {"section": "Operating", "item": "Increase/(decrease) in payables & taxes", "amount": str(-ap)}, {"section": "Operating", "item": "Net cash from operating activities", "amount": str(operating)},
        {"section": "Investing", "item": "Fixed asset purchases", "amount": str(investing)}, {"section": "Financing", "item": "Loans / capital / drawings", "amount": str(financing)},
        {"section": "Summary", "item": "Net change in cash", "amount": str(operating + investing + financing)}, {"section": "Summary", "item": "Opening cash & bank", "amount": str(cash_open)}, {"section": "Summary", "item": "Closing cash & bank (per GL)", "amount": str(cash_close)},
    ]
    return {"columns": ["section", "item", "amount"], "rows": rows, "totals": {"operating": str(operating), "investing": str(investing), "financing": str(financing)}}


def cash_bank_book(account=None, date_from=None, date_to=None, **_):
    if account:
        return general_ledger(account=account, date_from=date_from, date_to=date_to)
    from .models import BankAccount, CashAccount

    rows = []
    for ca in CashAccount.objects.select_related("account"):
        r = general_ledger(account=ca.account_id, date_from=date_from, date_to=date_to)
        rows.append({"kind": "cash", "name": ca.name, "account_id": str(ca.account_id), "opening": r["totals"]["opening"], "closing": r["totals"]["closing"]})
    for ba in BankAccount.objects.select_related("account"):
        r = general_ledger(account=ba.account_id, date_from=date_from, date_to=date_to)
        rows.append({"kind": "bank", "name": ba.name, "account_id": str(ba.account_id), "opening": r["totals"]["opening"], "closing": r["totals"]["closing"]})
    return {"columns": ["kind", "name", "opening", "closing"], "rows": rows, "totals": {}}


def tax_summary(date_from=None, date_to=None, **_):
    from apps.catalog.models import TaxType

    rows = []
    for tt in TaxType.objects.all():
        qs = JournalLine.objects.filter(entry__status__in=GL_LIVE, tax_type=tt)
        if date_from:
            qs = qs.filter(entry__date__gte=date_from)
        if date_to:
            qs = qs.filter(entry__date__lte=date_to)
        out_acct = tt.output_account_id
        in_acct = tt.input_account_id
        output = qs.filter(account__type="liability").aggregate(c=Sum("credit"), d=Sum("debit"))
        inp = qs.filter(account__type="asset").aggregate(c=Sum("credit"), d=Sum("debit"))
        o = (output["c"] or Z) - (output["d"] or Z)
        i = (inp["d"] or Z) - (inp["c"] or Z)
        rows.append({"tax_type_id": str(tt.id), "code": tt.code, "name": tt.name, "kind": tt.kind, "output_tax": str(o), "input_tax": str(i), "net_payable": str(o - i)})
    # advance income tax 236G/236H collected on invoices (owner, 31 Oct 2026): its own account, no tax type
    from .models import PostingRule

    rule = PostingRule.objects.filter(role="advance_tax_out", document_type="*").select_related("account").first()
    if rule is not None:
        # what the period's bills, returns and the customers' own payments leave us to pay FBR: the Advance income tax
        # register's We Pay FBR; payments to FBR are not tax collected (owner, 26 Dec 2026: same figure, every report)
        from apps.sales.advance_tax import books

        o = books(date_from, date_to)["collected"]
        if o or JournalLine.objects.filter(entry__status__in=GL_LIVE, account=rule.account).exists():
            rows.append({"tax_type_id": "", "code": rule.account.code, "name": rule.account.name, "kind": "income_tax",
                         "output_tax": str(o), "input_tax": "0", "net_payable": str(o)})
    return {"columns": ["code", "name", "kind", "output_tax", "input_tax", "net_payable"], "rows": rows, "totals": {"net_payable": str(sum((Decimal(r["net_payable"]) for r in rows), Z))}}


def cash_with_reps(as_of=None, **_):
    from apps.partners.models import SupplierRep
    from apps.sales.models import RepCollection

    as_of = as_of or timezone.localdate()
    rows = []
    from apps.reports import scope

    for rep in SupplierRep.objects.select_related("supplier").filter(**({"pk__in": scope.current()["reps"]} if scope.current()["reps"] else {})):
        held = RepCollection.objects.filter(rep=rep, status="held_by_rep", date__lte=as_of)
        total = held.aggregate(s=Sum("amount"))["s"] or Z
        oldest = held.order_by("date").values_list("date", flat=True).first()
        if total == 0 and not held.exists():
            continue
        rows.append({"rep_id": str(rep.id), "rep": rep.name, "supplier": rep.supplier.name, "collections": held.count(), "amount_held": str(total), "oldest": oldest, "days_outstanding": (as_of - oldest).days if oldest else 0})
    return {"columns": ["rep", "supplier", "collections", "amount_held", "oldest", "days_outstanding"], "rows": rows, "totals": {"amount_held": str(sum((Decimal(r["amount_held"]) for r in rows), Z))}}


AGE_KEYS = ("current", "1-30", "31-60", "61-90", "90+", "total")


def _age_key(days):
    return "current" if days <= 0 else "1-30" if days <= 30 else "31-60" if days <= 60 else "61-90" if days <= 90 else "90+"


def _books_on(as_of, partner_type, accounts, partner=None):
    """{partner_id: (balance, first day)} on the control accounts at the end of `as_of`, from the ledger."""
    from django.db.models import Min

    qs = JournalLine.objects.filter(entry__status__in=GL_LIVE, entry__date__lte=as_of, partner_type=partner_type, account_id__in=accounts)
    if partner:
        qs = qs.filter(partner_id=str(partner))
    return {r["partner_id"]: ((r["d"] or Z) - (r["c"] or Z), r["first"])
            for r in qs.values("partner_id").annotate(d=Sum("debit"), c=Sum("credit"), first=Min("entry__date"))}


def _age_from_books(as_of, balance, first, docs, keep=None, leftover=True):
    """
    A past day's balance aged across the bills that made it up.

    Ageing "as of" a past day used to age *today's* open bills from that day: a bill paid since dropped out, a bill
    raised since crept in, and the total matched neither the ledger then nor now. Now the balance is the ledger's on
    that day, and since payments clear the oldest bills first, the newest bills hold what was still owed.
    `docs` = [(doc, age in days)] newest first; `keep(doc)` limits the rows to the report's filters; what no bill
    explains (an opening balance) is aged from the partner's first entry, and a credit balance shows as Current.
    """
    out, left = defaultdict(Decimal), balance
    for doc, days in docs:
        if left <= 0:
            break
        take = min(left, doc.total)
        left -= take
        if keep is None or keep(doc):
            out[_age_key(days)] += take
            out["total"] += take
    if leftover and left:
        key = "current" if left < 0 else _age_key((as_of - first).days if first else 0)
        out[key] += left
        out["total"] += left
    return out


def _ar_ageing_on(as_of, customer=None):
    from apps.partners.models import Customer
    from apps.reports import scope
    from apps.sales.models import SalesInvoice

    from .services import account_for

    accounts = {account_for("ar", "sales_invoice").id} | set(Customer.objects.exclude(account=None).values_list("account_id", flat=True))
    books = _books_on(as_of, "customer", accounts, customer)
    custs = Customer.objects.filter(pk__in=[k for k, (b, _) in books.items() if b])
    types, reps = scope.current()["types"], scope.current()["reps"]
    if types:
        custs = custs.filter(type__in=types)
    invs = defaultdict(list)
    for inv in (SalesInvoice.objects.filter(customer__in=custs, date__lte=as_of).exclude(status__in=["draft", "cancelled"])
                .select_related("delivery_note").order_by("-date", "-created_at")):
        # goods not delivered yet are Current: the days to pay start at delivery (owner, 6 Dec 2026)
        invs[inv.customer_id].append((inv, 0 if inv.awaiting_delivery else (as_of - (inv.due_date or inv.date)).days))
    mine = set(SalesInvoice.objects.filter(customer__in=custs, date__lte=as_of).filter(scope.invoice_q()).values_list("pk", flat=True)) if reps else None
    rows, tot = [], defaultdict(Decimal)
    for c in custs:
        b = _age_from_books(as_of, *books[str(c.pk)], invs.get(c.pk, []), keep=(lambda d: d.pk in mine) if reps else None, leftover=not reps)
        if not b["total"] and not any(b.values()):
            continue
        rows.append({"customer_id": str(c.pk), "customer": c.name, "code": c.code, "phone": phone_shape(c.phone), "credit_limit": str(c.credit_limit), **{k: str(b[k]) for k in AGE_KEYS}})
        for k in AGE_KEYS:
            tot[k] += b[k]
    rows.sort(key=lambda r: -Decimal(r["total"]))
    return {"columns": ["code", "customer", "phone", "current", "1-30", "31-60", "61-90", "90+", "total"], "rows": rows, "totals": {k: str(v) for k, v in tot.items()}}


def ar_ageing(as_of=None, customer=None, **_):
    from apps.partners.models import Customer
    from apps.sales.models import SalesInvoice

    as_of = as_of or timezone.localdate()
    if as_of < timezone.localdate():
        return _ar_ageing_on(as_of, customer)
    rows, tot = [], defaultdict(Decimal)
    from apps.reports import scope

    qs = SalesInvoice.objects.filter(status__in=["posted", "partially_paid", "overdue"]).filter(scope.invoice_q()).select_related("customer", "delivery_note")
    if customer:
        qs = qs.filter(customer_id=customer)
    per = defaultdict(lambda: defaultdict(Decimal))
    names = {}
    keys = ("current", "1-30", "31-60", "61-90", "90+", "total", "awaiting")
    for inv in qs:
        bal = inv.total - inv.paid_amount
        names[inv.customer_id] = inv.customer
        # goods not delivered yet are not a receivable: their own column, outside the total (owner, 30 Dec 2026); the days
        # to pay start at delivery (6 Dec 2026)
        if inv.awaiting_delivery:
            per[inv.customer_id]["awaiting"] += bal
            continue
        days = (as_of - (inv.due_date or inv.date)).days
        key = "current" if days <= 0 else "1-30" if days <= 30 else "31-60" if days <= 60 else "61-90" if days <= 90 else "90+"
        per[inv.customer_id][key] += bal
        per[inv.customer_id]["total"] += bal
    for cid, b in per.items():
        c = names[cid]
        rows.append({"customer_id": str(cid), "customer": c.name, "code": c.code, "phone": phone_shape(c.phone), "credit_limit": str(c.credit_limit), **{k: str(b[k]) for k in keys}})
        for k in keys:
            tot[k] += b[k]
    rows.sort(key=lambda r: (-Decimal(r["total"]), -Decimal(r["awaiting"])))
    return {"columns": ["code", "customer", "phone", "current", "1-30", "31-60", "61-90", "90+", "total", "awaiting"], "rows": rows, "totals": {k: str(v) for k, v in tot.items()},
            "column_labels": {"total": "Total Receivable", "awaiting": "Awaiting Delivery"}}


def ap_ageing(as_of=None, supplier=None, **_):
    from apps.purchasing.models import PurchaseBill

    as_of = as_of or timezone.localdate()
    if as_of < timezone.localdate():
        return _ap_ageing_on(as_of, supplier)
    rows, tot = [], defaultdict(Decimal)
    qs = PurchaseBill.objects.filter(status__in=["posted", "partially_paid"]).select_related("supplier")
    if supplier:
        qs = qs.filter(supplier_id=supplier)
    per, names = defaultdict(lambda: defaultdict(Decimal)), {}
    for b in qs:
        bal = b.total - b.paid_amount
        days = (as_of - (b.due_date or b.bill_date)).days
        key = "current" if days <= 0 else "1-30" if days <= 30 else "31-60" if days <= 60 else "61-90" if days <= 90 else "90+"
        per[b.supplier_id][key] += bal
        per[b.supplier_id]["total"] += bal
        names[b.supplier_id] = b.supplier
    for sid, b in per.items():
        s = names[sid]
        rows.append({"supplier_id": str(sid), "supplier": s.name, "code": s.code, **{k: str(b[k]) for k in ("current", "1-30", "31-60", "61-90", "90+", "total")}})
        for k in ("current", "1-30", "31-60", "61-90", "90+", "total"):
            tot[k] += b[k]
    return {"columns": ["code", "supplier", "current", "1-30", "31-60", "61-90", "90+", "total"], "rows": rows, "totals": {k: str(v) for k, v in tot.items()}}


def _ap_ageing_on(as_of, supplier=None):
    """What was owed to each supplier at the end of a past day, from the payables ledger, aged across its bills."""
    from apps.partners.models import Supplier
    from apps.purchasing.models import PurchaseBill

    from .services import account_for

    accounts = {account_for("ap", "purchase_bill").id} | set(Supplier.objects.exclude(account=None).values_list("account_id", flat=True))
    # payables are credit balances: turned around so a bill owed reads positive
    books = {k: (-b, first) for k, (b, first) in _books_on(as_of, "supplier", accounts, supplier).items()}
    sups = Supplier.objects.filter(pk__in=[k for k, (b, _) in books.items() if b])
    bills = defaultdict(list)
    for b in PurchaseBill.objects.filter(supplier__in=sups, bill_date__lte=as_of).exclude(status__in=["draft", "cancelled"]).order_by("-bill_date", "-created_at"):
        bills[b.supplier_id].append((b, (as_of - (b.due_date or b.bill_date)).days))
    rows, tot = [], defaultdict(Decimal)
    for s in sups:
        b = _age_from_books(as_of, *books[str(s.pk)], bills.get(s.pk, []))
        rows.append({"supplier_id": str(s.pk), "supplier": s.name, "code": s.code, **{k: str(b[k]) for k in AGE_KEYS}})
        for k in AGE_KEYS:
            tot[k] += b[k]
    return {"columns": ["code", "supplier", "current", "1-30", "31-60", "61-90", "90+", "total"], "rows": rows, "totals": {k: str(v) for k, v in tot.items()}}


def expense_by_category(date_from=None, date_to=None, **_):
    bal = _balances(date_from, date_to)
    rows = []
    for a in Account.objects.filter(type="expense", is_group=False).order_by("code"):
        d, c = bal.get(a.id, (Z, Z))
        if d - c:
            rows.append({"code": a.code, "name": a.name, "amount": str(d - c)})
    return {"columns": ["code", "name", "amount"], "rows": rows, "totals": {"amount": str(sum((Decimal(r["amount"]) for r in rows), Z))}}


def inventory_reconciliation(as_of=None, **_):
    from apps.inventory.services import StockService

    from .services import ReportQueries, account_for

    from apps.delivery.models import DeliveryNoteLine

    as_of = as_of or timezone.localdate()
    val = Decimal(StockService.valuation()["total"])
    gl = ReportQueries.account_balance(account_for("inventory"), as_of) + ReportQueries.account_balance(account_for("in_transit"), as_of)
    # Goods leave the stock ledger when a delivery note is issued, and the stock account when their invoice posts. Only what
    # no posted invoice has billed yet is still between the two: billed goods were counted here as well, so every order
    # billed before its delivery read as a difference (17 Dec 2026: 2,082,951 that was not missing)
    on_van = Decimal("0")
    out = DeliveryNoteLine.objects.filter(delivery_note__stock_out_done=True).select_related("delivery_note__invoice").prefetch_related("delivery_note__invoice__lines")
    billed = {}   # (note, product) → pieces its posted invoice still has to cover

    def unbilled(line):
        inv = getattr(line.delivery_note, "invoice", None)
        if inv is None or inv.status in ("draft", "cancelled", "reversed"):
            return line.qty_loaded
        if line.delivery_note_id not in billed:
            billed[line.delivery_note_id] = defaultdict(Decimal)
            for x in inv.lines.all():
                billed[line.delivery_note_id][x.variant_id] += x.qty + x.free_qty
        left = billed[line.delivery_note_id]
        take = min(left[line.variant_id], line.qty_loaded)
        left[line.variant_id] -= take
        return line.qty_loaded - take

    for l in out.filter(delivery_note__status__in=["pending", "loaded"]):
        on_van += (unbilled(l) * l.unit_cost).quantize(Decimal("0.0001"))
    for l in out.filter(delivery_note__status__in=["partially_delivered", "failed", "returned"], delivery_note__trip__status__in=["out_for_delivery", "completed"], return_settled=False):
        on_van += (min(unbilled(l), l.qty_returned) * l.unit_cost).quantize(Decimal("0.0001"))
    diff = val + on_van - gl
    return {"columns": ["item", "amount"], "rows": [{"item": "Stock valuation (qty × avg cost)", "amount": str(val)}, {"item": "Dispatched, not yet invoiced (on van)", "amount": str(on_van)}, {"item": "GL stock accounts", "amount": str(gl)}, {"item": "Difference", "amount": str(diff)}], "totals": {"difference": str(diff), "on_van": str(on_van)}}


def audit_trail(date_from=None, date_to=None, **_):
    from apps.core.models import AuditLog
    from apps.core.tenancy import get_current_tenant_id

    # the audit log is not a tenant table: its manager sees every company's rows, so this company's are picked here (7 Dec 2026)
    qs = AuditLog.objects.filter(tenant_id=get_current_tenant_id(), action__startswith="journal").order_by("-at")
    if date_from:
        qs = qs.filter(at__date__gte=date_from)
    if date_to:
        qs = qs.filter(at__date__lte=date_to)
    rows = [{"at": a.at, "actor": a.actor.full_name if a.actor else "", "action": a.action, "object": a.object_repr, "after": a.after} for a in qs[:1000]]
    return {"columns": ["at", "actor", "action", "object"], "rows": rows, "totals": {}}


def company_claims(status=None, supplier=None, date_from=None, date_to=None, **_):
    """Manufacturer discount-share claims per company: raised, recovered and still outstanding."""
    from apps.sales.models import CompanyClaim

    from apps.reports import scope

    qs = CompanyClaim.objects.exclude(status="cancelled").filter(scope.invoice_q("invoice__")).select_related("supplier")
    if status:
        qs = qs.filter(status=status)
    if supplier:
        qs = qs.filter(supplier_id=supplier)
    if date_from:
        qs = qs.filter(date__gte=date_from)
    if date_to:
        qs = qs.filter(date__lte=date_to)
    per, names = defaultdict(lambda: defaultdict(Decimal)), {}
    for c in qs:
        per[c.supplier_id]["claimed"] += c.total
        per[c.supplier_id]["recovered"] += c.paid_amount
        per[c.supplier_id]["outstanding"] += (c.total - c.paid_amount)
        per[c.supplier_id]["claims"] += 1
        names[c.supplier_id] = c.supplier
    rows, tot = [], defaultdict(Decimal)
    for sid, b in per.items():
        s = names[sid]
        rows.append({"code": s.code, "supplier": s.name, "claims": str(int(b["claims"])), "claimed": str(b["claimed"]), "recovered": str(b["recovered"]), "outstanding": str(b["outstanding"])})
        for k in ("claimed", "recovered", "outstanding"):
            tot[k] += b[k]
    rows.sort(key=lambda r: Decimal(r["outstanding"]), reverse=True)
    return {"columns": ["code", "supplier", "claims", "claimed", "recovered", "outstanding"], "rows": rows, "totals": {k: str(v) for k, v in tot.items()}}
