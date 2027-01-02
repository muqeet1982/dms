"""Operational reports (§12): sales, purchasing, inventory, delivery, receivables."""
from collections import defaultdict
from decimal import Decimal

from django.db.models import Count, DecimalField, ExpressionWrapper, F, Q, Sum
from django.db.models.functions import TruncDay, TruncMonth
from django.utils import timezone

Z = Decimal("0")

from .exporters import phone_shape  # noqa: E402

def boxes_loose(units, packing):
    """A quantity as a warehouse counts it: (boxes, loose) where one box holds `packing` units."""
    units = Decimal(str(units or 0))
    per = int(packing or 0)
    if per <= 1:
        return "", str(units)
    whole = int(units // per)
    return str(whole), str(units - whole * per)


from . import scope   # customer type and sale person, chosen on the report (2 Dec 2026)

def _window(qs, field, date_from, date_to):
    if date_from:
        qs = qs.filter(**{f"{field}__gte": date_from})
    if date_to:
        qs = qs.filter(**{f"{field}__lte": date_to})
    return qs


def _as_day(v):
    """A filter's date, given as a date or as 2026-12-01."""
    from datetime import date as day

    return v if isinstance(v, day) else day.fromisoformat(str(v)[:10])


def _inv_lines(date_from, date_to, **filters):
    from apps.sales.models import SalesInvoiceLine

    qs = SalesInvoiceLine.objects.filter(invoice__status__in=["posted", "partially_paid", "paid", "overdue", "returned"]).select_related("invoice", "variant", "variant__product", "variant__product__brand", "variant__product__supplier", "invoice__customer", "invoice__rep", "invoice__delivery_note")
    qs = _window(qs, "invoice__date", date_from, date_to)
    return qs.filter(scope.invoice_q("invoice__")).filter(scope.lines_q()).filter(**filters)


def _supplier_part(model, parent, ids):
    """id → how much of each bill or return is the scoped supplier's products, 0 to 1 (a bill can carry two companies').
    Empty when the report is not narrowed to a supplier: everything counts in full."""
    if not scope.current()["supplier"]:
        return {}
    of = lambda qs: dict(qs.filter(**{f"{parent}__in": list(ids)}).values_list(parent).annotate(s=Sum("line_total")))
    whole, mine = of(model.objects.all()), of(model.objects.filter(scope.lines_q()))
    return {k: (mine.get(k) or Z) / v for k, v in whole.items() if v}


SOLD = ["posted", "partially_paid", "paid", "overdue", "returned"]
_DOC_TAXES = ("tax1_total", "tax2_total", "fed_total", "extra_tax_total", "further_tax_total")


def keeps_tax():
    """Whether the sales tax on tax invoices is the company's own income: it pays that tax inside its supplier's price,
    so its cost holds the tax and nothing is owed to FBR (owner, 24 Dec 2026: "cost of purchase is DP price including tax
    which we pay to keune. and cost of sale is including tax. no tax to pay to fbr"). Then every sale figure keeps the
    tax, as the books do (PostingService.tax_paid_to_supplier), so the reports, the dashboard and the income statement agree."""
    from apps.core.tenancy import get_current_tenant

    t = get_current_tenant()
    return bool(t is not None and t.setting("sales_tax_paid_to_supplier"))


def _net_sales(l, keep=None):
    """What an invoice or credit note line sold for: its total without the taxes on it, or with them where the company
    keeps the tax (keeps_tax). Never the 236G advance income tax, which is not on the line."""
    if keeps_tax() if keep is None else keep:
        return l.line_total
    return l.line_total - l.tax1_amount - l.tax2_amount - l.fed_amount - l.extra_tax_amount - l.further_tax_amount


def doc_sale(doc, keep=None):
    """A whole invoice's, credit note's or order's sale, the figure its lines' _net_sales add up to: after discount, before
    or with its taxes (keeps_tax), never the 236G advance income tax — income tax collected for FBR, not a sale. Sales by
    Sale Person and the Daily sale report counted the bill's total, 12,846.33 more than Sales by Customer for TDN's
    1–25 December, the advance income tax on 30 tax invoices (owner, 26 Dec 2026: "why total sale is different?")."""
    sale = doc.subtotal - doc.discount
    if keeps_tax() if keep is None else keep:
        sale += sum(((getattr(doc, k) or Z) for k in _DOC_TAXES), Z)
    return sale


def invoice_sale(prefix=""):
    """An invoice's sale for a database sum, the same figure as its lines' _net_sales: after discount, before or with its
    taxes (keeps_tax), never the 236G advance income tax."""
    e = F(f"{prefix}subtotal") - F(f"{prefix}discount")
    if keeps_tax():
        for k in _DOC_TAXES:
            e = e + F(f"{prefix}{k}")
    return ExpressionWrapper(e, output_field=DecimalField(max_digits=18, decimal_places=4))


def _sale_person(inv):
    """
    (rep id, name) of who sold an invoice — the rule the invoice list's Sales person follows: the invoice's own rep, else
    its order's, else the sales rep on the order's or the delivery's trip. Reports used the invoice's rep alone and put
    the rest under "(staff)": TDN's nine in October were NAVEED's and Anza's, their rep only on the order (owner, 24 Nov 2026).
    """
    if inv.rep_id:
        return inv.rep_id, inv.rep.name
    o = inv.order if inv.order_id else None
    if o is not None and o.rep_id:
        return o.rep_id, o.rep.name
    if o is not None and o.trip_id and o.trip.rep_id:
        return o.trip.rep_id, o.trip.rep.name
    dn = inv.delivery_note if inv.delivery_note_id else None
    if dn is not None and dn.trip_id and dn.trip.rep_id:
        return dn.trip.rep_id, dn.trip.rep.name
    return None, "No Sale Person"


SALE_PERSON_RELATED = ("invoice__rep", "invoice__order__rep", "invoice__order__trip__rep", "invoice__delivery_note__trip__rep")


def _rep_names():
    """{rep id: name} where two sale persons share a name, the name carries the rep's code — TDN has two "Muhammad Haris"
    (TDN-REP-00009 and TDN-REP-00012), and the report showed two rows of the same name (24 Nov 2026)."""
    from collections import Counter

    from apps.partners.models import SupplierRep

    reps = list(SupplierRep.objects.values_list("pk", "name", "code"))
    seen = Counter(n.strip().lower() for _pk, n, _c in reps)
    return {str(pk): (f"{n} ({c})" if seen[n.strip().lower()] > 1 and c else n) for pk, n, c in reps}


def _company_per_unit(invoice_ids):
    """
    What the company (manufacturer) pays of an invoice's discount, per unit of each item: {(invoice, variant): amount}.
    Read off the claims raised when the invoice posted — every invoice has them, where the split on the line is stored
    only since 8 Nov 2026 — so it is the figure in the books. A cancelled claim pays nothing.
    """
    from apps.sales.models import CompanyClaimLine

    got = defaultdict(lambda: [Z, Z])
    for cl in CompanyClaimLine.objects.filter(claim__invoice_id__in=set(invoice_ids)).exclude(claim__status="cancelled").values("claim__invoice_id", "variant_id", "qty", "company_amount"):
        g = got[(cl["claim__invoice_id"], cl["variant_id"])]
        g[0] += cl["company_amount"]
        g[1] += cl["qty"]
    return {k: amount / qty for k, (amount, qty) in got.items() if qty}


def _q4(x):
    return x.quantize(Decimal("0.0001"))


def _returned_shares(lines):
    """
    The company's share on each returned line, {line id: amount}: it does not fund goods that came back. Never more in a
    note than the discount the note reverses — as the return posts it (sales.services.returned_company_shares).
    """
    funded = _company_per_unit(l.credit_note.invoice_id for l in lines if l.credit_note.invoice_id)
    share, per_note = {}, defaultdict(lambda: Z)
    for l in lines:
        share[l.pk] = funded.get((l.credit_note.invoice_id, l.variant_id), Z) * l.qty
        per_note[l.credit_note_id] += share[l.pk]
    out = {}
    for l in lines:
        most, all_of_it = l.credit_note.discount, per_note[l.credit_note_id]
        out[l.pk] = _q4(share[l.pk] * most / all_of_it if all_of_it > most else share[l.pk])
    return out


def _no_crumbs(x):
    """Under half a paisa is nothing: a tax line sold and all returned left -0.0040 of sales, read as -0.00 at 100% margin."""
    return Z if abs(x) < Decimal("0.005") else x


def _margin_pct(margin, net):
    """Of net sales. Where nothing was sold net of returns there is no rate: a loss on returns alone (-76 of -760) read as 10%."""
    return str((margin / net * 100).quantize(Decimal("0.01"))) if net > 0 else ""


def _sales_totals(out, keys):
    """The columns' totals, to the last decimal of the books (the rows are cleared of crumbs, see _no_crumbs), and the margin rate of the whole."""
    exact = out.pop("exact", {})
    totals = {k: str(exact[k] if k in exact else sum((Decimal(r[k]) for r in out["rows"]), Z)) for k in keys}
    pct = _margin_pct(Decimal(totals["gross_margin"]), Decimal(totals["net_sales"]))
    return {**totals, "margin_pct": pct} if pct else totals


MARGIN_LABELS = {"settlement": "Settlement Discount", "qty": "Net Qty", "sales": "Total Sale", "delivered_sale": "Delivered Sale", "awaiting_delivery": "Awaiting Delivery", "net_sales": "Net Sales", "cogs": "COGS", "margin_pct": "Margin %"}


def _group(rows, key_fn, label_fn, extra_fn=None):
    """
    Gross Margin = sales + the company's share of the discount − COGS. The customer pays less by the whole discount, but the
    company pays its part of it: Waqas Traders' 7% was 3 of ours and 4 of Keune's, and the report took all 7 as ours — 3.20%
    for a sale that made 7.50% (owner, 25 Nov 2026). The income statement's gross profit counts it the same way.
    """
    out = defaultdict(lambda: {"qty": Z, "sales": Z, "waiting": Z, "share": Z, "cogs": Z, "invoices": set()})
    funded = _company_per_unit(l.invoice_id for l in rows)
    keep = keeps_tax()
    for l in rows:
        k = key_fn(l)
        r = out[k]
        r["label"] = label_fn(l)
        if extra_fn is not None and "extra" not in r:
            r["extra"] = extra_fn(l)
        r["qty"] += l.qty
        r["sales"] += _net_sales(l, keep)
        if _awaiting_delivery(l.invoice):
            r["waiting"] += _net_sales(l, keep)
        r["share"] += _q4(funded.get((l.invoice_id, l.variant_id), Z) * l.qty)
        r["cogs"] += (l.qty + l.free_qty) * l.unit_cost   # free goods cost what they cost — as the invoice's COGS journal books them
        r["invoices"].add(l.invoice_id)
    result = [{"key": str(k), "label": r["label"], "qty": str(r["qty"]), "sales": str(r["sales"]), "delivered_sale": str(r["sales"] - r["waiting"]), "awaiting_delivery": str(r["waiting"]),
               "company_share": str(r["share"]), "cogs": str(r["cogs"]), "invoices": len(r["invoices"]), **r.get("extra", {})} for k, r in out.items()]
    # columns, margin and totals come once the returns are off (_net_of_returns), which also keys the settlement discounts
    # by these same functions and takes them out of the result again
    return {"columns": [], "rows": result, "totals": {}, "_line_key": (key_fn, label_fn, extra_fn)}


def _settled(line_key, date_from, date_to, by_type, keep_sale=None):
    """
    The few rupees let go on receipts to close bills (Settlement Discount), by the receipt's date as the books post them,
    each bill's amount split over its lines by what they sold for: {row key: [amount, label, extra]}. The income statement
    takes them off revenue (a discount for paying is less sale), so the reports' net sales and margin do too, and the two
    agree (owner, 25 Dec 2026: "do what is correct way and recommanded way"). A cancelled receipt's is gone with it.
    `by_type`: the report's own filters, written for return lines; `keep_sale(invoice line)`: the report's own choice.
    """
    from apps.accounting.models import PaymentAllocation
    from apps.sales.models import SalesInvoiceLine

    key_fn, label_fn, extra_fn = line_key
    allocations = _window(PaymentAllocation.objects.filter(settlement__gt=0, document_type="sales_invoice").exclude(payment__status="cancelled"), "payment__date", date_from, date_to)
    by_bill = {k: v for k, v in allocations.values_list("document_id").annotate(s=Sum("settlement")).values_list("document_id", "s") if v}
    if not by_bill:
        return {}
    keep = keeps_tax()
    whole = defaultdict(lambda: Z)
    for l in SalesInvoiceLine.objects.filter(invoice_id__in=list(by_bill)):
        whole[str(l.invoice_id)] += _net_sales(l, keep)
    filters = {k.replace("credit_note__", "invoice__"): v for k, v in by_type.items()}
    lines = (SalesInvoiceLine.objects.filter(invoice_id__in=list(by_bill), invoice__status__in=SOLD).filter(scope.invoice_q("invoice__")).filter(scope.lines_q()).filter(**filters)
             .select_related("invoice", "variant", "variant__product", "variant__product__brand", "variant__product__supplier", "invoice__customer", "invoice__customer__territory",
                             "invoice__customer__route__territory", "invoice__order", *SALE_PERSON_RELATED))
    out = {}
    for l in lines:
        if keep_sale is not None and not keep_sale(l):
            continue
        bill = str(l.invoice_id)
        if not whole[bill]:
            continue
        k = str(key_fn(l))
        got = out.setdefault(k, [Z, label_fn(l), extra_fn(l) if extra_fn is not None else {}])
        got[0] += by_bill[bill] * _net_sales(l, keep) / whole[bill]
    for got in out.values():
        got[0] = _q4(got[0])   # to the books' four places: the split left 28 of them
    return out


def sales_by_product(date_from=None, date_to=None, product=None, **_):
    """Headed Product Name, with the item code and UPC under the name (owner, 6 Nov 2026). A spreadsheet takes them as columns of their own, as text: 0062001 is not a number.
    `product`: one or several products, a comma list (owner, 7 Dec 2026) — their sales and their returns only."""
    def codes(l):
        p = l.variant.product
        return {"item_code": p.item_code, "upc": p.upc, "codes": " · ".join(x for x in (f"Item Code: {p.item_code}" if p.item_code else "", f"UPC: {p.upc}" if p.upc else "") if x)}

    only = {"variant_id__in": scope.many(product)} if scope.many(product) else {}
    out = _group(_inv_lines(date_from, date_to, **only), lambda l: l.variant_id, lambda l: l.variant.name, codes)
    out["column_labels"] = {"label": "Product Name", "upc": "UPC"}
    _with_returns(out, date_from, date_to, lambda l: (str(l.variant_id), l.variant.name, codes(l)), by_type=only)
    out["column_styles"] = {"label": "bold"}   # owner, 8 Nov 2026
    out["notes"] = {"label": "codes"}
    out["export_columns"] = ["label", "item_code", "upc", *out["columns"][1:]]
    out["text_columns"] = ["item_code", "upc"]
    return out


def sales_by_brand(date_from=None, date_to=None, **_):
    brand = lambda l: (str(l.variant.product.brand_id), l.variant.product.brand.name if l.variant.product.brand_id else "(no brand)")
    out = _group(_inv_lines(date_from, date_to), lambda l: brand(l)[0], lambda l: brand(l)[1])
    out["column_labels"] = {"label": "Brand"}
    return _with_returns(out, date_from, date_to, brand)


def sales_by_supplier(date_from=None, date_to=None, **_):
    maker = lambda l: (str(l.variant.product.supplier_id), l.variant.product.supplier.name if l.variant.product.supplier_id else "(no supplier)")
    out = _group(_inv_lines(date_from, date_to), lambda l: maker(l)[0], lambda l: maker(l)[1])
    out["column_labels"] = {"label": "Supplier Name"}
    return _with_returns(out, date_from, date_to, maker)


def _net_of_returns(out, date_from, date_to, by_type, key_of=None, blank=None, keep=None, on_invoices=False, each=None, keep_sale=None):
    """
    Returns in the same period, by credit-note date (as the ledger's Sales Returns), taken off each row's sales: Returns
    and Net Sales, the returned qty off Qty, the returned goods' cost off COGS and the company's share of their discount off
    Company Share, the margin on net sales. Sales by customer
    and by sale person counted every sale in full — November had 111 credit notes (600,612) and 49 TDN customers who sent
    back all they bought still showed their full sales (owner, 24 Nov 2026). `key_of(credit note)` → (row key, label);
    a key with returns and no sale in the period gets a row of its own (with `blank` for the caller's other columns).

    `on_invoices`: the returns on the period's invoices instead, whenever they came back (a return with no invoice still by
    its own date), so every column of a report is about the same invoices — Sales by Sale Person (owner, 3 Dec 2026).
    `each(line, value)` sees every return line with its value before tax.

    The period's settlement discounts come off Net Sales as well, in a column of their own (_settled; `keep_sale` picks
    the sale lines as `keep` picks the return lines), so Net Sales = Total Sale − Returns − Settlement Discount.
    """
    from apps.sales.models import CreditNoteLine

    key_of = key_of or (lambda l: (str(l.credit_note.customer_id), l.credit_note.customer.name))
    cnl = CreditNoteLine.objects.filter(credit_note__status="posted", **by_type).filter(scope.credit_q("credit_note__")).filter(scope.lines_q()).select_related(
        "variant__product__brand", "variant__product__supplier", "credit_note__customer__territory", "credit_note__customer__route",
        "credit_note__invoice__rep", "credit_note__invoice__order__rep", "credit_note__invoice__order__trip__rep",
        "credit_note__invoice__delivery_note__trip__rep", "credit_note__invoice__order", "credit_note__invoice__customer")
    if on_invoices:
        def within(field):
            q = Q()
            if date_from:
                q &= Q(**{f"{field}__gte": date_from})
            if date_to:
                q &= Q(**{f"{field}__lte": date_to})
            return q
        cnl = cnl.filter((Q(credit_note__invoice__isnull=False) & within("credit_note__invoice__date")
                          & Q(credit_note__invoice__status__in=["posted", "partially_paid", "paid", "overdue", "returned"]))
                         | (Q(credit_note__invoice__isnull=True) & within("credit_note__date")))
    else:
        cnl = _window(cnl, "credit_note__date", date_from, date_to)
    if keep is not None:
        cnl = [l for l in cnl if keep(l)]
    unfunded = _returned_shares(cnl)
    back = defaultdict(lambda: {"value": Z, "share": Z, "cost": Z, "qty": Z, "name": "", "extra": {}})
    keep_tax = keeps_tax()
    for l in cnl:
        got = key_of(l)
        key, name = got[0], got[1]
        b = back[key]
        b["extra"] = got[2] if len(got) > 2 else {}
        value = _net_sales(l, keep_tax)
        b["value"] += value
        if each is not None:
            each(l, value)
        b["share"] += unfunded[l.pk]
        if l.stock_back or (l.restock and l.condition == "good"):
            # only goods back on the shelf give their cost back, as the books do: damaged or expired ones stay in Cost of
            # Sales (Damaged Goods, Expiry Loss), and the income statement's gross profit counts them (24 Dec 2026)
            b["cost"] += l.qty * l.unit_cost
        b["qty"] += l.qty
        b["name"] = name
    line_key = out.pop("_line_key", None)
    settled = _settled(line_key, date_from, date_to, by_type, keep_sale) if line_key is not None else {}
    have = {r["key"] for r in out["rows"]}
    blank_row = lambda k, name, extra: {"key": k, "label": name, "qty": "0", "sales": "0", "delivered_sale": "0", "awaiting_delivery": "0", "company_share": "0", "cogs": "0", "invoices": 0, **extra, **(blank or {})}  # noqa: E731
    for k, b in back.items():
        if k not in have:
            out["rows"].append(blank_row(k, b["name"], b["extra"]))
            have.add(k)
    for k, (_amount, name, extra) in settled.items():
        if k not in have:
            out["rows"].append(blank_row(k, name, extra))
            have.add(k)
    exact = {"net_sales": Z, "company_share": Z, "cogs": Z, "gross_margin": Z, "settlement": Z}
    for r in out["rows"]:
        b = back.get(r["key"], {"value": Z, "share": Z, "cost": Z, "qty": Z})
        let_go = settled.get(r["key"], [Z])[0]
        net, share, cogs = Decimal(r["sales"]) - b["value"] - let_go, Decimal(r["company_share"]) - b["share"], Decimal(r["cogs"]) - b["cost"]
        for k, v in (("net_sales", net), ("company_share", share), ("cogs", cogs), ("gross_margin", net + share - cogs), ("settlement", let_go)):
            exact[k] += v
        net, share, cogs = _no_crumbs(net), _no_crumbs(share), _no_crumbs(cogs)
        margin = net + share - cogs
        r.update({"returns": str(b["value"]), "settlement": str(_q4(let_go)), "net_sales": str(net), "qty": str(Decimal(r["qty"]) - b["qty"]), "company_share": str(share), "cogs": str(cogs),
                  "gross_margin": str(margin), "margin_pct": _margin_pct(margin, net)})
    out["rows"].sort(key=lambda r: -Decimal(r["net_sales"]))
    out["exact"] = exact


# Total Sale = Delivered Sale + Awaiting Delivery, and Total Sale − Returns = Net Sales, on every sales report (owner, 17 Dec 2026:
# "total sale and sale what actually delivered and what is pending … in these 3 and other reports as well")
SALES_COLUMNS = ["label", "qty", "sales", "delivered_sale", "awaiting_delivery", "returns", "settlement", "net_sales", "company_share", "cogs", "gross_margin", "margin_pct", "invoices"]
SALES_TOTALS = ("sales", "delivered_sale", "awaiting_delivery", "returns", "settlement", "net_sales", "company_share", "cogs", "gross_margin")


def _with_returns(out, date_from, date_to, key_of, by_type=None):
    """Sales by product / brand / supplier / territory / route, net of the period's returns (owner, 24 Nov 2026: "yes fix").
    `by_type`: filters on the return lines, as the report's own on its sale lines (the products picked)."""
    _net_of_returns(out, date_from, date_to, by_type=by_type or {}, key_of=key_of)
    out["columns"] = list(SALES_COLUMNS)
    out["totals"] = _sales_totals(out, SALES_TOTALS)
    out["column_labels"] = {**out.get("column_labels", {}), **MARGIN_LABELS}
    return out


def _customer_names(keys):
    """{customer id: name}, with the customer's code where another customer has the same name — TDN has 34 such names
    ("She Cosmetics" of Township and of Walton), two rows of the report nobody could tell apart (25 Nov 2026)."""
    from django.db.models.functions import Lower, Trim

    from apps.partners.models import Customer

    shared = set(Customer.objects.annotate(n=Lower(Trim("name"))).values("n").annotate(c=Count("id")).filter(c__gt=1).order_by().values_list("n", flat=True))
    return {str(pk): (f"{n} ({c})" if n.strip().lower() in shared and c else n) for pk, n, c in Customer.objects.filter(pk__in=list(keys)).values_list("pk", "name", "code")}


def sales_by_customer(date_from=None, date_to=None, customer=None, **_):
    """Headed Customer Name, with who sold to them under the name (owner, 8 Nov 2026): the sale persons on its invoices in
    the period, else the reps the customer is assigned to. A spreadsheet takes them as a column of their own. Customer
    Type narrows it to salons, retailers ... (owner, 24 Nov 2026), and `customer`, one or several (a comma list), to those
    (17 Dec 2026)."""
    only = scope.many(customer)
    lines = _inv_lines(date_from, date_to, **({"invoice__customer_id__in": only} if only else {})).select_related("invoice__customer", *SALE_PERSON_RELATED)
    out = _group(lines, lambda l: l.invoice.customer_id, lambda l: l.invoice.customer.name)
    _net_of_returns(out, date_from, date_to, by_type={"credit_note__customer_id__in": only} if only else {})
    out["columns"] = list(SALES_COLUMNS)
    out["totals"] = _sales_totals(out, SALES_TOTALS)
    out["column_labels"] = dict(MARGIN_LABELS)
    sold_by = defaultdict(dict)
    names = _rep_names()
    for l in lines:
        rep_id, name = _sale_person(l.invoice)
        if rep_id:
            sold_by[str(l.invoice.customer_id)][names.get(str(rep_id), name)] = None
    from apps.partners.models import Customer

    assigned = {str(c.pk): [r.name for r in c.assigned_reps.all()] for c in Customer.objects.filter(pk__in=[r["key"] for r in out["rows"] if r["key"] not in sold_by]).prefetch_related("assigned_reps")}
    called = _customer_names(r["key"] for r in out["rows"])
    for r in out["rows"]:
        r["label"] = called.get(r["key"], r["label"])
        names = list(sold_by.get(r["key"], {})) or assigned.get(r["key"], [])
        r["sale_person"] = ", ".join(names)
        r["sold_by"] = f"Sale Person: {r['sale_person']}" if names else ""
    out["column_labels"] = {"label": "Customer Name", "sale_person": "Sale Person", **out.get("column_labels", {})}
    out["notes"] = {"label": "sold_by"}
    out["export_columns"] = ["label", "sale_person", *out["columns"][1:]]
    return out


def _sold_on_credit(invoice):
    """As its order was taken. An older order that never said goes by the customer's terms, the rule new orders default to."""
    return invoice.payment_mode == "credit"   # the owner's choice on the invoice first (SalesInvoice.payment_mode)


DELIVERED_SALES, AWAITING_SALES, ALL_SALES = SALES_TO_SHOW = ("Delivered Sales", "Awaiting Delivery", "All Sales")


def _awaiting_delivery(inv):
    """Billed and not with the shop yet: the rule "never overdue while not delivered" goes by (past_due_q)."""
    from apps.sales.models import AWAITING_DELIVERY

    return bool(inv is not None and inv.delivery_note_id and inv.delivery_note.status in AWAITING_DELIVERY)


def _never_delivered(inv):
    """A bill whose delivery note was cancelled: its goods came back before they reached the shop (owner, 2 Jan 2027: TDN-DN-00924-2
    cancelled, TDN-CN-00328 read Talha Aslam's January as -2 pieces returned, and the bill of 7 Dec as December's Delivered Sale).
    Delivered Sales count it neither as a sale nor as a return; All Sales keep both, by their dates, as every sales report."""
    return bool(inv is not None and inv.delivery_note_id and inv.delivery_note.status == "cancelled")


def _sale_day_q(date_from, date_to, prefix="invoice__"):
    """Invoice lines whose sale falls in the dates: the day the goods reached the shop, or the bill's own date while they have
    not (or where no delivery day is kept). Owner, 16 Dec 2026, a bill of 30 Nov delivered on 2 Dec: "deliver for now".
    `prefix=""`: invoices themselves (the dashboard's Delivered in <month>, owner 26 Dec 2026)."""
    from apps.delivery.models import DeliveryNote
    from apps.sales.models import AWAITING_DELIVERY

    def within(field):
        q = Q()
        if date_from:
            q &= Q(**{f"{field}__gte": date_from})
        if date_to:
            q &= Q(**{f"{field}__lte": date_to})
        return q

    note = f"{prefix}delivery_note"
    there = Q(**{f"{note}__delivered_at__isnull": False, f"{note}__status__in": [s for s, _n in DeliveryNote.STATUS if s not in AWAITING_DELIVERY]})
    not_there = Q(**{f"{note}__isnull": True}) | Q(**{f"{note}__delivered_at__isnull": True}) | Q(**{f"{note}__status__in": AWAITING_DELIVERY})
    return (there & within(f"{note}__delivered_at__date")) | (not_there & within(f"{prefix}date"))


def sales_by_rep(date_from=None, date_to=None, delivery=ALL_SALES, **_):
    """
    Sales by Sale Person, kept simple (owner, 4 Dec 2026, with a sheet to copy: Sale Person, Net Qty, Cash, Credit, Total
    Sale, Returns, Net Sales, Received, Pending, Company Share, Invoices). One row per sale person. The sales are counted as
    every sales report counts them (doc_sale: no 236G advance income tax), and the period's settlement discounts come off
    Net Sales by the receipt's date, so Total Sale, Returns and Net Sales match Sales by Customer (owner, 26 Dec 2026: "why
    total sale is different?" — this report read 12,846.32 more, the advance income tax, and kept the settlement discount
    in Net Sales). Received and Pending stay money, the bills' tax included, as the shops pay them:

        Cash + Credit = Total Sale;   Total Sale − Returns − Settlement Discount = Net Sales

    Net Sales − Received = Pending, less the advance income tax the shops still pay on these bills and the settlement
    discount of other dates, each named under Pending.

    Total Sale is the period's posted invoices; Cash or Credit is the invoice's (SalesInvoice.payment_mode: as its order was
    taken, else the shop's credit days). Returns are the goods that came back IN the period, by the credit note's date,
    whichever month they were sold in — as the sale person counts them and as Returns: Back To Stock / Wastage reads (owner,
    6 Dec 2026: Naveed's November "returns should be 16,444 as per sale person"; the 3 Dec rule, returns on the period's
    own invoices, read 7,589.60). Pending is what the period leaves to collect: the bills less returns, Received and the bills' settlement discount
    (owner, 13 Dec 2026: "pending data is wrong … may be because of return" — Naveed's November read the
    bills' own balance, 990,632.73, while TDN-CN-00036 took 8,855.00 of October's TDN-INV-00098 off his November sales).
    When that differs from what the period's own bills still owe, the bills' figure is noted under it with the reason: goods
    of an older month's bill back in these dates (off Pending, and below zero when the rest is paid), back after them, or back
    on a bill already paid, which leaves the shop a credit. Net Qty, Company Share and COGS are after those returns; Margin % is before tax, as every sales report's
    (owner, 6 Dec 2026: "COGS, PCT Margin - add these column").

    `delivery` (owner, 16 Dec 2026: "only show sale in sale by sale person report after complete orders are delivered",
    "all, not yet delivered, and delivered only"): which bills the row is about from Net Sales on. The page and the phone open
    on Delivered Sales. Total Sale is every bill in all three, with its two parts beside it:

        Total Sale − Awaiting Delivery = Delivered Sale;   Delivered Sale − Returns = Net Sales = Received + Pending

    On Awaiting Delivery or All Sales the last line starts from that figure instead. A delivered bill counts on the day its
    goods reached the shop, one still waiting on its own date (owner, 16 Dec 2026, see _sale_day_q); All Sales goes by the
    bills' dates alone, as every other sales report does, to compare with them. Goods refused at the door were delivered and
    came back, and their return takes them off.
    """
    by_bill = delivery not in (DELIVERED_SALES, AWAITING_SALES)
    every = list((_inv_lines(date_from, date_to) if by_bill else _inv_lines(None, None).filter(_sale_day_q(date_from, date_to))).select_related("invoice__order", "invoice__customer", *SALE_PERSON_RELATED))
    if not by_bill:
        every = [l for l in every if not _never_delivered(l.invoice)]
    shows = {DELIVERED_SALES: lambda inv: not _awaiting_delivery(inv) and not _never_delivered(inv), AWAITING_SALES: _awaiting_delivery}.get(delivery, lambda inv: True)
    lines = [l for l in every if shows(l.invoice)]
    names = _rep_names()
    person = lambda inv: names.get(str(_sale_person(inv)[0]), _sale_person(inv)[1])
    out = _group(lines, lambda l: _sale_person(l.invoice)[0], lambda l: person(l.invoice))
    out["drill"] = {"column": "label", "report": "rep_daily_sheet", "param": "rep"}   # a rep's name opens their daily sheet

    def zero():
        return defaultdict(lambda: Z)
    cash, credit, returned, received, settled, pending, older, later, no_bill, kept = (zero() for _ in range(10))
    waiting, waiting_bills, seen, counted, cns = zero(), defaultdict(int), set(), {}, set()
    waiting_list = defaultdict(list)   # the bills behind "N invoices" under Awaiting Delivery, opened by a click (owner, 28 Dec 2026)
    # the same in money, the bills' tax and all, which Received and Pending are about; and the advance income tax alone
    billed, billed_waiting, money_back, adv, adv_waiting, adv_back, wht, wht_waiting, wht_back, by_customer = (zero() for _ in range(10))
    keep = keeps_tax()
    have = {r["key"] for r in out["rows"]}
    from apps.sales.models import CreditNoteLine, SalesInvoiceLine

    part = _supplier_part(SalesInvoiceLine, "invoice_id", {l.invoice_id for l in every})
    for l in every:
        if l.invoice_id in seen:
            continue
        inv, rep = l.invoice, str(_sale_person(l.invoice)[0])
        seen.add(l.invoice_id)
        own = part.get(l.invoice_id, Decimal(1))
        (credit if inv.payment_mode == "credit" else cash)[rep] += doc_sale(inv, keep) * own
        billed[rep] += inv.total * own
        adv[rep] += (inv.advance_tax_total or Z) * own
        wht[rep] += (inv.wht_total or Z) * own
        if _awaiting_delivery(inv):
            waiting[rep] += doc_sale(inv, keep) * own
            billed_waiting[rep] += inv.total * own
            adv_waiting[rep] += (inv.advance_tax_total or Z) * own
            wht_waiting[rep] += (inv.wht_total or Z) * own
            waiting_bills[rep] += 1
            dn = inv.delivery_note
            waiting_list[rep].append({"id": str(inv.pk), "number": inv.number, "date": inv.date.isoformat(), "customer": inv.customer.name, "customer_id": str(inv.customer_id),
                                      "payment_mode": (inv.payment_mode or "").title(), "amount": str((doc_sale(inv, keep) * own).quantize(Decimal("0.01"))),
                                      "delivery_note": dn.number, "delivery_note_id": str(dn.pk), "delivery_status": dn.get_status_display(),
                                      "trip": dn.trip.number if dn.trip_id else "", "trip_id": str(dn.trip_id or ""), "trip_status": dn.trip.get_status_display() if dn.trip_id else ""})
        if rep not in have:   # everyone with a bill keeps a row, with none of them shown too
            out["rows"].append({"key": rep, "label": person(inv), "qty": "0", "sales": "0", "company_share": "0", "cogs": "0", "invoices": 0})
            have.add(rep)
        if shows(inv):
            counted[l.invoice_id] = rep
            received[rep] += inv.cash_paid * own
            settled[rep] += (inv.settled_amount or Z) * own
            by_customer[rep] += (inv.advance_tax_by_customer or Z) * own   # paid to FBR by the shop himself, not owed to us
            pending[rep] += inv.balance * own
            kept[rep] -= (inv.credited_amount or Z) * own

    def took_back(l, _value):   # the credit note's whole amount once: its sale, and its money for Pending
        if l.credit_note_id not in cns:
            cns.add(l.credit_note_id)
            cn, inv = l.credit_note, l.credit_note.invoice
            rep = str(_sale_person(inv)[0]) if inv is not None else "None"
            own = _supplier_part(CreditNoteLine, "credit_note_id", [l.credit_note_id]).get(l.credit_note_id, Decimal(1))
            came = cn.total * own
            returned[rep] += doc_sale(cn, keep) * own
            money_back[rep] += came
            adv_back[rep] += (cn.advance_tax_total or Z) * own
            wht_back[rep] += (cn.wht_total or Z) * own
            if inv is None:
                no_bill[rep] += came
            elif inv.pk not in counted:
                older[rep] += came

    _net_of_returns(out, date_from, date_to, by_type={}, each=took_back, keep=lambda l: shows(l.credit_note.invoice), keep_sale=lambda l: shows(l.invoice),
                    key_of=lambda l: (str(_sale_person(l.credit_note.invoice)[0]), person(l.credit_note.invoice)) if l.credit_note.invoice_id else ("None", "No Sale Person"),
                    blank={})
    exact = out.pop("exact", {})
    from apps.sales.models import CreditNote

    for inv_id, on, total in CreditNote.objects.filter(status="posted", invoice_id__in=list(counted)).values_list("invoice_id", "date", "total"):
        kept[counted[inv_id]] += total   # what their returns credited, less what that credit settled on them
        if (date_to and on > _as_day(date_to)) or (date_from and on < _as_day(date_from)):
            later[counted[inv_id]] += total
    paisa = Decimal("0.01")
    owing = _owed_to_date(delivery)
    whole = defaultdict(lambda: Z)   # the sales columns' totals to the books' last decimal, as Sales by Customer adds them
    for r in out["rows"]:
        k = r["key"]
        # to the paisa first, so the columns add up as they read (the books keep 4 decimals: 1,542,614.31 read one short)
        c, cr, back, got, short, owed, wait = (v.quantize(paisa) for v in (cash[k], credit[k], returned[k], received[k], settled[k], pending[k], waiting[k]))
        owed += Z   # a hair below nothing read "-0.00"
        shown = {DELIVERED_SALES: c + cr - wait, AWAITING_SALES: wait}.get(delivery, c + cr)
        let_go_exact = Decimal(r.get("settlement") or Z)   # the period's settlement discount, by the receipt's date
        let_go = let_go_exact.quantize(paisa)
        net = shown - back - let_go
        # money: the bills less their returns, what was received and what was let go on them
        pick = lambda every_bill, waits: {DELIVERED_SALES: every_bill - waits, AWAITING_SALES: waits}.get(delivery, every_bill)  # noqa: E731
        left = (pick(billed[k], billed_waiting[k]) - money_back[k] - by_customer[k]).quantize(paisa) - got - short
        # why Net Sales − Received is not Pending, a line each: the tax the shops pay on top of the sale, and the settlement
        # discount counted in these dates on bills of other dates (or given on these bills after them)
        # the bills' money = their sale + advance income tax − the withholding tax the buyer keeps back (+ their sales tax
        # where it is not the company's: keeps_tax)
        tax = pick(adv[k], adv_waiting[k]) - adv_back[k] - by_customer[k]
        kept_back = (pick(wht[k], wht_waiting[k]) - wht_back[k]).quantize(paisa)
        other = (pick(billed[k] - cash[k] - credit[k], billed_waiting[k] - waiting[k]) - (money_back[k] - returned[k]) - tax - by_customer[k]).quantize(paisa) + kept_back
        late = let_go - short
        if tax.quantize(paisa):   # to the paisa that makes the row read true (each figure is rounded on its own)
            tax = left - (net - got) - late - other + kept_back
        on_top = [f"{said} {v:,.2f}" for said, v in (("advance income tax", tax), ("sales tax", other), ("withholding tax", kept_back),
                                                      ("settlement discount on older bills" if late > 0 else "settlement discount after these dates", abs(late))) if v.quantize(paisa)]
        for col, v in (("cash_sale", cash[k]), ("credit_sale", credit[k]), ("total_sale", cash[k] + credit[k]), ("awaiting_delivery", waiting[k]),
                       ("delivered_sale", cash[k] + credit[k] - waiting[k]), ("returns", returned[k]), ("settlement", let_go_exact),
                       ("net_sale", pick(cash[k] + credit[k], waiting[k]) - returned[k] - let_go_exact)):
            whole[col] += v
        # why Pending is not what the bills owe, a line each (owner, 16 Dec 2026: "why still owe is in nagitive?" — a rep's
        # December read -25,215 with every bill cleared: three shops had sent back goods of November's)
        why = [f"bills still owe {owed:,.2f}", *(f"{said} {v:,.2f}" for said, v in (("returns on older bills", older[k]), ("returned after these dates", later[k]), ("returns with no bill", no_bill[k]),
                                                                                       ("returns kept as the shop's credit", max(kept[k], Z)), ("paid with the shop's credit", max(-kept[k], Z))) if v.quantize(paisa))]
        r.update({"cash_sale": str(c), "credit_sale": str(cr), "total_sale": str(c + cr), "awaiting_delivery": str(wait), "delivered_sale": str(c + cr - wait),
                  "awaiting_note": f"{waiting_bills[k]} {'invoice' if waiting_bills[k] == 1 else 'invoices'}" if waiting_bills[k] else "",
                  "awaiting_invoices": sorted(waiting_list[k], key=lambda x: (x["date"], x["number"])),
                  "returns": str(back), "settlement": str(let_go), "net_sale": str(net),
                  "received": str(got), "pending": str(left), "settled": str(short), "total_pending": str(owing[k].quantize(paisa)),
                  # everything they have to collect, whatever the dates (owner, 17 Dec 2026: "show total pending figurs as well … under pending amount")
                  "pending_note": "\n".join([f"total pending {owing[k]:,.2f}", *on_top, *(why if left != owed else [])]),
                  "company_share": str(Decimal(r["company_share"]).quantize(paisa)), "cogs": str(Decimal(r["cogs"]).quantize(paisa))})
    out["rows"].sort(key=lambda r: -Decimal(r["net_sale"]))
    out["columns"] = ["label", "qty", "cash_sale", "credit_sale", "total_sale", "awaiting_delivery", "delivered_sale", "returns", "settlement", "net_sale", "received", "pending", "company_share", "cogs", "margin_pct", "invoices"]
    out["column_lines"] = True
    out["column_labels"] = {"label": "Sale Person", "qty": "Net Qty", "cash_sale": "Cash", "credit_sale": "Credit", "total_sale": "Total Sale", "awaiting_delivery": "Awaiting Delivery", "delivered_sale": "Delivered Sale",
                            "returns": "Returns", "settlement": "Settlement Discount", "net_sale": "Net Sales", "received": "Received", "pending": "Pending", "company_share": "Company Share",
                            "cogs": "COGS", "margin_pct": "Margin %", "invoices": "Invoices"}
    out["notes"] = {"pending": "pending_note", "awaiting_delivery": "awaiting_note"}
    out["note_lists"] = {"awaiting_delivery": {"rows": "awaiting_invoices", "title": "Awaiting Delivery"}}   # the note opens its invoices
    out["totals"] = {c: str(whole[c] if c in whole else sum((Decimal(str(r[c])) for r in out["rows"]), Z)) for c in out["columns"][1:] if c != "margin_pct"}
    # the whole team's margin on the whole team's sales, not the rows' percentages added up
    out["totals"]["margin_pct"] = _margin_pct(exact.get("gross_margin", Z), exact.get("net_sales", Z))
    out["totals"] = {c: out["totals"][c] for c in out["columns"][1:]}
    # everyone's, those with no sale in these dates too: what the Pending payments report calls Total pending
    out["totals"]["total_pending"] = str(sum(owing.values(), Z).quantize(paisa))
    out["column_labels"]["total_pending"] = "Total Pending"
    return out


def _owed_to_date(delivery=None):
    """Sale person → what is still unpaid on all their bills, of any date, as the Pending payments report counts it."""
    from apps.sales.models import SalesInvoice, SalesInvoiceLine, awaiting_q

    # as the view: Delivered Sales owe on delivered bills (a receivable, owner 30 Dec 2026), Awaiting Delivery on the rest
    open_bills = SalesInvoice.objects.filter(status__in=["posted", "partially_paid", "overdue"]).filter(scope.invoice_q())
    open_bills = {DELIVERED_SALES: open_bills.exclude(awaiting_q()), AWAITING_SALES: open_bills.filter(awaiting_q())}.get(delivery, open_bills)
    bills = list(open_bills.select_related("rep", "order__rep", "order__trip__rep", "delivery_note__trip__rep"))
    part = _supplier_part(SalesInvoiceLine, "invoice_id", [i.pk for i in bills])
    owing = defaultdict(lambda: Z)
    for inv in bills:
        if inv.balance > Decimal("0.005"):
            owing[str(_sale_person(inv)[0])] += inv.balance * part.get(inv.pk, Decimal(1))
    return owing


def product_by_rep(date_from=None, date_to=None, rep=None, **_):
    """
    What each sale person sold, product by product (owner, 27 Nov 2026: "also need product by sale person"): one row per
    sale person and product — Net Qty, Sales, Returns, Net Sales, the company's share, COGS and the margin, as Sales by
    product reads, with the sale person beside the name. The Sale Person filter narrows it to one.
    """
    names = _rep_names()
    person = lambda inv: _sale_person(inv) if inv is not None else (None, "No Sale Person")  # noqa: E731
    called = lambda inv: names.get(str(person(inv)[0]), person(inv)[1])  # noqa: E731

    def codes(v):
        p = v.product
        return " · ".join(x for x in (f"Item Code: {p.item_code}" if p.item_code else "", f"UPC: {p.upc}" if p.upc else "") if x)

    lines = [l for l in _inv_lines(date_from, date_to).select_related("invoice__order", *SALE_PERSON_RELATED) if not rep or str(person(l.invoice)[0]) == str(rep)]
    out = _group(lines, lambda l: f"{person(l.invoice)[0]}|{l.variant_id}", lambda l: l.variant.name,
                 lambda l: {"sale_person": called(l.invoice), "codes": codes(l.variant), "item_code": l.variant.product.item_code})
    _net_of_returns(out, date_from, date_to, by_type={},   # by the day the goods came back, as Sales by Sale Person (6 Dec 2026)
                    key_of=lambda l: (f"{person(l.credit_note.invoice)[0]}|{l.variant_id}", l.variant.name,
                                      {"sale_person": called(l.credit_note.invoice), "codes": codes(l.variant), "item_code": l.variant.product.item_code}),
                    keep=(lambda l: str(person(l.credit_note.invoice)[0]) == str(rep)) if rep else None,
                    keep_sale=(lambda l: str(person(l.invoice)[0]) == str(rep)) if rep else None)
    # the biggest seller first, each one's best product first (owner, 27 Nov 2026): by name, Aliza Saleem — whose one sale this
    # month all came back — led the report, and its first rows read Returns = Sales
    by_person = defaultdict(lambda: Z)
    for r in out["rows"]:
        by_person[r["sale_person"]] += Decimal(r["net_sales"])
    out["rows"].sort(key=lambda r: (-by_person[r["sale_person"]], r["sale_person"].lower(), -Decimal(r["net_sales"]), r["label"].lower()))
    # no Company Share column here (owner, 27 Nov 2026); the margin still counts it, as every sales report's does
    cols = [c for c in SALES_COLUMNS if c != "company_share"]
    out["columns"] = ["sale_person", *cols]
    out["totals"] = {k: v for k, v in _sales_totals(out, SALES_TOTALS).items() if k != "company_share"}
    out["column_labels"] = {**MARGIN_LABELS, "sale_person": "Sale Person", "label": "Product Name"}
    out["column_styles"] = {"label": "bold"}
    out["notes"] = {"label": "codes"}
    out["export_columns"] = ["sale_person", "label", "item_code", *cols[1:]]
    out["text_columns"] = ["item_code"]
    return out


def items_not_sold(days=30, supplier=None, show=None, **_):
    """
    Every active item with no sale in the last N days (owner, 27 Nov 2026: "an item not sold in last 30 days"): when it last
    sold (or Never), how long ago, and the stock and money sitting in it — the most money first. A sale is a posted invoice
    line; Show In stock only leaves out what is not on the shelf anyway.
    """
    from django.db.models import Max

    from apps.catalog.models import ProductVariant
    from apps.inventory.models import StockLevel
    from apps.sales.models import SalesInvoiceLine

    try:
        days = max(1, int(days or 30))
    except (TypeError, ValueError):
        days = 30
    today = timezone.localdate()
    since = today - timezone.timedelta(days=days - 1)
    last = dict(SalesInvoiceLine.objects.filter(invoice__status__in=["posted", "partially_paid", "paid", "overdue", "returned"], qty__gt=0)
                .values("variant_id").annotate(d=Max("invoice__date")).values_list("variant_id", "d"))
    stock = dict(StockLevel.objects.values("variant_id").annotate(q=Sum("qty_on_hand")).values_list("variant_id", "q"))
    qs = ProductVariant.objects.filter(is_active=True, product__status="active").select_related("product__brand", "product__supplier", "product__brand__supplier")
    if supplier:
        qs = qs.filter(Q(product__supplier_id=supplier) | Q(product__supplier__isnull=True, product__brand__supplier_id=supplier))
    rows = []
    for v in qs:
        sold = last.get(v.pk)
        if sold is not None and sold >= since:
            continue
        on_hand = stock.get(v.pk) or Z
        if show == "In stock only" and on_hand <= 0:
            continue
        p = v.product
        maker = p.supplier or (p.brand.supplier if p.brand_id else None)
        cost = v.avg_cost or v.cost_price or Z
        rows.append({"label": v.name, "codes": " · ".join(x for x in (f"Item Code: {p.item_code}" if p.item_code else "", f"UPC: {p.upc}" if p.upc else "") if x),
                     "item_code": p.item_code, "brand": p.brand.name if p.brand_id else "", "company": maker.name if maker else "", "tp": str(v.sale_price or Z),
                     "last_sold": sold if sold else "Never", "days_since": (today - sold).days if sold else "", "on_hand": str(on_hand),
                     "stock_value": str((on_hand * cost).quantize(Decimal("0.01")) if on_hand > 0 else Z)})
    rows.sort(key=lambda r: (-Decimal(r["stock_value"]), r["label"].lower()))
    cols = ["label", "brand", "company", "tp", "last_sold", "days_since", "on_hand", "stock_value"]
    return {"columns": cols, "rows": rows,
            "totals": {"products": len(rows), "on_hand": str(sum((Decimal(r["on_hand"]) for r in rows if Decimal(r["on_hand"]) > 0), Z)), "stock_value": str(sum((Decimal(r["stock_value"]) for r in rows), Z))},
            "column_labels": {"label": "Product Name", "company": "Company", "tp": "T.P", "last_sold": "Last Sold", "days_since": "Days Since Sold", "on_hand": "Stock On Hand", "stock_value": "Stock Value"},
            "column_styles": {"label": "bold"}, "notes": {"label": "codes"}, "text_columns": ["item_code"],
            "export_columns": ["label", "item_code", *cols[1:]], "print_params": {"Not sold in the last": f"{days} days"}}


def settlement_discounts(date_from=None, date_to=None, customer=None, **_):
    """
    Every few rupees let go to close an invoice (owner, 27 Nov 2026: 604 billed, 600 paid): the receipt, the customer, the
    invoice, what was received and what was let go to Settlement Discount, and who took the money. A cancelled receipt's
    is gone with it.
    """
    from apps.accounting.models import PaymentAllocation
    from apps.sales.models import SalesInvoice

    qs = _window(PaymentAllocation.objects.filter(settlement__gt=0, document_type="sales_invoice").exclude(payment__status="cancelled")
                 .select_related("payment", "payment__collected_by"), "payment__date", date_from, date_to)
    if customer:
        qs = qs.filter(payment__partner_id=str(customer))
    if scope.active():
        qs = qs.filter(document_id__in=[str(i) for i in SalesInvoice.objects.filter(scope.invoice_q()).values_list("pk", flat=True)])
    invoices = {str(i.pk): i for i in SalesInvoice.objects.filter(pk__in=[a.document_id for a in qs]).select_related("customer", *[f[len("invoice__"):] for f in SALE_PERSON_RELATED])}
    names = _rep_names()
    rows = []
    for a in qs.order_by("payment__date", "payment__number"):
        inv = invoices.get(a.document_id)
        rep_id, person = _sale_person(inv) if inv is not None else (None, "")
        rows.append({"date": a.payment.date, "receipt": a.payment.number, "customer": a.payment.partner_name, "invoice": a.document_number,
                     "sale_person": names.get(str(rep_id), person) if rep_id else person, "invoice_total": str(inv.total if inv is not None else Z),
                     "received": str(a.amount), "settlement": str(a.settlement),
                     "by": (a.payment.collected_by.full_name or a.payment.collected_by.username) if a.payment.collected_by_id else ""})
    # a rep closing one short in the app (27 Nov 2026): the collection is its receipt
    from apps.sales.models import RepCollection

    cols_qs = _window(RepCollection.objects.exclude(status="cancelled").filter(scope.collection_q()).select_related("customer", "rep", "recorded_by"), "date", date_from, date_to)
    if customer:
        cols_qs = cols_qs.filter(customer_id=customer)
    for c in cols_qs.order_by("date", "number"):
        for a in c.allocations or []:
            if Decimal(str(a.get("settlement") or 0)) <= 0:
                continue
            inv = SalesInvoice.objects.filter(pk=a.get("invoice")).first()
            rows.append({"date": c.date, "receipt": c.number, "customer": c.customer.name, "invoice": a.get("number", ""), "sale_person": c.rep.name,
                         "invoice_total": str(inv.total if inv is not None else Z), "received": str(a.get("amount") or 0), "settlement": str(a["settlement"]),
                         "by": c.rep.name})
    rows.sort(key=lambda r: (r["date"], r["receipt"]))
    return {"columns": ["date", "receipt", "customer", "invoice", "sale_person", "invoice_total", "received", "settlement", "by"], "rows": rows,
            "totals": {"received": str(sum((Decimal(r["received"]) for r in rows), Z)), "settlement": str(sum((Decimal(r["settlement"]) for r in rows), Z))},
            "column_labels": {"receipt": "Receipt No", "invoice": "Invoice No", "sale_person": "Sale Person", "invoice_total": "Invoice Total",
                              "settlement": "Settlement Discount", "by": "Received By"}}


def _pct_off(pct, discount, subtotal):
    """A document's discount as a %: its own Discount %, else the discount over the subtotal (a product's own discount)."""
    if pct:
        return str(Decimal(pct).quantize(Decimal("0.01")))
    # nothing where there is no discount: a column of 0.00 read as a column that does not work (owner, 26 Nov 2026)
    return str((Decimal(discount) / Decimal(subtotal) * 100).quantize(Decimal("0.01"))) if discount and subtotal else ""


PAYMENT_STATUS = {"posted": "Unpaid", "partially_paid": "Partially Paid", "paid": "Paid", "overdue": "Overdue", "returned": "Returned"}


def daily_sales(date_from=None, date_to=None, rep=None, payment_status=None, show=None, **_):
    """
    Daily sale report (owner, 24 Nov 2026): the day's invoices AND its returns (credit notes), one row each — Date, Type,
    Invoice / Return No, Customer, Sale Person, Payment Status, Total (before discount), Discount, Discount %, Tax, Grand
    Total and the document's PDF (26 Nov 2026; a View link until then). Total − Discount + Tax + Advance Income Tax = Grand
    Total on every row: a tax invoice's Grand Total carries its GST and the 236G advance income tax. The sale (Delivered Sale
    + Awaiting Delivery, and the cards) never counts the advance income tax, as every sales report (doc_sale; owner, 26 Dec
    2026: Sales by Sale Person and this report read 12,846.32 more than Sales by Customer). A return reads in minus, so the
    totals are the net. Cards on top: Sales, Returns, the period's Settlement Discount, Net Sales, and what is Received /
    still Outstanding on the day's invoices.
    Opens on today; filters: sale person, payment status (sales only), Show sales and returns / sales only / returns only.
    """
    from apps.sales.models import CreditNote, SalesInvoice

    names = _rep_names()
    sales_too = show in (None, "", "Sales and returns", "Sales only")
    returns_too = show in (None, "", "Sales and returns", "Returns only") and not payment_status
    rows = []

    def by_delivery(inv, amount):   # Delivered Sale + Awaiting Delivery = the row's sale, a return's too
        waits = _awaiting_delivery(inv)
        return {"delivered_sale": str(Z if waits else amount), "awaiting_delivery": str(amount if waits else Z)}

    def taxes(doc, sign=1):   # the advance income tax in a column of its own, out of Tax (blank where none, as Discount %)
        adv = doc.advance_tax_total or Z
        return {"tax": str(sign * (doc.total - (doc.subtotal - doc.discount) - adv)), "advance_tax": str(sign * adv) if adv else ""}

    keep = keeps_tax()
    sold = Z
    received = pending = waiting = Z
    n_sales = n_waiting = 0
    if sales_too:
        qs = SalesInvoice.objects.filter(status__in=list(PAYMENT_STATUS)).filter(scope.invoice_q()).select_related("customer", "rep", "order__rep", "order__trip__rep", "delivery_note__trip__rep")
        qs = _window(qs, "date", date_from, date_to)
        wanted = {v: k for k, v in PAYMENT_STATUS.items()}.get(payment_status)
        if wanted:
            qs = qs.filter(status=wanted)
        for inv in qs:
            rep_id, person = _sale_person(inv)
            if rep and str(rep_id) != str(rep):
                continue
            rows.append({"date": inv.date, "type": "Sale", "invoice": inv.number, "invoice_id": str(inv.pk), "customer": inv.customer.name, "sale_person": names.get(str(rep_id), person),
                         "payment_status": PAYMENT_STATUS[inv.status], "total": str(inv.subtotal), "discount": str(inv.discount),
                         "discount_pct": _pct_off(inv.discount_pct, inv.discount, inv.subtotal),
                         **taxes(inv), "grand_total": str(inv.total), **by_delivery(inv, doc_sale(inv, keep)), "pdf": "PDF",
                         "pdf_url": f"/api/v1/invoices/{inv.pk}/pdf", "_order": 0})
            sold += doc_sale(inv, keep)
            received += inv.cash_paid
            pending += inv.balance
            n_sales += 1
            if _awaiting_delivery(inv):
                waiting += doc_sale(inv, keep)
                n_waiting += 1
    back = Z
    n_back = 0
    if returns_too:
        qs = CreditNote.objects.filter(status="posted").filter(scope.credit_q()).select_related("customer", "invoice", "invoice__rep", "invoice__order__rep", "invoice__order__trip__rep", "invoice__delivery_note__trip__rep")
        qs = _window(qs, "date", date_from, date_to)
        for cn in qs:
            rep_id, person = _sale_person(cn.invoice) if cn.invoice_id else (None, "No Sale Person")
            if rep and str(rep_id) != str(rep):
                continue
            rows.append({"date": cn.date, "type": "Return", "invoice": cn.number, "customer": cn.customer.name, "sale_person": names.get(str(rep_id), person),
                         "payment_status": f"Return of {cn.invoice.number}" if cn.invoice_id else "Return", "total": str(-cn.subtotal), "discount": str(-cn.discount),
                         "discount_pct": _pct_off(None, cn.discount, cn.subtotal),
                         **taxes(cn, -1), "grand_total": str(-cn.total), **by_delivery(cn.invoice, -doc_sale(cn, keep)), "pdf": "PDF",
                         "pdf_url": f"/api/v1/credit-notes/{cn.pk}/pdf", "_order": 1})
            back += doc_sale(cn, keep)
            n_back += 1
    rows.sort(key=lambda r: (r["date"], r.pop("_order"), r["invoice"]))
    tot = {k: sum((Decimal(r[k] or 0) for r in rows), Z) for k in ("total", "discount", "tax", "advance_tax", "grand_total", "delivered_sale", "awaiting_delivery")}
    # the period's settlement discounts, by the receipt's date, on the sale person's and payment status's bills: Net sales
    # less them, as every sales report and the income statement (owner, 26 Dec 2026)
    let_go = Z
    if sales_too:
        mine = lambda l: (not rep or str(_sale_person(l.invoice)[0]) == str(rep)) and (not wanted or l.invoice.status == wanted)  # noqa: E731
        let_go = _settled((lambda l: "all", lambda l: "", None), date_from, date_to, {}, mine).get("all", [Z])[0]
    plural = lambda n, w: f"{n} {w}{'' if n == 1 else 's'}"
    summary = [
        {"label": "Total sale", "value": str(sold), "sub": plural(n_sales, "invoice")},
        {"label": "Delivered", "value": str(sold - waiting), "sub": plural(n_sales - n_waiting, "invoice"), "tone": "success"},
        {"label": "Undelivered", "value": str(waiting), "sub": plural(n_waiting, "invoice"), "tone": "warning"},
        {"label": "Returns", "value": str(back), "sub": plural(n_back, "credit note"), "tone": "warning"},
        {"label": "Settlement discount", "value": str(let_go), "sub": "on receipts of these dates", "tone": "warning"},
        {"label": "Net sales", "value": str(sold - back - let_go), "sub": "sales less returns and settlement discount", "tone": "success"},
        {"label": "Received", "value": str(received), "sub": "on these invoices"},
        {"label": "Outstanding", "value": str(pending), "sub": "still owed on them", "tone": "danger"},
    ]
    # Discount % beside the Discount (owner, 26 Nov 2026); the last column downloads the invoice's or the return's PDF,
    # where a View link was (owner, 26 Nov 2026: "no need for view column … instead give pdf download")
    cols = ["date", "type", "invoice", "customer", "sale_person", "payment_status", "total", "discount", "discount_pct", "tax", "advance_tax", "grand_total", "delivered_sale", "awaiting_delivery", "pdf"]
    return {"columns": cols, "rows": rows, "summary": summary, "totals": {k: str(v) for k, v in tot.items()},
            "column_labels": {"invoice": "Invoice / Return No", "sale_person": "Sale Person", "payment_status": "Payment Status", "discount_pct": "Discount %",
                              "advance_tax": "Advance Income Tax", "grand_total": "Grand Total", "delivered_sale": "Delivered Sale", "awaiting_delivery": "Awaiting Delivery", "pdf": "PDF"},
            "downloads": {"pdf": {"url": "pdf_url"}},   # the number is plain text, not a link (owner, 26 Nov 2026)
            "export_columns": cols[:-1]}


DUE_WINDOWS = {"Next 7 days": 7, "Next 14 days": 14, "Next 30 days": 30}


def pending_payments(due_within="Next 7 days", pay_type=None, rep=None, customer=None, date_from=None, date_to=None, **_):
    """
    What customers still owe (owner, 24 Nov 2026: "what much pending and how much cash or credit pending ... which payments
    are due in next 7 days with option to change to 14 or 30"). Cards on top: Total, Cash and Credit pending, Overdue, and
    Due in the chosen window — over everything pending for the chosen sale person / customer / cash-or-credit. The table
    lists the invoices in the window (Next 7, 14 or 30 days from today), the Overdue ones, or All pending. Cash or credit
    is the order's own choice; a cash sale is due on its invoice day. Bills whose goods are still on the way are not
    pending yet: they have their own card and list, Awaiting Delivery (owner, 30 Dec 2026).
    """
    from apps.sales.models import SalesInvoice

    today = timezone.localdate()
    qs = SalesInvoice.objects.filter(status__in=["posted", "partially_paid", "overdue"]).filter(scope.invoice_q()).select_related(
        "customer", "rep", "order", "order__rep", "order__trip__rep", "delivery_note__trip__rep")
    if customer:
        qs = qs.filter(customer_id=customer)
    # the invoices of a day or a period (Today, Yesterday, This Week…), cards and table alike (owner, 6 Dec 2026)
    if date_from:
        qs = qs.filter(date__gte=date_from)
    if date_to:
        qs = qs.filter(date__lte=date_to)
    names = _rep_names()
    pending, waiting = [], []
    for inv in qs:
        due = inv.balance
        if due <= Decimal("0.005"):
            continue
        rep_id, person = _sale_person(inv)
        if rep and str(rep_id) != str(rep):
            continue
        kind = "Credit" if _sold_on_credit(inv) else "Cash"
        if pay_type in ("Cash", "Credit") and kind != pay_type:
            continue
        on = inv.due_date or inv.date
        days = (on - today).days
        when = "Due today" if days == 0 else (f"Due in {days} day{'' if days == 1 else 's'}" if days > 0 else f"{-days} day{'' if days == -1 else 's'} overdue")
        if inv.awaiting_delivery:
            # not overdue while the goods are on the road: the days to pay start at delivery (owner, 6 Dec 2026); and not
            # pending yet either: a receivable is a delivered bill (30 Dec 2026), these are Awaiting Delivery
            days, when = max(days, 0), "Not delivered yet"
        (waiting if inv.awaiting_delivery else pending).append({"date": inv.date, "invoice": inv.number, "customer": inv.customer.name, "sale_person": names.get(str(rep_id), person),
                        "pay_type": kind, "due_date": on, "when": when, "cash_due": str(due) if kind == "Cash" else "", "credit_due": str(due) if kind == "Credit" else "",
                        "due": str(due), "view": "View", "invoice_id": str(inv.pk), "_days": days, "_due": due, "_kind": kind})
    window = DUE_WINDOWS.get(due_within)
    if due_within == "Overdue":
        rows = [r for r in pending if r["_days"] < 0]
    elif due_within == "All pending":
        rows = pending
    elif due_within == AWAITING_SALES:
        rows = waiting
    else:
        window = window or 7
        rows = [r for r in pending if 0 <= r["_days"] <= window]
    rows.sort(key=lambda r: (r["due_date"], r["invoice"]))

    def total(rs, kind=None):
        return sum((r["_due"] for r in rs if kind is None or r["_kind"] == kind), Z)

    soon = window or 7
    summary = [
        {"label": "Total pending", "value": str(total(pending)), "count": len(pending)},
        {"label": "Cash pending", "value": str(total(pending, "Cash")), "count": sum(1 for r in pending if r["_kind"] == "Cash")},
        {"label": "Credit pending", "value": str(total(pending, "Credit")), "count": sum(1 for r in pending if r["_kind"] == "Credit")},
        {"label": "Overdue", "value": str(total([r for r in pending if r["_days"] < 0])), "count": sum(1 for r in pending if r["_days"] < 0), "tone": "danger"},
        {"label": f"Due in next {soon} days", "value": str(total([r for r in pending if 0 <= r["_days"] <= soon])), "count": sum(1 for r in pending if 0 <= r["_days"] <= soon), "tone": "warning"},
        {"label": AWAITING_SALES, "value": str(total(waiting)), "count": len(waiting), "tone": "secondary", "params": {"due_within": AWAITING_SALES}},
    ]
    for r in rows:
        for k in ("_days", "_due", "_kind"):
            r.pop(k, None)
    cols = ["date", "invoice", "customer", "sale_person", "pay_type", "due_date", "when", "cash_due", "credit_due", "due", "view"]
    return {"columns": cols, "rows": rows, "summary": summary,
            "totals": {"cash_due": str(sum((Decimal(r["cash_due"] or 0) for r in rows), Z)), "credit_due": str(sum((Decimal(r["credit_due"] or 0) for r in rows), Z)),
                       "due": str(sum((Decimal(r["due"]) for r in rows), Z))},
            "column_labels": {"invoice": "Invoice No", "sale_person": "Sale Person", "pay_type": "Cash / Credit", "due_date": "Due Date", "when": "Status",
                              "cash_due": "Cash Pending", "credit_due": "Credit Pending", "due": "Total Pending", "view": "View Invoice"},
            "links": {"invoice": {"to": "/app/sales/invoices/", "id": "invoice_id", "query": "view=1"}, "view": {"to": "/app/sales/invoices/", "id": "invoice_id", "query": "view=1"}},
            "column_styles": {"when": "danger"} if due_within == "Overdue" else {},
            "export_columns": cols[:-1]}


def _area_of():
    """
    A shop's area: its territory, else its route's territory, else the working area on the map its pin falls in
    (owner, 2 Dec 2026: "sales by territory meaning area wise … why showing no territory?" — TDN's shops carry no
    territory, but their pins sit in the working areas drawn for the reps).
    """
    from apps.partners.geofence import contains, coords, distance_m
    from apps.partners.models import GeoFence

    fences = list(GeoFence.objects.filter(is_active=True, centre_lat__isnull=False).order_by("name"))
    seen = {}

    def area(c):
        if c.pk in seen:
            return seen[c.pk]
        if c.territory_id:
            got = (str(c.territory_id), c.territory.name)
        elif c.route_id and c.route.territory_id:
            got = (str(c.route.territory_id), c.route.territory.name)
        else:
            pin = coords({"lat": c.gps_lat, "lng": c.gps_lng})
            # neighbouring areas overlap: a shop belongs to the one whose middle is nearest
            fence = min((f for f in fences if pin and contains(f, pin)), key=lambda f: distance_m((float(f.centre_lat), float(f.centre_lng)), pin), default=None)
            got = (f"fence:{fence.pk}", fence.name) if fence else ("", "(no area)")
        seen[c.pk] = got
        return got
    return area


def sales_by_territory(date_from=None, date_to=None, **_):
    area = _area_of()
    out = _group(_inv_lines(date_from, date_to).select_related("invoice__customer__territory", "invoice__customer__route__territory"), lambda l: area(l.invoice.customer)[0], lambda l: area(l.invoice.customer)[1])
    out = _with_returns(out, date_from, date_to, lambda l: area(l.credit_note.customer))
    out["column_labels"] = {**out.get("column_labels", {}), "label": "Area"}
    return out


def sales_by_route(date_from=None, date_to=None, **_):
    road = lambda c: (str(c.route_id), c.route.name if c.route_id else "(no route)")
    out = _group(_inv_lines(date_from, date_to).select_related("invoice__customer__route"), lambda l: road(l.invoice.customer)[0], lambda l: road(l.invoice.customer)[1])
    out = _with_returns(out, date_from, date_to, lambda l: road(l.credit_note.customer))
    out["column_labels"] = {**out.get("column_labels", {}), "label": "Route"}
    return out


def sales_by_period(date_from=None, date_to=None, granularity="day", **_):
    from apps.sales.models import AWAITING_DELIVERY, SalesInvoice

    qs = _window(SalesInvoice.objects.filter(status__in=["posted", "partially_paid", "paid", "overdue", "returned"]).filter(scope.invoice_q()), "date", date_from, date_to)
    trunc = TruncMonth("date") if granularity == "month" else TruncDay("date")
    waits = Q(delivery_note__status__in=AWAITING_DELIVERY)
    rows = []
    for r in qs.annotate(p=trunc).values("p").annotate(n=Count("id"), s=Sum(invoice_sale()), ws=Sum(invoice_sale(), filter=waits), t1=Sum("tax1_total"), t2=Sum("tax2_total"),
                                                       fed=Sum("fed_total"), extra=Sum("extra_tax_total"), further=Sum("further_tax_total")).order_by("p"):
        sale, waiting = r["s"] or Z, r["ws"] or Z
        rows.append({"period": r["p"].isoformat() if hasattr(r["p"], "isoformat") else str(r["p"]), "invoices": r["n"], "sales": str(sale), "delivered_sale": str(sale - waiting), "awaiting_delivery": str(waiting),
                     "tax": str(sum((r[k] or 0) for k in ("t1", "t2", "fed", "extra", "further")))})
    return {"columns": ["period", "invoices", "sales", "delivered_sale", "awaiting_delivery", "tax"], "rows": rows,
            "column_labels": {"sales": "Total Sale", "delivered_sale": "Delivered Sale", "awaiting_delivery": "Awaiting Delivery"},
            "totals": {k: str(sum((Decimal(r[k]) for r in rows), Z)) for k in ("sales", "delivered_sale", "awaiting_delivery")}}


def order_fulfilment(date_from=None, date_to=None, **_):
    from apps.sales.models import SalesOrder

    qs = _window(SalesOrder.objects.filter(scope.order_q()), "order_date", date_from, date_to)
    counts = dict(qs.values_list("status").annotate(c=Count("id")).values_list("status", "c"))
    total = sum(counts.values())
    fulfilled = counts.get("delivered", 0) + counts.get("invoiced", 0)
    rows = [{"status": k, "count": v, "pct": str((Decimal(v) / total * 100).quantize(Decimal("0.1")) if total else Z)} for k, v in sorted(counts.items())]
    return {"columns": ["status", "count", "pct"], "rows": rows, "totals": {"orders": total, "fulfilled": fulfilled, "fulfilment_rate": str((Decimal(fulfilled) / total * 100).quantize(Decimal("0.1")) if total else Z), "rejected": counts.get("rejected", 0), "cancelled": counts.get("cancelled", 0)}}


def pending_orders(**_):
    from apps.sales.models import SalesOrder

    from apps.delivery.models import units_came_back

    came_back = units_came_back()
    rows = []
    for o in SalesOrder.objects.filter(status__in=["submitted", "under_review", "on_hold", "confirmed", "on_hold_credit", "on_hold_stock", "dispatched", "partially_delivered"]).filter(scope.order_q()).select_related("customer", "rep"):
        pend = sum((l.qty_ordered + l.free_qty - l.qty_delivered - l.qty_closed - came_back.get(l.pk, Z) for l in o.lines.all()), Z)
        rows.append({"number": o.number, "date": o.order_date, "customer": o.customer.name, "rep": o.rep.name if o.rep_id else "", "status": o.status, "total": str(o.total), "qty_pending": str(pend), "age_days": (timezone.localdate() - o.order_date).days, "hold_reason": o.hold_reason})
    return {"columns": ["number", "date", "customer", "rep", "status", "total", "qty_pending", "age_days"], "rows": rows, "totals": {"count": len(rows), "total": str(sum((Decimal(r["total"]) for r in rows), Z))}}


def dispatched_not_delivered(**_):
    from apps.sales.models import SalesOrder

    rows = [{"number": o.number, "customer": o.customer.name, "trip": o.trip.number if o.trip_id else "", "driver": o.trip.driver.name if o.trip_id and o.trip.driver_id else "", "dispatched_at": o.dispatched_at, "total": str(o.total)} for o in SalesOrder.objects.filter(status__in=["dispatched", "partially_delivered"]).filter(scope.order_q()).select_related("customer", "trip", "trip__driver")]
    return {"columns": ["number", "customer", "trip", "driver", "dispatched_at", "total"], "rows": rows, "totals": {"count": len(rows), "value": str(sum((Decimal(r["total"]) for r in rows), Z))}}


def rejected_orders(date_from=None, date_to=None, **_):
    from apps.sales.models import SalesOrder

    qs = _window(SalesOrder.objects.filter(status__in=["rejected", "cancelled"]).filter(scope.order_q()), "order_date", date_from, date_to).select_related("customer", "rep")
    rows = [{"number": o.number, "date": o.order_date, "customer": o.customer.name, "rep": o.rep.name if o.rep_id else "", "status": o.status, "reason": o.rejection_reason, "total": str(o.total)} for o in qs]
    return {"columns": ["number", "date", "customer", "rep", "status", "reason", "total"], "rows": rows, "totals": {"count": len(rows), "total": str(sum((Decimal(r["total"]) for r in rows), Z))}}


def customer_rejections(date_from=None, date_to=None, at_least=None, blocked=None, **_):
    """
    The customers who refuse their orders, most first (owner, 17 Dec 2026: "poor customer report or better wording";
    22 Dec 2026: part refusals and cancels at the customer's request too, and who is blocked). For the orders they gave in
    these dates: how many they refused whole, how many they took only part of, how many they cancelled, what the whole
    refusals were worth, the last one and its reason. An order the office itself turned down or cancelled is in none of
    them. Blocked is today's standing (apps/sales/refusals.py).
    """
    from apps.partners.models import Customer
    from apps.sales import refusals
    from apps.sales.models import SalesOrder

    hist = refusals.history()
    every = {e["order_id"] for h in hist.values() for k in ("full", "part", "cancelled") for e in h[k]}
    window = lambda qs: _window(qs.filter(scope.order_q()), "order_date", date_from, date_to)
    seen = {o.pk: o for o in window(SalesOrder.objects.filter(pk__in=every)).select_related("rep")}
    least = int(at_least or 1)
    customers = Customer.objects.in_bulk([c for c, h in hist.items() if any(e["order_id"] in seen for k in ("full", "part", "cancelled") for e in h[k])])
    picked = {}
    for c, h in hist.items():
        if c not in customers:
            continue
        mine = {k: [seen[e["order_id"]] for e in h[k] if e["order_id"] in seen] for k in ("full", "part", "cancelled")}
        if len(mine["full"]) + len(mine["part"]) < least and not (least == 1 and mine["cancelled"]):
            continue
        standing = refusals.standing(customers[c], h)
        if blocked and not standing["blocked"]:
            continue
        picked[c] = (mine, standing)
    given, kept = defaultdict(int), defaultdict(int)
    # orders the customer gave: an order the office itself cancelled is not one of them, a cancel they asked for is
    for c, status in window(SalesOrder.objects.filter(customer_id__in=list(picked))).exclude(status__in=["draft", "cancelled"]).values_list("customer_id", "status"):
        given[c] += 1
        kept[c] += status in ("delivered", "partially_delivered", "invoiced", "returned")
    for c, (mine, _s) in picked.items():
        given[c] += len(mine["cancelled"])
    rows = []
    for c, (mine, standing) in picked.items():
        cust = customers[c]
        refused = sorted(mine["full"] + mine["part"], key=lambda o: (o.order_date, o.created_at), reverse=True)
        last = refused[0] if refused else max(mine["cancelled"], key=lambda o: (o.order_date, o.created_at))
        why = last.rejection_reason.partition(": ")[2] or last.rejection_reason if last in mine["full"] or last in mine["cancelled"] else "Took part of the order"
        n = len(refused)
        rows.append({"customer": cust.name, "customer_id": str(c), "phone": cust.phone, "sale_person": last.rep.name if last.rep_id else "",
                     "orders": given[c], "delivered_orders": kept[c], "rejected": len(mine["full"]), "part_refused": len(mine["part"]),
                     "cancelled": len(mine["cancelled"]), "rejected_pct": f"{Decimal(n) * 100 / given[c]:.1f}" if given[c] else "0.0",
                     "rejected_value": str(sum((o.total for o in mine["full"]), Z).quantize(Decimal("0.01"))), "last_rejected": last.order_date,
                     "last_order": last.number, "last_order_id": str(last.pk), "last_reason": why, "blocked": "Blocked" if standing["blocked"] else "",
                     "rejected_orders": ", ".join(o.number for o in refused + mine["cancelled"])})
    rows.sort(key=lambda r: (r["blocked"] != "Blocked", -(r["rejected"] + r["part_refused"]), -Decimal(r["rejected_value"])))
    total = lambda k: sum((Decimal(str(r[k])) for r in rows), Z)
    orders, n = int(total("orders")), int(total("rejected") + total("part_refused"))
    return {"columns": ["customer", "phone", "sale_person", "orders", "delivered_orders", "rejected", "part_refused", "cancelled", "rejected_pct", "rejected_value",
                        "last_rejected", "last_order", "last_reason", "blocked", "rejected_orders"],
            "column_labels": {"delivered_orders": "Delivered", "rejected": "Full Refusals", "part_refused": "Part Refusals", "cancelled": "Customer Cancelled",
                              "rejected_pct": "Refused %", "rejected_value": "Full Refusals Value", "last_rejected": "Last (Order Date)", "blocked": "New Orders",
                              "rejected_orders": "Orders"},
            "links": {"customer": {"to": "/app/customers/", "id": "customer_id"}, "last_order": {"to": "/app/sales/orders/", "id": "last_order_id"}},
            "rows": rows, "totals": {"orders": orders, "delivered_orders": int(total("delivered_orders")), "rejected": int(total("rejected")),
                                     "part_refused": int(total("part_refused")), "cancelled": int(total("cancelled")),
                                     "rejected_pct": f"{Decimal(n) * 100 / orders:.1f}" if orders else "0.0", "rejected_value": str(total("rejected_value")),
                                     "blocked": sum(1 for r in rows if r["blocked"])}}


def scheme_cost(date_from=None, date_to=None, **_):
    from apps.sales.models import SalesOrderLine

    qs = _window(SalesOrderLine.objects.exclude(order__status__in=["cancelled", "rejected"]).filter(scope.order_q("order__")), "order__order_date", date_from, date_to).exclude(scheme_names=[])
    out = defaultdict(lambda: {"discount": Z, "free_qty": Z, "lines": 0})
    for l in qs:
        for n in l.scheme_names or ["(scheme)"]:
            out[n]["discount"] += l.scheme_discount
            out[n]["free_qty"] += l.free_qty
            out[n]["lines"] += 1
    rows = [{"scheme": k, **{kk: str(vv) for kk, vv in v.items()}} for k, v in out.items()]
    return {"columns": ["scheme", "discount", "free_qty", "lines"], "rows": rows, "totals": {"discount": str(sum((v["discount"] for v in out.values()), Z))}}


# --------------------------------------------------------------------- purchasing
def _supplier_returns(date_from=None, date_to=None, supplier=None):
    """Goods sent back to suppliers in the window: posted stock returns (a claim-only debit note moves no goods)."""
    from apps.purchasing.models import PurchaseReturn

    qs = _window(PurchaseReturn.objects.filter(status="posted", is_debit_note_only=False), "date", date_from, date_to).select_related("supplier")
    return qs.filter(supplier_id=supplier) if supplier else qs


def purchase_register(date_from=None, date_to=None, supplier=None, **_):
    """Bills, and the goods sent back (owner, 30 Dec 2026) as minus rows: the total is what was bought and kept."""
    from apps.purchasing.models import PurchaseBill

    qs = _window(PurchaseBill.objects.exclude(status="cancelled"), "bill_date", date_from, date_to).select_related("supplier")
    if supplier:
        qs = qs.filter(supplier_id=supplier)
    rows = [{"type": "Bill", "number": b.number, "date": b.bill_date, "supplier": b.supplier.name, "supplier_invoice": b.supplier_invoice_no, "subtotal": str(b.subtotal), "tax1": str(b.tax1_total), "tax2": str(b.tax2_total), "total": str(b.total), "paid": str(b.paid_amount), "status": b.status} for b in qs]
    rows += [{"type": "Purchase Return", "number": r.number, "date": r.date, "supplier": r.supplier.name, "supplier_invoice": "", "subtotal": str(-r.total), "tax1": "0", "tax2": "0", "total": str(-r.total), "paid": "", "status": r.status}
             for r in _supplier_returns(date_from, date_to, supplier)]
    rows.sort(key=lambda r: (r["date"], r["number"]))
    bills = sum((Decimal(r["total"]) for r in rows if r["type"] == "Bill"), Z)
    returned = -sum((Decimal(r["total"]) for r in rows if r["type"] != "Bill"), Z)
    return {"columns": ["type", "number", "date", "supplier", "supplier_invoice", "subtotal", "tax1", "tax2", "total", "paid", "status"], "rows": rows,
            "totals": {"subtotal": str(sum((Decimal(r["subtotal"]) for r in rows), Z)), "total": str(bills - returned)},
            "summary": [{"label": "Bills", "value": str(bills), "tone": "primary"}, {"label": "Purchase Returns", "value": str(returned), "tone": "danger"},
                        {"label": "Net Purchases", "value": str(bills - returned), "tone": "success"}]}


def grn_register(date_from=None, date_to=None, **_):
    from apps.purchasing.models import GoodsReceipt

    qs = _window(GoodsReceipt.objects.exclude(status="cancelled"), "date", date_from, date_to).select_related("supplier", "warehouse", "po")
    rows = [{"number": g.number, "date": g.date, "supplier": g.supplier.name, "warehouse": g.warehouse.name, "po": g.po.number if g.po_id else "", "value": str(g.total_value), "status": g.status, "billed": g.billed} for g in qs]
    return {"columns": ["number", "date", "supplier", "warehouse", "po", "value", "status", "billed"], "rows": rows, "totals": {"value": str(sum((Decimal(r["value"]) for r in rows), Z))}}


def receipts_by_item(date_from=None, date_to=None, supplier=None, **_):
    """
    What we bought and what actually arrived, item by item: ordered, received, rejected, still due — in boxes and
    in units — and where the goods were put away. This is the report that answers "how many boxes came in".
    """
    from apps.purchasing.models import GoodsReceiptLine, PurchaseOrderLine

    lines = _window(PurchaseOrderLine.objects.filter(po__deleted_at__isnull=True).exclude(po__status__in=["draft", "cancelled"]), "po__date", date_from, date_to).select_related(
        "po", "po__supplier", "po__warehouse", "variant", "variant__product"
    )
    if supplier:
        lines = lines.filter(po__supplier_id=supplier)
    received = {}
    for g in GoodsReceiptLine.objects.filter(po_line__in=lines, grn__status="posted").select_related("grn", "bin", "bin__warehouse"):
        agg = received.setdefault(g.po_line_id, {"damaged": Z, "short": Z, "where": set(), "reasons": set()})
        agg["damaged"] += g.qty_damaged
        agg["short"] += g.qty_short
        if g.bin_id:
            agg["where"].add(f"{g.bin.warehouse.code} / {g.bin.code}")
        if g.reject_reason:
            agg["reasons"].add(g.reject_reason)
    # older receipts are not tied to their order line: theirs go on it by product (16 Dec 2026)
    untied = {(g["grn__po_id"], g["variant_id"]): g["s"] for g in GoodsReceiptLine.objects.filter(
        grn__status="posted", po_line__isnull=True, grn__po_id__in={l.po_id for l in lines}).order_by().values("grn__po_id", "variant_id").annotate(s=Sum("qty_accepted"))}
    rows = []
    for l in lines:
        product = l.variant.product
        per = product.packing or 1
        agg = received.get(l.pk, {"damaged": Z, "short": Z, "where": set(), "reasons": set()})
        got = l.qty_received + untied.pop((l.po_id, l.variant_id), Z)
        ordered_box, ordered_loose = boxes_loose(l.qty_ordered, per)
        got_box, got_loose = boxes_loose(got, per)
        rows.append({
            "po": l.po.number, "date": l.po.date, "supplier": l.po.supplier.name, "warehouse": l.po.warehouse.name,
            "item_code": product.item_code, "upc": product.upc, "sku": l.variant.sku, "name": l.variant.name,
            "per_box": str(per),
            "ordered_boxes": ordered_box, "ordered_loose": ordered_loose, "ordered_units": str(l.qty_ordered),
            "received_boxes": got_box, "received_loose": got_loose, "received_units": str(got),
            "rejected": str(agg["damaged"]), "not_received": str(agg["short"]),
            "pending_units": str(Z if l.closed else max(l.qty_ordered - got, Z)), "closed": l.closed,
            "placed_in": ", ".join(sorted(agg["where"])) or l.po.warehouse.code,
            "reason": "; ".join(sorted(agg["reasons"])),
        })
    return {
        "columns": ["po", "date", "supplier", "warehouse", "item_code", "upc", "sku", "name", "per_box",
                    "ordered_boxes", "ordered_loose", "ordered_units", "received_boxes", "received_loose", "received_units",
                    "rejected", "not_received", "pending_units", "closed", "placed_in", "reason"],
        "rows": rows,
        "totals": {
            "ordered_units": str(sum((Decimal(r["ordered_units"]) for r in rows), Z)),
            "received_units": str(sum((Decimal(r["received_units"]) for r in rows), Z)),
            "rejected": str(sum((Decimal(r["rejected"]) for r in rows), Z)),
            "not_received": str(sum((Decimal(r["not_received"]) for r in rows), Z)),
        },
    }


def purchases_by_supplier(date_from=None, date_to=None, **_):
    from apps.purchasing.models import PurchaseBill

    qs = _window(PurchaseBill.objects.filter(status__in=["posted", "partially_paid", "paid"]), "bill_date", date_from, date_to)
    # goods sent back come off what was bought (owner, 30 Dec 2026); Outstanding is the bills', which the returns are already on
    back = {r["supplier__name"]: r["t"] for r in _supplier_returns(date_from, date_to).values("supplier__name").annotate(t=Sum("total"))}
    rows = []
    for r in qs.values("supplier__name").annotate(n=Count("id"), t=Sum("total"), p=Sum("paid_amount")).order_by("-t"):
        ret = back.pop(r["supplier__name"], None) or Z
        rows.append({"supplier": r["supplier__name"], "bills": r["n"], "total": str(r["t"] or 0), "returns": str(ret), "net": str((r["t"] or 0) - ret), "paid": str(r["p"] or 0), "outstanding": str((r["t"] or 0) - (r["p"] or 0))})
    rows += [{"supplier": name, "bills": 0, "total": "0", "returns": str(t), "net": str(-t), "paid": "0", "outstanding": "0"} for name, t in sorted(back.items())]
    return {"columns": ["supplier", "bills", "total", "returns", "net", "paid", "outstanding"], "rows": rows,
            "column_labels": {"total": "Bills Total", "returns": "Purchase Returns", "net": "Net Purchases"},
            "totals": {k: str(sum((Decimal(r[k]) for r in rows), Z)) for k in ("total", "returns", "net", "paid", "outstanding")}}


def pending_pos(**_):
    from apps.purchasing.models import PurchaseOrder

    rows = []
    for po in PurchaseOrder.objects.filter(status__in=["sent", "partially_received"]).select_related("supplier"):
        pend = sum((l.qty_ordered - l.qty_received for l in po.lines.all()), Z)
        rows.append({"number": po.number, "date": po.date, "expected": po.expected_date, "supplier": po.supplier.name, "status": po.status, "total": str(po.total), "qty_pending": str(pend), "age_days": (timezone.localdate() - po.date).days})
    return {"columns": ["number", "date", "expected", "supplier", "status", "total", "qty_pending", "age_days"], "rows": rows, "totals": {"count": len(rows)}}


def price_variance(date_from=None, date_to=None, **_):
    from apps.accounting.models import GL_LIVE, JournalLine

    qs = _window(JournalLine.objects.filter(account__code="5-01-002-0001", entry__status__in=GL_LIVE), "entry__date", date_from, date_to).select_related("entry")
    rows = [{"date": l.entry.date, "journal": l.entry.number, "source": l.entry.source_number, "variance": str(l.debit - l.credit)} for l in qs]
    return {"columns": ["date", "journal", "source", "variance"], "rows": rows, "totals": {"variance": str(sum((Decimal(r["variance"]) for r in rows), Z))}}


def returns_to_supplier(date_from=None, date_to=None, **_):
    from apps.purchasing.models import PurchaseReturn

    qs = _window(PurchaseReturn.objects.filter(status="posted"), "date", date_from, date_to).select_related("supplier", "warehouse", "reason_code", "journal").annotate(pcs=Sum("lines__qty"))
    rows = [{"number": r.number, "date": r.date, "supplier": r.supplier.name, "warehouse": r.warehouse.name, "kind": "Claim Only" if r.is_debit_note_only else "Stock Return",
             "reason": " - ".join(x for x in (r.reason_code.name if r.reason_code_id else "", r.reason) if x), "qty": str(Z if r.is_debit_note_only else (r.pcs or Z)),
             "total": str(r.total), "journal": r.journal.number if r.journal_id else ""} for r in qs]
    return {"columns": ["number", "date", "supplier", "warehouse", "kind", "reason", "qty", "total", "journal"], "rows": rows, "column_labels": {"qty": "Pieces", "total": "Amount"},
            "totals": {"qty": str(sum((Decimal(r["qty"]) for r in rows), Z)), "total": str(sum((Decimal(r["total"]) for r in rows), Z))}}


# ---------------------------------------------------------------------- inventory
def stock_summary(warehouse=None, **_):
    """
    Per warehouse × product × batch: in stock, reserved, available, issued and awaiting delivery, delivered. Issued, Awaiting
    Delivery is the delivery notes' (owner, 14 Dec 2026): the orders' count left out every order issued with no trip yet, and
    gave each batch row its product's whole figure. A row with nothing left but goods still to deliver stays in the list.
    """
    from apps.delivery.awaiting import by_level
    from apps.inventory.models import StockLevel
    from apps.sales.models import SalesOrderLine

    waiting = by_level(warehouse=warehouse)
    qs = StockLevel.objects.select_related("variant", "variant__product", "warehouse", "batch").filter(Q(qty_on_hand__gt=0) | Q(qty_reserved__gt=0) | Q(pk__in=list(waiting)))
    if warehouse:
        qs = qs.filter(warehouse_id=warehouse)
    out_statuses = ["dispatched", "partially_delivered", "delivered", "invoiced", "returned"]
    delivered = {r["variant_id"]: r["dl"] or 0 for r in SalesOrderLine.objects.filter(order__status__in=out_statuses).values("variant_id").annotate(dl=Sum("qty_delivered"))}
    rows = []
    for lv in qs.order_by("variant__name", "warehouse__name"):
        product = lv.variant.product
        box, loose = boxes_loose(lv.qty_on_hand, product.packing)
        rows.append({"warehouse": lv.warehouse.name, "item_code": product.item_code, "upc": product.upc, "sku": lv.variant.sku, "name": lv.variant.name, "batch": lv.batch.batch_no if lv.batch else "", "expiry": lv.batch.expiry_date if lv.batch else None, "per_box": str(product.packing or 1), "boxes": box, "loose": loose, "in_stock": str(lv.qty_on_hand), "reserved": str(lv.qty_reserved), "available": str(lv.qty_on_hand - lv.qty_reserved), "dispatched": str(waiting.get(lv.pk, Decimal("0"))), "delivered": str(delivered.get(lv.variant_id, 0)), "avg_cost": str(lv.variant.avg_cost), "value": str((lv.qty_on_hand * (lv.variant.avg_cost or lv.variant.cost_price)).quantize(Decimal("0.0001"))),
                     "variant_id": str(lv.variant_id), "warehouse_id": str(lv.warehouse_id), "batch_key": str(lv.batch_id) if lv.batch_id else "none"})
    return {"columns": ["warehouse", "item_code", "upc", "sku", "name", "batch", "expiry", "per_box", "boxes", "loose", "in_stock", "reserved", "available", "dispatched", "delivered", "avg_cost", "value"], "rows": rows,
            "totals": {"value": str(sum((Decimal(r["value"]) for r in rows), Z)), "dispatched": str(sum((Decimal(r["dispatched"]) for r in rows), Z))},
            "column_labels": {"dispatched": "Issued, Awaiting Delivery"},
            "popups": {"dispatched": {"kind": "awaiting_delivery", "params": {"variant": "variant_id", "warehouse": "warehouse_id", "batch": "batch_key"}}}}


def _movement_invoices(moves):
    """The invoice behind each stock movement (owner, 2 Jan 2027: "Stock ledger give column for invoice number as well"): a sale,
    its return at the door or an issue reversed, the delivery note's bill; a sales return, the bill it came back on; a goods
    receipt or a return to the supplier, the supplier's invoice number. Old trip-level moves find their note by the order or
    note number they name."""
    import re

    from apps.delivery.models import DeliveryNote
    from apps.purchasing.models import GoodsReceipt, PurchaseBill, PurchaseReturn
    from apps.sales.models import CreditNote, SalesInvoice

    ids = defaultdict(set)
    for m in moves:
        if m.reference_id:
            ids[m.reference_type].add(m.reference_id)
    bill = {}   # delivery note id → its bill's number, a live bill before a cancelled one
    def bills_of(notes):
        for dn_id, number, status in SalesInvoice.objects.filter(delivery_note_id__in=list(notes)).values_list("delivery_note_id", "number", "status"):
            if str(dn_id) not in bill or status != "cancelled":
                bill[str(dn_id)] = number
    notes = set(ids["DeliveryNote"])
    trip_dn, by_number = {}, {}
    if ids["DeliveryTrip"]:
        for dn_id, trip_id, order_no, dn_no in DeliveryNote.objects.filter(trip_id__in=list(ids["DeliveryTrip"])).values_list("pk", "trip_id", "order__number", "number"):
            trip_dn[(str(trip_id), order_no)] = str(dn_id)
            by_number[dn_no] = str(dn_id)
            notes.add(str(dn_id))
    bills_of(notes)
    cn_bill = dict((str(k), v) for k, v in CreditNote.objects.filter(pk__in=list(ids["CreditNote"])).exclude(invoice=None).values_list("pk", "invoice__number"))
    # a receipt saved before it kept the supplier's invoice number (2 Jan 2027) has it on its bill
    grn_ids = set(ids["GoodsReceipt"]) | {str(g) for g in PurchaseReturn.objects.filter(pk__in=list(ids["PurchaseReturn"])).values_list("grn_id", flat=True) if g}
    on_bill = {}
    for g, no in PurchaseBill.grns.through.objects.filter(goodsreceipt_id__in=list(grn_ids)).exclude(purchasebill__status="cancelled").values_list("goodsreceipt_id", "purchasebill__supplier_invoice_no"):
        if no:
            on_bill.setdefault(str(g), no)
    grn_inv = {str(k): v or on_bill.get(str(k), "") for k, v in GoodsReceipt.objects.filter(pk__in=list(grn_ids)).values_list("pk", "supplier_invoice_no")}
    pr_inv = {str(k): grn_inv.get(str(g), "") for k, g in PurchaseReturn.objects.filter(pk__in=list(ids["PurchaseReturn"])).values_list("pk", "grn_id")}
    out = {}
    for m in moves:
        ref, kind = m.reference_id, m.reference_type
        if kind == "DeliveryNote":
            out[m.pk] = bill.get(ref, "")
        elif kind == "CreditNote":
            out[m.pk] = cn_bill.get(ref, "")
        elif kind == "GoodsReceipt":
            out[m.pk] = grn_inv.get(ref, "")
        elif kind == "PurchaseReturn":
            out[m.pk] = pr_inv.get(ref, "")
        elif kind == "DeliveryTrip":
            order = re.search(r"Order (\S+)", m.note or "")
            named = re.search(r"from (\S+)", m.note or "")
            dn = trip_dn.get((ref, order.group(1))) if order else by_number.get(named.group(1)) if named else None
            out[m.pk] = bill.get(dn, "") if dn else ""
    return out


def stock_ledger(variant=None, warehouse=None, date_from=None, date_to=None, type=None, **_):
    """
    Every stock movement, oldest first, with the item's running balance (owner, 7 Dec 2026: "Stock Ledger report hid. show
    that and move to all reports" — the side menu's Stock ledger page, here now). With no product picked it is every item,
    each row's balance that item's own in the warehouses shown. Type narrows the rows, never the balance. Every movement is
    listed: it stopped at 5,000 and its totals with it, and TDN had 8,275 — the newest were missing (16 Dec 2026).

    One product, every warehouse and type: the totals also say what Sales by product sold in these dates and how much more
    went out, and that figure opens the orders behind it with the reason of each (owner, 16 Dec 2026, see out_vs_sold).
    """
    from apps.inventory.models import StockMovement

    from .out_vs_sold import explain

    names = dict(StockMovement.TYPES)
    want = str(type or "").strip().lower()
    want = next((code for code, name in StockMovement.TYPES if want in (code, name.lower())), None) if want else None
    qs = StockMovement.objects.select_related("variant__product", "warehouse", "batch", "performed_by").order_by("occurred_at", "created_at")
    if variant:
        qs = qs.filter(variant_id=variant)
    if warehouse:
        qs = qs.filter(warehouse_id=warehouse)
    bal = defaultdict(lambda: Z)
    if date_from:
        for r in qs.filter(occurred_at__date__lt=date_from).order_by().values("variant_id").annotate(s=Sum("qty")):
            bal[r["variant_id"]] = r["s"] or Z
        qs = qs.filter(occurred_at__date__gte=date_from)
    if date_to:
        qs = qs.filter(occurred_at__date__lte=date_to)
    opening = sum(bal.values(), Z)
    rows, qty_in, qty_out, value = [], Z, Z, Z
    qs = list(qs)
    invoice_of = _movement_invoices([m for m in qs if not want or m.movement_type == want])
    for m in qs:
        bal[m.variant_id] += m.qty
        if want and m.movement_type != want:
            continue
        worth = (abs(m.qty) * m.unit_cost).quantize(Decimal("0.01"))
        qty_in += m.qty if m.qty > 0 else Z
        qty_out += -m.qty if m.qty < 0 else Z
        value += worth
        code = _product_cell(m.variant)
        rows.append({"date": m.occurred_at, "warehouse": m.warehouse.name, "name": code["product"], "item_code": code["item_code"], "upc": code["upc"], "codes": code["codes"],
                     "batch": m.batch.batch_no if m.batch else "", "type": names.get(m.movement_type, m.movement_type), "reference": m.reference_number,
                     "invoice": invoice_of.get(m.pk, ""), "qty_in": str(m.qty if m.qty > 0 else Z), "qty_out": str(-m.qty if m.qty < 0 else Z), "unit_cost": str(m.unit_cost), "value": str(worth),
                     "balance": str(bal[m.variant_id]), "by": m.performed_by.full_name if m.performed_by else ""})
    # no SKU (the item code is the same), and the Item Code and UPC under the product's name (owner, 13 Dec 2026); a file
    # keeps them as columns of their own, as Stock ageing does
    cols = ["date", "warehouse", "name", "batch", "type", "reference", "invoice", "qty_in", "qty_out", "unit_cost", "value", "balance", "by"]
    totals = {"opening": str(opening), "qty_in": str(qty_in), "qty_out": str(qty_out), "value": str(value), "closing": str(sum(bal.values(), Z))}
    more = {}
    if variant and not warehouse and not want:
        more["out_vs_sold"] = tie = explain(variant, date_from, date_to)
        totals.update({"qty_sold": tie["sold"], "out_not_sold": tie["difference"]})
    return {"columns": cols, "export_columns": [*cols[:3], "item_code", "upc", *cols[3:]], "notes": {"name": "codes"}, "column_styles": {"name": "bold"},
            "column_labels": {"name": "Product Name", "item_code": "Item Code", "upc": "UPC", "invoice": "Invoice No", "qty_sold": "Sold (Sales By Product)", "out_not_sold": "Out, Not Sold"},
            "text_columns": ["item_code", "upc", "batch", "invoice"], "rows": rows, "totals": totals, **more}


COUNT_SHOW = {"Lower Than Qty": "lower", "Extra": "extra", "Not Counted": "not_counted", "Matched": "matched"}
COUNT_RESULT = {"lower": "Lower Than Qty", "extra": "Extra", "not_counted": "Not Counted", "matched": "Matched"}


def stock_count_result(count=None, show=None, **_):
    """
    A finished stock count, item by item (owner, 30 Dec 2026: "once stock count is done, it should tell me what is
    lower than qty and which items are extra"): the software's Qty when the item was counted, what was counted, the
    difference and its worth at D.P. Not Counted is an item the software holds there that nobody scanned. Issued,
    Awaiting Delivery is beside it: goods issued but still waiting for the van are counted on the shelf and read as Extra.
    With no count picked, the last one finished.
    """
    from apps.inventory.models import StockCount

    counts = StockCount.objects.filter(status="finished").select_related("warehouse")
    c = counts.filter(pk=count).first() if count else counts.order_by("-finished_at").first()
    cols = ["name", "result", "system_qty", "counted_qty", "difference_qty", "awaiting", "value", "by", "counted_at", "note"]
    labels = {"name": "Product Name", "result": "Result", "system_qty": "Qty (Software)", "counted_qty": "Counted", "difference_qty": "Difference",
              "awaiting": "Issued, Awaiting Delivery", "value": "Difference Value (D.P)", "by": "Counted By", "counted_at": "Counted At", "note": "Note",
              "item_code": "Item Code", "upc": "UPC"}
    if c is None:
        return {"title": "Stock count result", "columns": cols, "rows": [], "totals": {}, "column_labels": labels}
    want = COUNT_SHOW.get(str(show or "").strip())
    groups = {k: {"products": 0, "qty": Z} for k in COUNT_RESULT}
    rows = []
    for l in c.lines.select_related("variant__product", "counted_by"):
        system = l.system_qty
        if l.counted_qty is None:
            key, diff = "not_counted", -system
        else:
            diff = l.counted_qty - system
            key = "lower" if diff < 0 else "extra" if diff > 0 else "matched"
        groups[key]["products"] += 1
        groups[key]["qty"] += abs(diff) if key != "matched" else l.counted_qty
        if want and key != want:
            continue
        code = _product_cell(l.variant)
        dp = l.variant.cost_price or Z
        rows.append({"name": code["product"], "item_code": code["item_code"], "upc": code["upc"], "codes": code["codes"], "result": COUNT_RESULT[key], "_key": key,
                     "system_qty": str(system), "counted_qty": "" if l.counted_qty is None else str(l.counted_qty), "difference_qty": str(diff),
                     "awaiting": str(l.awaiting_qty or Z), "value": str((diff * dp).quantize(Decimal("0.01"))),
                     "by": l.counted_by.full_name if l.counted_by_id else "", "counted_at": l.counted_at, "note": l.note,
                     "variant_id": str(l.variant_id), "warehouse_id": str(c.warehouse_id)})
    # the extras first, then the shortages, then what nobody counted (short too), then the matches (owner, 30 Dec 2026:
    # "order by extra, then less, then match"); the biggest difference on top in each
    order = ["extra", "lower", "not_counted", "matched"]
    rows.sort(key=lambda r: (order.index(r["_key"]), Decimal(r["difference_qty"]) if r["_key"] == "lower" else -abs(Decimal(r["difference_qty"])), r["name"].lower()))
    for r in rows:
        del r["_key"]
    totals = {"system_qty": str(sum((Decimal(r["system_qty"]) for r in rows), Z)), "counted_qty": str(sum((Decimal(r["counted_qty"] or 0) for r in rows), Z)),
              "difference_qty": str(sum((Decimal(r["difference_qty"]) for r in rows), Z)), "value": str(sum((Decimal(r["value"]) for r in rows), Z))}
    tone = {"lower": "danger", "extra": "warning", "not_counted": "secondary", "matched": "success"}
    icon = {"lower": "ti-arrow-down", "extra": "ti-arrow-up", "not_counted": "ti-question-mark", "matched": "ti-check"}
    summary = [{"label": COUNT_RESULT[k], "value": str(g["qty"]), "qty": True, "sub": f"{g['products']} product{'' if g['products'] == 1 else 's'}", "tone": tone[k], "icon": icon[k],
                "params": {"show": COUNT_RESULT[k]}} for k, g in groups.items()]
    when = timezone.localtime(c.finished_at).strftime("%d/%m/%Y %H:%M") if c.finished_at else ""
    return {"title_suffix": f"{c.number} · {c.warehouse.name} · {when}", "columns": cols, "export_columns": ["name", "item_code", "upc", *cols[1:]],
            "rows": rows, "totals": totals, "summary": summary, "column_labels": labels, "notes": {"name": "codes"},
            # the Difference in the PDF: bold red when short, yellow when extra, green when it matches (owner, 30 Dec 2026)
            "column_styles": {"name": "bold", "difference_qty": "sign"},
            "text_columns": ["item_code", "upc", "note", "result"], "popups": {"awaiting": {"kind": "awaiting_delivery", "params": {"variant": "variant_id", "warehouse": "warehouse_id"}}},
            "action": {"label": f"Open {c.number}", "to": f"/app/inventory/counts/{c.pk}", "icon": "ti-scan"}}


def movement_summary(date_from=None, date_to=None, warehouse=None, **_):
    from apps.inventory.models import StockMovement

    qs = _window(StockMovement.objects.all(), "occurred_at__date", date_from, date_to)
    if warehouse:
        qs = qs.filter(warehouse_id=warehouse)
    rows = [{"type": r["movement_type"], "count": r["n"], "qty": str(r["q"] or 0), "value": str(r["v"] or 0)} for r in qs.values("movement_type").annotate(n=Count("id"), q=Sum("qty"), v=Sum(F("qty") * F("unit_cost"))).order_by("movement_type")]
    return {"columns": ["type", "count", "qty", "value"], "rows": rows, "totals": {}}


def stock_valuation(warehouse=None, **_):
    """
    The stock on hand at its D.P, its T.P and its R.P (owner, 27 Nov 2026: "inventory valuation. give me in DP, TP and RP
    value"): one row per item and warehouse, the batches added up, with each price and the value at it. What the books
    carry (the moving average cost) is Inventory valuation vs GL.
    """
    from apps.inventory.models import StockLevel

    qs = StockLevel.objects.filter(qty_on_hand__gt=0).select_related("variant__product__brand", "warehouse")
    if warehouse:
        qs = qs.filter(warehouse_id=warehouse)
    by = {}
    for lv in qs:
        k = (lv.warehouse_id, lv.variant_id)
        if k not in by:
            v, p = lv.variant, lv.variant.product
            by[k] = {"warehouse": lv.warehouse.name, "label": v.name, "item_code": p.item_code, "brand": p.brand.name if p.brand_id else "",
                     "codes": " · ".join(x for x in (f"Item Code: {p.item_code}" if p.item_code else "", f"UPC: {p.upc}" if p.upc else "") if x),
                     "qty": Z, "dp": v.cost_price or Z, "tp": v.sale_price or Z, "rp": v.retail_price or Z, "status": _active_tag(v)}
        by[k]["qty"] += lv.qty_on_hand
    # every product, even one with nothing in stock (owner, 11 Dec 2026: "show all product even they are 0"), the inactive
    # ones too, tagged ("also show inactive as well with tag"): a product with no stock where the report looks is a row of
    # its own at 0, under the warehouse picked — or the company's only warehouse — and with no warehouse named when there
    # are several
    from apps.catalog.models import ProductVariant
    from apps.inventory.models import Warehouse

    held = {vid for _, vid in by}
    named = Warehouse.objects.filter(pk=warehouse).first() if warehouse else None
    if named is None and not warehouse:
        only = list(Warehouse.objects.filter(is_active=True)[:2])
        named = only[0] if len(only) == 1 else None
    for v in ProductVariant.objects.exclude(pk__in=held).select_related("product__brand"):
        p = v.product
        by[(named.pk if named else None, v.pk)] = {"warehouse": named.name if named else "", "label": v.name, "item_code": p.item_code, "brand": p.brand.name if p.brand_id else "",
                                                   "codes": " · ".join(x for x in (f"Item Code: {p.item_code}" if p.item_code else "", f"UPC: {p.upc}" if p.upc else "") if x),
                                                   "qty": Z, "dp": v.cost_price or Z, "tp": v.sale_price or Z, "rp": v.retail_price or Z, "status": _active_tag(v)}
    rows, tot = [], {"qty": Z, "dp_value": Z, "tp_value": Z, "rp_value": Z}
    for r in by.values():
        q = r["qty"]
        vals = {"dp_value": (q * r["dp"]).quantize(Decimal("0.01")), "tp_value": (q * r["tp"]).quantize(Decimal("0.01")), "rp_value": (q * r["rp"]).quantize(Decimal("0.01"))}
        for k, x in vals.items():
            tot[k] += x
        tot["qty"] += q
        rows.append({**r, "qty": str(q), "dp": str(r["dp"]), "tp": str(r["tp"]), "rp": str(r["rp"]), **{k: str(x) for k, x in vals.items()}})
    # the stock first, by value; the products with none after it, by name, the inactive ones last
    rows.sort(key=lambda r: (not r["warehouse"], r["warehouse"].lower(), not Decimal(r["qty"]), not Decimal(r["qty"]) and bool(r["status"]), -Decimal(r["dp_value"]), r["label"].lower()))
    cols = ["warehouse", "label", "brand", "qty", "dp", "dp_value", "tp", "tp_value", "rp", "rp_value"]
    return {"columns": cols, "rows": rows, "totals": {k: str(x) for k, x in tot.items()},
            "column_labels": {"label": "Product Name", "status": "Status", "qty": "Qty On Hand", "dp": "D.P", "dp_value": "D.P Value", "tp": "T.P", "tp_value": "T.P Value", "rp": "R.P", "rp_value": "R.P Value"},
            "column_styles": {"label": "bold"}, "notes": {"label": "codes"}, "tags": {"label": "status"}, "text_columns": ["item_code"],
            "export_columns": ["warehouse", "label", "item_code", "status", *cols[2:]]}


def _active_tag(v):
    """An inactive product's tag ("Inactive"); an active one carries none."""
    return "" if v.is_active and v.product.status == "active" else "Inactive"


def stock_inventory(warehouse=None, category=None, product=None, **_):
    """
    Stock Inventory (owner, 13 Dec 2026, his "Inventory Required" sheet): Category, Item Code, Product Name, Unit, Qty — every
    product, even at 0, in the order the price list put them in (the categories as they first came, each one's products as
    they were added), the category written once over its products as the sheet merges it. An inactive product is tagged,
    as on Stock valuation.
    """
    from django.db.models import Min, Q, Sum

    from apps.catalog.models import ProductVariant
    from apps.inventory.models import StockLevel

    levels = StockLevel.objects.all()
    if warehouse:
        levels = levels.filter(warehouse_id=warehouse)
    held = {r["variant_id"]: r["q"] or Z for r in levels.values("variant_id").annotate(q=Sum("qty_on_hand"))}
    # issued and not delivered yet (owner, 14 Dec 2026: "stock available 0 but issued but not delivered yet 37")
    from apps.delivery.awaiting import by_variant

    waiting = by_variant(warehouse=warehouse)
    qs = ProductVariant.objects.select_related("product__category")
    if category:
        qs = qs.filter(Q(product__category_id=category) | Q(product__category__parent_id=category))
    if scope.many(product):
        # one or several products picked from a searchable list (owner, 2 Jan 2027)
        qs = qs.filter(pk__in=scope.many(product))
    # a category takes its place from its first product: the price list's order, not the alphabet
    first = {r["product__category_id"]: r["at"] for r in qs.values("product__category_id").annotate(at=Min("product__created_at"))}
    far = max(first.values()) if first else None

    def place(v):
        p = v.product
        return (p.category_id is None, first.get(p.category_id) or far, p.category.name.lower() if p.category_id else "", _active_tag(v) != "", p.created_at, v.name.lower())

    rows, total, total_out = [], Z, Z
    for v in sorted(qs, key=place):
        p, q, out = v.product, held.get(v.pk, Z), waiting.get(v.pk, Z)
        total += q
        total_out += out
        rows.append({"category": p.category.name if p.category_id else "No category", "item_code": p.item_code or v.sku, "product": v.name,
                     "unit": p.unit_size or "", "qty": str(q), "awaiting": str(out), "status": _active_tag(v), "variant_id": str(v.pk),
                     "warehouse_id": str(warehouse or "")})
    return {"columns": ["category", "item_code", "product", "unit", "qty", "awaiting"], "rows": rows, "totals": {"qty": str(total), "awaiting": str(total_out)},
            "popups": {"awaiting": {"kind": "awaiting_delivery", "params": {"variant": "variant_id", "warehouse": "warehouse_id"}}},
            "column_labels": {"category": "Category", "item_code": "Item Code", "product": "Product Name", "unit": "Unit", "qty": "Qty",
                              "awaiting": "Issued, Awaiting Delivery"},
            "column_styles": {"category": "bold"}, "tags": {"product": "status"}, "merge_down": ["category"], "text_columns": ["item_code", "unit"]}


def _product_cell(v):
    """The product as the owner reads it (2 Dec 2026): the name, and the Item Code and UPC under it."""
    p = v.product
    return {"product": v.name, "item_code": p.item_code or "", "upc": p.upc or "",
            "codes": " · ".join(x for x in (f"Item Code: {p.item_code}" if p.item_code else "", f"UPC: {p.upc}" if p.upc else "") if x)}


INWARD = ("grn", "transfer_in", "opening", "sales_return", "delivery_return", "issue_cancelled")


def _stock_since(level):
    """
    The day the stock on hand came in. A batch: the day it was first received. No batch: first in, first out — the
    receipts newest first, added up until they cover what is on hand; the oldest of them is when the oldest piece came.
    """
    from apps.inventory.models import StockMovement

    base = StockMovement.objects.filter(variant_id=level.variant_id, warehouse_id=level.warehouse_id, qty__gt=0, movement_type__in=INWARD)
    if level.batch_id:
        first = base.filter(batch_id=level.batch_id).order_by("occurred_at").values_list("occurred_at", flat=True).first()
        return timezone.localtime(first).date() if first else None
    left, when = level.qty_on_hand, None
    for at, qty in base.filter(batch__isnull=True).order_by("-occurred_at").values_list("occurred_at", "qty"):
        when = at
        left -= qty
        if left <= 0:
            break
    return timezone.localtime(when).date() if when else None


def stock_ageing(warehouse=None, variant=None, **_):
    """
    Stock ageing — how long the stock on hand has been here (owner, 2 Dec 2026: "show how many days this stock and show
    date as well under that"): per product, warehouse and batch, the days since it came in and that date under them.
    """
    from apps.inventory.models import StockLevel

    today = timezone.localdate()
    qs = StockLevel.objects.filter(qty_on_hand__gt=0).select_related("variant__product", "warehouse", "batch")
    if warehouse:
        qs = qs.filter(warehouse_id=warehouse)
    if variant:
        qs = qs.filter(variant_id=variant)
    rows = []
    for lv in qs:
        since = _stock_since(lv)
        days = (today - since).days if since else None
        rows.append({**_product_cell(lv.variant), "warehouse": lv.warehouse.name, "batch": lv.batch.batch_no if lv.batch else "No batch",
                     "qty": str(lv.qty_on_hand), "days_in_stock": days if days is not None else "", "since": f"since {since:%d/%m/%Y}" if since else "",
                     "since_date": since or "",
                     "bucket": "" if days is None else "0-30" if days <= 30 else "31-60" if days <= 60 else "61-90" if days <= 90 else "90+",
                     "value": str((lv.qty_on_hand * (lv.variant.avg_cost or lv.variant.cost_price or 0)).quantize(Decimal("0.01")))})
    rows.sort(key=lambda r: (-(r["days_in_stock"] if r["days_in_stock"] != "" else -1), r["product"].lower()))
    cols = ["product", "warehouse", "batch", "qty", "days_in_stock", "bucket", "value"]
    return {"columns": cols, "rows": rows,
            "totals": {"qty": str(sum((Decimal(r["qty"]) for r in rows), Z)), "value": str(sum((Decimal(r["value"]) for r in rows), Z))},
            "column_labels": {"product": "Product Name", "item_code": "Item Code", "upc": "UPC", "qty": "Qty On Hand", "days_in_stock": "Days In Stock", "since_date": "In Stock Since", "value": "Value (Avg Cost)"},
            "notes": {"product": "codes", "days_in_stock": "since"}, "column_styles": {"product": "bold"},
            "text_columns": ["item_code", "upc", "batch", "bucket"],
            "export_columns": ["product", "item_code", "upc", "warehouse", "batch", "qty", "days_in_stock", "since_date", "bucket", "value"]}


def expiry_report(days=90, warehouse=None, variant=None, **_):
    from apps.inventory.models import StockLevel

    today = timezone.localdate()
    qs = StockLevel.objects.filter(qty_on_hand__gt=0, batch__expiry_date__isnull=False, batch__expiry_date__lte=today + timezone.timedelta(days=int(days or 90))).select_related("variant__product", "warehouse", "batch").order_by("batch__expiry_date")
    if warehouse:
        qs = qs.filter(warehouse_id=warehouse)
    if variant:
        qs = qs.filter(variant_id=variant)
    rows = [{**_product_cell(lv.variant), "warehouse": lv.warehouse.name, "batch": lv.batch.batch_no, "expiry": lv.batch.expiry_date, "days_left": (lv.batch.expiry_date - today).days,
             "qty": str(lv.qty_on_hand), "value": str((lv.qty_on_hand * (lv.variant.avg_cost or lv.variant.cost_price or 0)).quantize(Decimal("0.01")))} for lv in qs]
    cols = ["product", "warehouse", "batch", "expiry", "days_left", "qty", "value"]
    return {"columns": cols, "rows": rows, "totals": {"qty": str(sum((Decimal(r["qty"]) for r in rows), Z)), "value": str(sum((Decimal(r["value"]) for r in rows), Z))},
            "column_labels": {"product": "Product Name", "item_code": "Item Code", "upc": "UPC", "days_left": "Days Left", "qty": "Qty On Hand", "value": "Value (Avg Cost)"},
            "notes": {"product": "codes"}, "column_styles": {"product": "bold"}, "text_columns": ["item_code", "upc", "batch"],
            "export_columns": ["product", "item_code", "upc", "warehouse", "batch", "expiry", "days_left", "qty", "value"]}


def stock_by_batch(warehouse=None, variant=None, **_):
    """
    Stock by batch — every product's stock split by its batches, with the stock that came without a batch number on a line
    of its own (owner, 2 Dec 2026: "move valuation report ... add batch wise"; "batches and expiry ... not showing other
    batches of same product"): received, expiry, quantity and its value at the average cost.
    """
    from apps.inventory.models import StockLevel

    today = timezone.localdate()
    qs = StockLevel.objects.filter(qty_on_hand__gt=0).select_related("variant__product", "warehouse", "batch")
    if warehouse:
        qs = qs.filter(warehouse_id=warehouse)
    if variant:
        qs = qs.filter(variant_id=variant)
    rows = []
    for lv in qs:
        cost = lv.variant.avg_cost or lv.variant.cost_price or Z
        exp = lv.batch.expiry_date if lv.batch_id else None
        since = _stock_since(lv)
        rows.append({**_product_cell(lv.variant), "warehouse": lv.warehouse.name, "batch": lv.batch.batch_no if lv.batch_id else "No batch",
                     "received": since or "", "expiry": exp or "", "days_left": (exp - today).days if exp else "",
                     "qty": str(lv.qty_on_hand), "cost": str(Decimal(cost).quantize(Decimal("0.01"))), "value": str((lv.qty_on_hand * cost).quantize(Decimal("0.01")))})
    rows.sort(key=lambda r: (r["product"].lower(), r["warehouse"].lower(), r["batch"] == "No batch", str(r["expiry"] or "9999")))
    cols = ["product", "warehouse", "batch", "received", "expiry", "days_left", "qty", "cost", "value"]
    return {"columns": cols, "rows": rows,
            "totals": {"qty": str(sum((Decimal(r["qty"]) for r in rows), Z)), "value": str(sum((Decimal(r["value"]) for r in rows), Z))},
            "column_labels": {"product": "Product Name", "item_code": "Item Code", "upc": "UPC", "received": "Received", "days_left": "Days Left", "qty": "Qty On Hand", "cost": "Avg Cost", "value": "Value"},
            "notes": {"product": "codes"}, "column_styles": {"product": "bold"}, "text_columns": ["item_code", "upc", "batch"],
            "export_columns": ["product", "item_code", "upc", "warehouse", "batch", "received", "expiry", "days_left", "qty", "cost", "value"]}


def low_stock(**_):
    from apps.inventory.services import AlertService

    rows = AlertService.reorder_suggestions()
    return {"columns": ["sku", "name", "supplier", "on_hand", "min_stock", "max_stock", "reorder_point", "suggested_qty"], "rows": rows, "totals": {"count": len(rows)}}


def dead_stock(days=90, **_):
    from apps.inventory.models import InventoryAlert

    rows = [{"sku": a.variant.sku, "name": a.variant.name, "days": a.data.get("days"), "on_hand": a.data.get("on_hand"), "message": a.message} for a in InventoryAlert.objects.filter(type="dead_stock", resolved_at__isnull=True).select_related("variant")]
    return {"columns": ["sku", "name", "days", "on_hand"], "rows": rows, "totals": {"count": len(rows)}}


def wastage_by_reason(date_from=None, date_to=None, **_):
    from apps.inventory.models import StockAdjustment

    from apps.sales.models import CreditNoteLine

    qs = _window(StockAdjustment.objects.filter(status="approved", type="decrease"), "date", date_from, date_to)
    rows = [{"reason": r["reason__name"], "category": r["reason__category"], "adjustments": r["n"], "value": str(r["v"] or 0)} for r in qs.values("reason__name", "reason__category").annotate(n=Count("id"), v=Sum("total_value")).order_by("-v")]
    # goods that came back broken or expired are expensed on their credit note, with no adjustment to show for it
    lost = {}
    for l in _window(CreditNoteLine.objects.filter(credit_note__status="posted", stock_back=False).exclude(restock=True, condition="good"), "credit_note__date", date_from, date_to):
        kind = "expiry" if l.condition == "expired" else "damage"
        g = lost.setdefault(kind, {"notes": set(), "value": Z})
        g["notes"].add(l.credit_note_id)
        g["value"] += l.qty * l.unit_cost
    names = {"damage": "Damaged goods returned", "expiry": "Expired goods returned"}
    rows += [{"reason": names[k], "category": k, "adjustments": len(g["notes"]), "value": str(g["value"])} for k, g in lost.items()]
    rows.sort(key=lambda r: -Decimal(r["value"]))
    return {"columns": ["reason", "category", "adjustments", "value"], "column_labels": {"adjustments": "Documents"}, "rows": rows, "totals": {"value": str(sum((Decimal(r["value"]) for r in rows), Z))}}


def stock_position(today=None):
    """
    Where the stock is, at cost (owner, 11 Nov 2026: the dashboard's stock panel). The stock we hold is what sits in the
    warehouses, ready to sell or booked for confirmed orders, plus what is out for delivery: issued from the warehouse,
    not yet handed over. Delivered this month is apart from it: it is the customers' now. A van or quarantine warehouse
    is left out (quarantine holds a supplier's rejected goods; what a van carries is counted on its delivery notes).
    """
    from apps.catalog.models import ProductVariant
    from apps.delivery.models import DeliveryNoteLine
    from apps.inventory.models import StockLevel

    today = today or timezone.localdate()
    levels = list(StockLevel.objects.exclude(warehouse__type__in=["van", "quarantine"]).values("variant_id").annotate(h=Sum("qty_on_hand"), r=Sum("qty_reserved")))
    cost = {pk: (avg if avg and avg > 0 else cp) for pk, avg, cp in ProductVariant.objects.filter(pk__in=[r["variant_id"] for r in levels]).values_list("pk", "avg_cost", "cost_price")}
    free = {"value": Z, "units": Z}
    booked = {"value": Z, "units": Z}
    for r in levels:
        held = max(r["h"] or Z, Z)
        b = min(max(r["r"] or Z, Z), held)       # booked can never be more than is there
        c = cost.get(r["variant_id"]) or Z
        booked["units"] += b
        booked["value"] += b * c
        free["units"] += held - b
        free["value"] += (held - b) * c

    def lines(qs, qty):
        agg = {"value": Z, "units": Z}
        for q, uc in qs.values_list(qty, "unit_cost"):
            agg["units"] += q or Z
            agg["value"] += (q or Z) * (uc or Z)
        return agg

    out = lines(DeliveryNoteLine.objects.filter(delivery_note__stock_out_done=True, delivery_note__status__in=["pending", "loaded", "dispatched"]), "qty_loaded")
    delivered = lines(DeliveryNoteLine.objects.filter(delivery_note__status__in=["delivered", "partially_delivered"], delivery_note__delivered_at__date__gte=today.replace(day=1)), "qty_delivered")
    held = {"value": free["value"] + booked["value"] + out["value"], "units": free["units"] + booked["units"] + out["units"]}
    fmt = lambda a: {"value": str(a["value"].quantize(Decimal("0.01"))), "units": format(a["units"].normalize(), "f") if a["units"] else "0"}  # noqa: E731
    return {"held": fmt(held), "free": fmt(free), "booked": fmt(booked), "out": fmt(out), "delivered_month": fmt(delivered)}


CUSTOMER_TYPES = {"Salon": "salon", "Retailer": "retailer", "Wholesaler": "wholesaler", "LMT": "lmt", "Other": "other"}


def discount_sharing(date_from=None, date_to=None, customer_type=None, customer=None, supplier=None, show=None, **_):
    """
    Who bore every discount given (owner, 8 Nov 2026: salon discount sharing, "need report for this as well"): per
    invoice line, the list price (a salon's R.P), the T.P, the discount, and the distributor's and the company's
    shares, with the rule that split it. The company's share is what its claim carries, so a cancelled claim pays nothing,
    and the distributor's is Discounts Allowed. Returns of the period are rows of their own in minus (25 Nov 2026), so the
    totals are the books': the report counted the discount on goods that had come back.

    Every figure of a row is before tax, as the discount is: on a tax invoice (its T.P includes tax) the list price was the
    T.P with tax and the discount without, so 6 × 1,255 less 3% read 180.72 where 225.90 was expected (25 Nov 2026).
    """
    from apps.sales.models import CreditNoteLine, SalesInvoiceLine

    by = {}
    if customer:
        by["customer_id"] = customer
    maker_of = lambda p: p.supplier or (p.brand.supplier if p.brand_id else None)  # noqa: E731
    wanted = lambda p: not supplier or (maker_of(p) is not None and str(maker_of(p).pk) == str(supplier))  # noqa: E731

    lines = [l for l in _inv_lines(date_from, date_to, discount_amount__gt=0, **{f"invoice__{k}": v for k, v in by.items()})
             .select_related("variant__product__brand__supplier").order_by("invoice__date", "invoice__number", "sequence") if wanted(l.variant.product)]
    returns = list(_window(CreditNoteLine.objects.filter(credit_note__status="posted", discount_amount__gt=0, **{f"credit_note__{k}": v for k, v in by.items()}).filter(scope.credit_q("credit_note__")),
                           "credit_note__date", date_from, date_to).select_related("credit_note__customer", "credit_note__invoice", "variant__product__brand__supplier", "variant__product__supplier")
                   .order_by("credit_note__date", "credit_note__number", "id"))
    funded = _company_per_unit(l.invoice_id for l in lines)
    unfunded = _returned_shares(returns)
    # what is charged before tax, of the T.P as sold: 1 except on a tax invoice
    sold = {(x.invoice_id, x.variant_id): x for x in SalesInvoiceLine.objects.filter(invoice_id__in={l.credit_note.invoice_id for l in returns})}
    names = _customer_names({str(l.invoice.customer_id) for l in lines} | {str(l.credit_note.customer_id) for l in returns})

    def pct(x):
        return f"{Decimal(x).normalize():f}%"

    def before_tax(line):
        return line.unit_price / line.tp if line is not None and line.tp else Decimal("1")

    def rule_of(l, company, gross):
        table = f"Discount Table (Company {pct((company / gross * 100).quantize(Decimal('0.01')))} Of Sale)" if gross else ""
        if l.company_discount and not company:
            return "Claim Cancelled"
        if not l.discount_rule:
            return table if company else "No Company Share"
        return {"table": table if company else "No Company Share", "above_tp": "Salon: At Or Above T.P", "below_tp": f"Salon: Below T.P (Company {pct(l.share_pct)} Of R.P)",
                "bracket": f"Salon Bracket (Company Bears {pct(l.share_pct)})", "no_bracket": "Salon: No Bracket Set"}[l.discount_rule]

    rows, tot = [], defaultdict(Decimal)

    def add(l, document, on, who, sign, company, factor, rule):
        p = l.variant.product
        gross = l.qty * l.unit_price
        off = (l.discount_amount / gross) if gross else Z
        maker = maker_of(p)
        rows.append({
            "date": on, "invoice": document, "tax_note": "Tax Invoice, Before Tax" if factor != 1 else "", "customer": names.get(str(who.pk), who.name), "customer_type": who.get_type_display(),
            "label": l.variant.name, "codes": " · ".join(x for x in (f"Item Code: {p.item_code}" if p.item_code else "", f"UPC: {p.upc}" if p.upc else "") if x),
            "qty": str(sign * l.qty), "list_price": str(l.unit_price), "trade_price": str((l.variant.sale_price * factor).quantize(Decimal("0.01"))),
            "discount_pct": str((off * 100).quantize(Decimal("0.01"))), "price_after": str((l.unit_price * (1 - off)).quantize(Decimal("0.01"))),
            "discount": str(sign * l.discount_amount), "distributor_share": str(sign * (l.discount_amount - company) or Z), "company_share": str(sign * company or Z),
            "rule": rule, "company": maker.name if maker else "",
        })
        tot["discount"] += sign * l.discount_amount
        tot["company_share"] += sign * company

    for l in lines:
        company = _q4(funded.get((l.invoice_id, l.variant_id), Z) * l.qty)
        add(l, l.invoice.number, l.invoice.date, l.invoice.customer, 1, company, before_tax(l), rule_of(l, company, l.qty * l.unit_price))
    for l in returns:
        if wanted(l.variant.product):
            cn = l.credit_note
            add(l, cn.number, cn.date, cn.customer, -1, unfunded[l.pk], before_tax(sold.get((cn.invoice_id, l.variant_id))), f"Return Of {cn.invoice.number}" if cn.invoice_id else "Return")
    rows.sort(key=lambda r: r["date"])      # a day's returns after its sales
    tot["distributor_share"] = tot["discount"] - tot["company_share"]
    if show == "Invoice wise":
        return _sharing_by_invoice(rows, tot)
    return {
        "columns": ["date", "invoice", "customer", "label", "qty", "list_price", "trade_price", "discount_pct", "price_after", "discount", "distributor_share", "company_share", "rule", "company"],
        "rows": rows, "totals": {k: str(tot[k]) for k in ("discount", "distributor_share", "company_share")},
        "column_labels": {"invoice": "Invoice / Return No", "label": "Product Name", "list_price": "List Price", "trade_price": "T.P", "discount_pct": "Discount %", "price_after": "Price After Discount",
                          "discount": "Total Discount", "distributor_share": "Distributor Share", "company_share": "Company Share"},
        "column_styles": {"label": "bold"}, "notes": {"label": "codes", "customer": "customer_type", "invoice": "tax_note"},
        "export_columns": ["date", "invoice", "tax_note", "customer", "customer_type", "label", "codes", "qty", "list_price", "trade_price", "discount_pct", "price_after", "discount", "distributor_share", "company_share", "rule", "company"],
        "text_columns": ["codes"],
    }


def _sharing_by_invoice(rows, tot):
    """
    Discount sharing, one row per invoice or return (owner, 26 Nov 2026: "also need this report invoice wise"): what it
    sold before the discount, the discount and its %, and who bore it — the item rows added up, so the totals are the same.
    """
    by = {}
    for r in rows:
        b = by.get(r["invoice"])
        if b is None:
            b = by[r["invoice"]] = {"date": r["date"], "invoice": r["invoice"], "tax_note": r["tax_note"], "customer": r["customer"], "customer_type": r["customer_type"],
                                    "items": 0, "gross": Z, "discount": Z, "distributor_share": Z, "company_share": Z, "rules": {}, "companies": {}}
        b["items"] += 1
        b["gross"] += Decimal(r["qty"]) * Decimal(r["list_price"])
        for k in ("discount", "distributor_share", "company_share"):
            b[k] += Decimal(r[k])
        b["rules"][r["rule"]] = None
        if r["company"]:
            b["companies"][r["company"]] = None
    out = []
    for b in by.values():
        pct = (b["discount"] / b["gross"] * 100).quantize(Decimal("0.01")) if b["gross"] else Z
        out.append({"date": b["date"], "invoice": b["invoice"], "tax_note": b["tax_note"], "customer": b["customer"], "customer_type": b["customer_type"], "items": b["items"],
                    "gross": str(b["gross"]), "discount_pct": str(pct), "discount": str(b["discount"]), "distributor_share": str(b["distributor_share"] or Z),
                    "company_share": str(b["company_share"] or Z), "rule": " / ".join(b["rules"]), "company": ", ".join(b["companies"])})
    cols = ["date", "invoice", "customer", "items", "gross", "discount_pct", "discount", "distributor_share", "company_share", "rule", "company"]
    return {
        "columns": cols, "rows": out, "totals": {k: str(tot[k]) for k in ("discount", "distributor_share", "company_share")},
        "column_labels": {"invoice": "Invoice / Return No", "gross": "Total Before Discount", "discount_pct": "Discount %", "discount": "Total Discount",
                          "distributor_share": "Distributor Share", "company_share": "Company Share"},
        "notes": {"customer": "customer_type", "invoice": "tax_note"},
        "export_columns": ["date", "invoice", "tax_note", "customer", "customer_type", *cols[3:]],
    }


def returns_report(date_from=None, date_to=None, result=None, **_):
    """
    Everything that came back and where it went (owner, 5 Nov 2026: "report if item going back to stock or wastage"):
    returned at the door, refused outright, and returned later on a credit note.
    """
    from apps.delivery.models import DeliveryNoteLine
    from apps.inventory.models import StockAdjustmentLine, StockMovement
    from apps.sales.models import CreditNoteLine, SalesOrder

    rows, tied, by_stop = [], set(), defaultdict(list)
    credits = list(CreditNoteLine.objects.filter(credit_note__status="posted").filter(scope.credit_q("credit_note__")).select_related(
        "credit_note", "credit_note__customer", "credit_note__invoice", "credit_note__invoice__rep", "credit_note__invoice__order", "credit_note__invoice__delivery_note", "variant", "batch"
    ).prefetch_related("credit_note__lines"))
    for c in credits:
        # the note a stop posted, or (before 5 Nov 2026) the one somebody took afterwards for goods the trip brought home
        stop = c.credit_note.delivery_note_id or (c.credit_note.invoice.delivery_note_id if c.stock_back and c.credit_note.invoice_id else None)
        if stop:
            by_stop[stop].append(c)

    def credit_value(c):
        """Its share of the credit note, the advance income tax and what the buyer withheld included, so a note adds up to its total."""
        cn = c.credit_note
        all_lines = sum((x.line_total for x in cn.lines.all()), Z)
        return c.line_total + ((cn.advance_tax_total - cn.wht_total) * c.line_total / all_lines if all_lines else Z)

    def add(on, order, note, invoice, credit_note, customer, rep, item, batch, qty, reason, res, cost, credit):
        rows.append({"date": on, "order": order, "delivery_note": note, "invoice": invoice, "credit_note": credit_note, "customer": customer, "rep": rep, "item": item,
                     "batch": batch, "qty": str(qty), "reason": reason, "result": res, "cost_value": str(q2(cost)), "credit_value": str(q2(credit))})

    stops = _window(DeliveryNoteLine.objects.filter(qty_returned__gt=0).exclude(delivery_note__status="cancelled").filter(scope.order_q("delivery_note__order__")), "delivery_note__delivered_at__date", date_from, date_to).select_related(
        "delivery_note", "delivery_note__order", "delivery_note__order__rep", "delivery_note__customer", "delivery_note__invoice", "delivery_note__trip", "variant", "batch")
    for l in stops:
        dn, left, credit, numbers = l.delivery_note, l.qty_returned, Z, []
        for c in by_stop.get(dn.pk, []):
            if left > 0 and c.variant_id == l.variant_id and c.pk not in tied:
                tied.add(c.pk)
                left -= c.qty
                credit += credit_value(c)
                numbers.append(c.credit_note.number)
        invoice = getattr(dn, "invoice", None)
        add(timezone.localtime(dn.delivered_at).date() if dn.delivered_at else None, dn.order.number, dn.number, invoice.number if invoice else "", ", ".join(dict.fromkeys(numbers)), dn.customer.name,
            dn.order.rep.name if dn.order.rep_id else "", l.variant.name, l.batch.batch_no if l.batch_id else "", l.qty_returned, l.get_return_reason_display() or "Rejected by customer",
            l.return_result, l.qty_returned * l.unit_cost, credit)
    # returned later, on a credit note of their own
    for c in credits:
        cn = c.credit_note
        if c.pk in tied or (date_from and str(cn.date) < str(date_from)) or (date_to and str(cn.date) > str(date_to)):
            continue
        inv = cn.invoice
        note = inv.delivery_note if inv is not None else None
        res = "Back To Stock" if c.stock_back or (c.restock and c.condition == "good") else "Wastage"
        add(cn.date, inv.order.number if inv is not None and inv.order_id else "", note.number if note is not None else "", inv.number if inv is not None else "", cn.number, cn.customer.name,
            inv.rep.name if inv is not None and inv.rep_id else "", c.variant.name, c.batch.batch_no if c.batch_id else "", c.qty, c.reason or cn.reason or c.get_condition_display(), res, c.qty * c.unit_cost, credit_value(c))
    # a stop refused outright and closed as Customer rejected: the stop's lines are gone, its goods' movements stay
    for o in SalesOrder.objects.filter(status="rejected").filter(scope.order_q()).select_related("customer", "rep").prefetch_related("delivery_notes", "invoices"):
        invoice = next(iter(o.invoices.all()), None)
        for dn in o.delivery_notes.all():
            base = (o.number, dn.number, invoice.number if invoice else "", "", o.customer.name, o.rep.name if o.rep_id else "")
            for m in _window(StockMovement.objects.filter(Q(reference_type="DeliveryNote", reference_id=str(dn.pk), movement_type="issue_cancelled") | Q(movement_type="delivery_return", note=f"Returned from {dn.number}")),
                             "occurred_at__date", date_from, date_to).select_related("variant", "batch"):
                add(timezone.localtime(m.occurred_at).date(), *base, m.variant.name, m.batch.batch_no if m.batch_id else "", m.qty, "Customer rejected", "Back To Stock", m.qty * m.unit_cost, Z)
            for w in _window(StockAdjustmentLine.objects.filter(adjustment__source_type="DeliveryNote", adjustment__source_id=str(dn.pk), adjustment__status="approved"), "adjustment__date", date_from, date_to).select_related("adjustment", "variant", "batch"):
                add(w.adjustment.date, *base, w.variant.name, w.batch.batch_no if w.batch_id else "", w.qty, "Customer rejected", "Wastage", w.value, Z)
    if result:
        rows = [r for r in rows if r["result"] == result]
    rows.sort(key=lambda r: (str(r["date"] or ""), r["order"]), reverse=True)

    def total(field, res=None):
        return str(sum((Decimal(r[field]) for r in rows if res is None or r["result"] == res), Z))

    waiting = {"not_back_yet_qty": total("qty", "Not Back Yet")} if any(r["result"] == "Not Back Yet" for r in rows) else {}
    # what the owner asked for first, so the screen shows it without scrolling
    return {"columns": ["date", "customer", "item", "batch", "qty", "result", "reason", "cost_value", "credit_value", "order", "delivery_note", "invoice", "credit_note", "rep"],
            "column_labels": {"result": "Back To Stock / Wastage"}, "rows": rows,
            "totals": {"back_to_stock_qty": total("qty", "Back To Stock"), "back_to_stock_cost": total("cost_value", "Back To Stock"),
                       "wastage_qty": total("qty", "Wastage"), "wastage_cost": total("cost_value", "Wastage"), **waiting, "credit_value": total("credit_value")}}


def transfer_register(date_from=None, date_to=None, **_):
    from apps.inventory.models import StockTransfer

    qs = _window(StockTransfer.objects.all(), "date", date_from, date_to).select_related("from_warehouse", "to_warehouse")
    rows = [{"number": t.number, "date": t.date, "from": t.from_warehouse.name, "to": t.to_warehouse.name, "status": t.status, "lines": t.lines.count(), "lost": str(sum((l.qty_lost for l in t.lines.all()), Z))} for t in qs]
    return {"columns": ["number", "date", "from", "to", "status", "lines", "lost"], "rows": rows, "totals": {}}


def count_variance_history(date_from=None, date_to=None, **_):
    from apps.inventory.models import StockCount

    qs = _window(StockCount.objects.filter(status="posted"), "posted_at__date", date_from, date_to).select_related("warehouse", "adjustment", "adjustment_increase")
    rows = [{"number": c.number, "warehouse": c.warehouse.name, "posted_at": c.posted_at, "lines": c.lines.count(), "variances": c.lines.exclude(counted_qty=F("system_qty")).exclude(counted_qty__isnull=True).count(), "decrease": str(c.adjustment.total_value if c.adjustment_id else Z), "increase": str(c.adjustment_increase.total_value if c.adjustment_increase_id else Z)} for c in qs]
    return {"columns": ["number", "warehouse", "posted_at", "lines", "variances", "decrease", "increase"], "rows": rows, "totals": {}}


# ---------------------------------------------------------------------- delivery
def trip_register(date_from=None, date_to=None, rider=None, **_):
    """`rider` (a login): only the trips that person drove — the phone's My Trips (6 Dec 2026)."""
    from apps.delivery.models import DeliveryTrip

    qs = _window(DeliveryTrip.objects.filter(scope.trip_q()), "date", date_from, date_to).select_related("driver", "vehicle", "rep", "warehouse")
    if rider:
        qs = qs.filter(Q(delivery_rep_id=rider) | Q(driver__user_id=rider))
    rows = [{"number": t.number, "date": t.date, "driver": t.driver.name if t.driver_id else "", "vehicle": t.vehicle.reg_no if t.vehicle_id else "", "rep": t.rep.name if t.rep_id else "", "status": t.status, "stops": t.stops_count, "delivered": t.delivery_notes.filter(status__in=["delivered", "partially_delivered"]).count(), "cash": str(t.cash_collected), "loaded_value": str(t.loaded_value)} for t in qs]
    return {"columns": ["number", "date", "driver", "vehicle", "rep", "status", "stops", "delivered", "cash", "loaded_value"], "rows": rows, "totals": {"trips": len(rows), "cash": str(sum((Decimal(r["cash"]) for r in rows), Z))}}


def driver_performance(date_from=None, date_to=None, **_):
    from apps.delivery.models import DeliveryNote

    qs = _window(DeliveryNote.objects.filter(trip__isnull=False).filter(scope.order_q("order__")), "trip__date", date_from, date_to).select_related("trip__driver")
    out = defaultdict(lambda: {"stops": 0, "delivered": 0, "failed": 0, "returns": Z})
    for dn in qs:
        d = dn.trip.driver.name if dn.trip.driver_id else "(none)"
        out[d]["stops"] += 1
        if dn.status in ("delivered", "partially_delivered"):
            out[d]["delivered"] += 1
        if dn.status in ("failed", "returned"):
            out[d]["failed"] += 1
        out[d]["returns"] += sum((l.qty_returned for l in dn.lines.all()), Z)
    rows = [{"driver": k, "stops": v["stops"], "delivered": v["delivered"], "failed": v["failed"], "success_rate": str((Decimal(v["delivered"]) / v["stops"] * 100).quantize(Decimal("0.1")) if v["stops"] else Z), "returned_qty": str(v["returns"])} for k, v in out.items()]
    return {"columns": ["driver", "stops", "delivered", "failed", "success_rate", "returned_qty"], "rows": rows, "totals": {}}


def rider_performance(date_from=None, date_to=None, rider=None, **_):
    """
    Delivery Rider Performance (owner, 27 Nov 2026: "calculate time and distance as well"): per rider per day — trips, stops
    delivered, refused and shop closed, km planned against km actually driven, hours on the road, minutes at a shop, cash.
    Times and km count only for a trip run from the phone (routing.rode): one confirmed on the web days later would read
    hundreds of hours on the road.
    """
    from django.db.models import Count

    from apps.delivery.fuel import trip_fuel
    from apps.delivery.models import DeliveryNote, DeliveryTrip
    from apps.delivery.routing import actuals, rode

    qs = _window(DeliveryTrip.objects.exclude(status="cancelled"), "date", date_from, date_to).select_related("delivery_rep", "driver").prefetch_related("delivery_notes__customer")
    # stops sent to another day have left their trip: counted against the trip they left (owner, 29 Nov 2026)
    moved = dict(DeliveryNote.objects.filter(moved_from__in=qs).values_list("moved_from").annotate(n=Count("id")))
    rates = {}
    if rider:
        # the driver is the delivery person (29 Nov 2026): a trip whose driver is this login counts as theirs too
        qs = qs.filter(Q(delivery_rep_id=rider) | Q(driver__user_id=rider))
    out = {}
    for t in qs:
        # the driver is the delivery person (owner, 29 Nov 2026)
        who = (t.driver.name if t.driver_id else "") or (t.delivery_rep.full_name if t.delivery_rep_id else "") or "(none)"
        r = out.setdefault((t.date, who), {"date": t.date, "rider": who, "trips": 0, "stops": 0, "delivered": 0, "refused": 0, "shop_closed": 0, "sent_later": 0, "moved": 0, "fuel_cost": Z,
                                            "planned_km": 0.0, "actual_km": 0.0, "minutes": 0, "stop_minutes": [], "cash_collected": Z})
        r["trips"] += 1
        notes = [n for n in t.delivery_notes.all() if n.status != "cancelled"]
        r["stops"] += len(notes)
        r["delivered"] += sum(1 for n in notes if n.status in ("delivered", "partially_delivered"))
        r["refused"] += sum(1 for n in notes if n.status == "returned")
        r["shop_closed"] += sum(1 for n in notes if n.status == "failed")
        r["sent_later"] += sum(n.later_count for n in notes)
        r["moved"] += moved.get(t.pk, 0)
        r["cash_collected"] += sum((n.cash_collected or Z for n in notes), Z)
        r["planned_km"] += float(t.planned_km or 0)
        r["fuel_cost"] += trip_fuel(t, rates)["cost"] or Z
        km = t.actual_km if t.actual_km is not None else actuals(t)["km"]
        r["actual_km"] += float(km or 0)
        if t.started_at and t.completed_at and t.completed_at >= t.started_at and rode(t):
            r["minutes"] += (t.completed_at - t.started_at).total_seconds() / 60
        r["stop_minutes"] += [(n.delivered_at - n.arrived_at).total_seconds() / 60 for n in notes if n.arrived_at and n.delivered_at and n.delivered_at >= n.arrived_at]
    rows = []
    for (_d, _w), r in sorted(out.items(), key=lambda kv: (kv[0][0], kv[0][1]), reverse=True):
        mins = r.pop("stop_minutes")
        r["planned_km"] = _q2(r["planned_km"]) if r["planned_km"] else ""
        r["actual_km"] = _q2(r["actual_km"]) if r["actual_km"] else ""
        r["hours"] = _q2(r.pop("minutes") / 60) if r.get("minutes") else ""
        r.pop("minutes", None)
        r["avg_minutes_per_stop"] = round(sum(mins) / len(mins)) if mins else ""
        r["cash_collected"] = str(r["cash_collected"])
        r["fuel_cost"] = _q2(r["fuel_cost"]) if r["fuel_cost"] else ""
        rows.append(r)
    cols = ["date", "rider", "trips", "stops", "delivered", "refused", "shop_closed", "sent_later", "moved", "planned_km", "actual_km", "fuel_cost", "hours", "avg_minutes_per_stop", "cash_collected"]
    total = lambda k: sum((Decimal(str(r[k])) for r in rows if r[k] != ""), Z)  # noqa: E731
    return {
        "columns": cols, "rows": rows,
        "column_labels": {"rider": "Delivery Person", "shop_closed": "Shop Closed", "sent_later": "Sent Later", "moved": "Moved To Another Day", "fuel_cost": "Fuel Cost", "planned_km": "Planned Km", "actual_km": "Actual Km", "avg_minutes_per_stop": "Minutes Per Stop", "cash_collected": "Cash Collected"},
        "text_columns": ["rider"],
        "totals": {"trips": int(total("trips")), "stops": int(total("stops")), "delivered": int(total("delivered")), "refused": int(total("refused")), "shop_closed": int(total("shop_closed")),
                   "sent_later": int(total("sent_later")), "moved": int(total("moved")), "fuel_cost": _q2(total("fuel_cost")),
                   "planned_km": _q2(total("planned_km")), "actual_km": _q2(total("actual_km")), "hours": _q2(total("hours")), "cash_collected": str(total("cash_collected"))},
    }


def _q2(v):
    return Decimal(str(v)).quantize(Decimal("0.01"))


def _hm(minutes):
    m = int(round(minutes))
    return f"{m // 60} h {m % 60:02d} min" if m >= 60 else f"{m} min"


def trip_cost(date_from=None, date_to=None, rider=None, vehicle=None, **_):
    """
    Trip Km, Time & Fuel Cost (owner, 29 Nov 2026: "report of the km and time and how much fuel cost for the trip and time
    for the trip"): per trip — km (odometer, else measured through the stops, else planned), when it left and finished,
    the time on the road, the price of a km on its date (Dispatch → Fuel Price), the fuel cost, and the fuel paid when the
    trip was closed. Times only for a trip run from the phone (routing.rode).
    """
    from django.utils import timezone as tz

    from apps.delivery.fuel import trip_fuel, trip_minutes
    from apps.delivery.models import DeliveryTrip

    qs = _window(DeliveryTrip.objects.exclude(status="cancelled"), "date", date_from, date_to).select_related("driver", "vehicle", "delivery_rep").prefetch_related("delivery_notes")
    if rider:
        qs = qs.filter(delivery_rep_id=rider)
    if vehicle:
        qs = qs.filter(vehicle_id=vehicle)
    rows, rates = [], {}
    for t in qs.order_by("-date", "-number"):
        notes = [n for n in t.delivery_notes.all() if n.status != "cancelled"]
        f, mins = trip_fuel(t, rates), trip_minutes(t)
        clock = lambda at: tz.localtime(at).strftime("%H:%M") if (at and mins is not None) else ""  # noqa: E731
        rows.append({
            "date": t.date, "trip": t.number, "delivery_person": (t.driver.name if t.driver_id else "") or (t.delivery_rep.full_name if t.delivery_rep_id else ""),
            "vehicle": t.vehicle.reg_no if t.vehicle_id else "", "status": t.get_status_display(), "stops": len(notes),
            "delivered": sum(1 for n in notes if n.status in ("delivered", "partially_delivered")),
            "km": f["km"] if f["km"] is not None else "", "km_from": f["km_source"].title() if f["km_source"] else "",
            "planned_km": t.planned_km if t.planned_km is not None else "",
            "started": clock(t.started_at), "finished": clock(t.completed_at),
            "time_on_road": _hm(mins) if mins is not None else "", "minutes": mins if mins is not None else "",
            "price_per_km": f["rate"] if f["rate"] is not None else "", "fuel_cost": f["cost"] if f["cost"] is not None else "",
            "fuel_paid": t.fuel_amount if t.fuel_amount else "",
        })
    total = lambda k: sum((Decimal(str(r[k])) for r in rows if r[k] != ""), Z)  # noqa: E731
    mins = int(total("minutes"))
    return {
        "columns": ["date", "trip", "delivery_person", "vehicle", "status", "stops", "delivered", "km", "km_from", "planned_km", "started", "finished",
                    "time_on_road", "minutes", "price_per_km", "fuel_cost", "fuel_paid"],
        "rows": rows,
        "column_labels": {"delivery_person": "Delivery Person", "km": "Km", "km_from": "Km From", "planned_km": "Planned Km", "time_on_road": "Time On Road",
                          "price_per_km": "Price Per Km", "fuel_cost": "Fuel Cost", "fuel_paid": "Fuel Paid At Close"},
        "text_columns": ["trip", "delivery_person", "vehicle", "status", "km_from", "started", "finished", "time_on_road"],
        "totals": {"stops": int(total("stops")), "delivered": int(total("delivered")), "km": _q2(total("km")), "planned_km": _q2(total("planned_km")),
                   "minutes": mins, "time_on_road": _hm(mins) if mins else "", "fuel_cost": _q2(total("fuel_cost")), "fuel_paid": _q2(total("fuel_paid"))},
    }


def vehicle_usage(date_from=None, date_to=None, **_):
    from apps.delivery.models import VehicleLog

    qs = _window(VehicleLog.objects.all(), "date", date_from, date_to).select_related("vehicle")
    out = defaultdict(lambda: {"trips": 0, "km": 0, "fuel": Z, "expense": Z})
    for l in qs:
        v = out[l.vehicle.reg_no]
        v["trips"] += 1
        if l.odometer_start is not None and l.odometer_end is not None:
            v["km"] += max(l.odometer_end - l.odometer_start, 0)
        v["fuel"] += l.fuel_amount
        v["expense"] += l.expense
    rows = [{"vehicle": k, "trips": v["trips"], "km": v["km"], "fuel": str(v["fuel"]), "expense": str(v["expense"]), "cost_per_km": str(((v["fuel"] + v["expense"]) / v["km"]).quantize(Decimal("0.01")) if v["km"] else Z)} for k, v in out.items()]
    return {"columns": ["vehicle", "trips", "km", "fuel", "expense", "cost_per_km"], "rows": rows, "totals": {}}


def delivery_success(date_from=None, date_to=None, **_):
    from apps.delivery.models import DeliveryNote

    qs = _window(DeliveryNote.objects.filter(delivered_at__isnull=False).filter(scope.order_q("order__")), "delivered_at__date", date_from, date_to)
    counts = dict(qs.values_list("status").annotate(c=Count("id")).values_list("status", "c"))
    total = sum(counts.values())
    reasons = dict(qs.filter(status__in=["failed", "returned"]).values_list("failure_reason").annotate(c=Count("id")).values_list("failure_reason", "c"))
    rows = [{"status": k, "count": v} for k, v in counts.items()] + [{"status": f"reason: {k or '(none)'}", "count": v} for k, v in reasons.items()]
    return {"columns": ["status", "count"], "rows": rows, "totals": {"total": total, "success_rate": str((Decimal(counts.get("delivered", 0)) / total * 100).quantize(Decimal("0.1")) if total else Z)}}


def cash_per_trip(date_from=None, date_to=None, **_):
    from apps.accounting.models import Payment

    qs = _window(Payment.objects.filter(trip__isnull=False, status="posted").filter(scope.payment_q()), "date", date_from, date_to).select_related("trip", "collected_by")
    rows = [{"trip": r["trip__number"], "date": r["trip__date"], "receipts": r["n"], "amount": str(r["s"] or 0)} for r in qs.values("trip__number", "trip__date").annotate(n=Count("id"), s=Sum("amount")).order_by("-trip__date")]
    return {"columns": ["trip", "date", "receipts", "amount"], "rows": rows, "totals": {"amount": str(sum((Decimal(r["amount"]) for r in rows), Z))}}


# --------------------------------------------------------------------- receivables
def collection_report(date_from=None, date_to=None, **_):
    from apps.accounting.models import Payment
    from apps.sales.models import RepCollection

    qs = _window(Payment.objects.filter(direction="in", status="posted", partner_type="customer").filter(scope.payment_q()), "date", date_from, date_to).select_related("collected_by")
    rows = [{"collector": r["collected_by__full_name"] or "(unknown)", "kind": "staff", "receipts": r["n"], "amount": str(r["s"] or 0)} for r in qs.values("collected_by__full_name").annotate(n=Count("id"), s=Sum("amount"))]
    rc = _window(RepCollection.objects.exclude(status="cancelled").filter(scope.collection_q()), "date", date_from, date_to)
    rows += [{"collector": r["rep__name"], "kind": "rep", "receipts": r["n"], "amount": str(r["s"] or 0)} for r in rc.values("rep__name").annotate(n=Count("id"), s=Sum("amount"))]
    return {"columns": ["collector", "kind", "receipts", "amount"], "rows": rows, "totals": {"amount": str(sum((Decimal(r["amount"]) for r in rows), Z))}}


OVERDUE_BANDS = {"1-7 days": (1, 7), "8-15 days": (8, 15), "16-30 days": (16, 30), "31-60 days": (31, 60), "61-90 days": (61, 90), "Over 90 days": (91, None)}


def overdue_list(date_from=None, date_to=None, overdue=None, pay_type=None, customer=None, **_):
    """
    Payment overdue: every invoice past its due date with money still owed, the oldest first, with who sold it (owner,
    26 Nov 2026). Goods not delivered yet are not overdue (owner, 6 Dec 2026). Owner, 22 Dec 2026: filters by the bill's
    date, how long overdue, cash or credit, customer (one or several) and sale person, and an everyone version for the
    company's reporting login, which sees only bills carrying its own company's products.
    """
    from django.db.models import Exists, OuterRef

    from apps.sales.models import SalesInvoice, SalesInvoiceLine, past_due_q

    today = timezone.localdate()
    names = _rep_names()
    qs = SalesInvoice.objects.filter(status__in=["posted", "partially_paid", "overdue"]).filter(past_due_q(today)).filter(scope.invoice_q())
    supplier = scope.current()["supplier"]
    if supplier:
        qs = qs.filter(Exists(SalesInvoiceLine.objects.filter(invoice=OuterRef("pk"), variant__product__supplier_id=supplier)))
    ids = scope.many(customer)
    if ids:
        qs = qs.filter(customer_id__in=ids)
    if date_from:
        qs = qs.filter(date__gte=date_from)
    if date_to:
        qs = qs.filter(date__lte=date_to)
    band = OVERDUE_BANDS.get(overdue or "")
    rows = []
    for i in qs.select_related("customer", *[f[len("invoice__"):] for f in SALE_PERSON_RELATED]).order_by("due_date", "number"):
        days = (today - i.due_date).days if i.due_date else 0
        if band and not (days >= band[0] and (band[1] is None or days <= band[1])):
            continue
        if i.balance <= Decimal("0.005"):
            continue
        kind = "Credit" if _sold_on_credit(i) else "Cash"
        if pay_type in ("Cash", "Credit") and kind != pay_type:
            continue
        rep_id, person = _sale_person(i)
        rows.append({"invoice": i.number, "invoice_id": str(i.pk), "date": i.date, "due_date": i.due_date, "days_overdue": days, "customer": i.customer.name,
                     "customer_id": str(i.customer_id), "sale_person": names.get(str(rep_id), person) if rep_id else person, "phone": phone_shape(i.customer.phone),
                     "pay_type": kind, "total": str(i.total), "paid": str(i.paid_amount), "balance": str(i.balance)})
    money = lambda k: str(sum((Decimal(r[k]) for r in rows), Z))
    return {"columns": ["invoice", "date", "due_date", "days_overdue", "customer", "sale_person", "phone", "pay_type", "total", "paid", "balance"], "rows": rows,
            "totals": {"total": money("total"), "paid": money("paid"), "balance": money("balance")},
            "summary": [{"label": "Overdue", "value": money("balance"), "count": len(rows), "tone": "danger"}] + [
                {"label": label, "value": str(sum((Decimal(r["balance"]) for r in rows if lo <= r["days_overdue"] <= hi), Z)),
                 "count": sum(1 for r in rows if lo <= r["days_overdue"] <= hi), "tone": "warning" if hi <= 30 else "danger"}
                for label, lo, hi in (("1-30 days", 1, 30), ("31-60 days", 31, 60), ("61-90 days", 61, 90), ("Over 90 days", 91, 10 ** 6))],
            "column_labels": {"sale_person": "Sale Person", "pay_type": "Cash / Credit", "balance": "Overdue Amount"},
            "links": {"invoice": {"to": "/app/sales/invoices/", "id": "invoice_id"}, "customer": {"to": "/app/customers/", "id": "customer_id"}}}


def cheque_register(cheque_status=None, **_):
    from apps.accounting.models import Payment

    qs = Payment.objects.filter(method="cheque").exclude(status="cancelled").filter(scope.payment_q())
    if cheque_status:
        qs = qs.filter(cheque_status=cheque_status)
    rows = [{"number": p.number, "direction": p.direction, "partner": p.partner_name, "cheque_no": p.cheque_no, "cheque_date": p.cheque_date, "bank": p.cheque_bank, "amount": str(p.amount), "status": p.cheque_status} for p in qs.order_by("cheque_date")]
    return {"columns": ["number", "direction", "partner", "cheque_no", "cheque_date", "bank", "amount", "status"], "rows": rows, "totals": {}}


def credit_utilisation(**_):
    from apps.partners.models import Customer
    from apps.partners.services import CustomerService

    rows = []
    for c in Customer.objects.filter(credit_limit__gt=0).filter(scope.customer_q()):
        out = CustomerService.outstanding(c)
        rows.append({"code": c.code, "customer": c.name, "credit_limit": str(c.credit_limit), "outstanding": str(out), "utilisation_pct": str((out / c.credit_limit * 100).quantize(Decimal("0.1"))), "available": str(c.credit_limit - out)})
    rows.sort(key=lambda r: -Decimal(r["utilisation_pct"]))
    return {"columns": ["code", "customer", "credit_limit", "outstanding", "utilisation_pct", "available"], "rows": rows, "totals": {}}


def payment_register(date_from=None, date_to=None, direction=None, **_):
    from django.db.models import Exists, OuterRef

    from apps.accounting.models import BankAccount, CashAccount, JournalLine, Payment

    # money only (17 Dec 2026): a supplier's claims and returns set off its bills were paid by nobody, and a voucher counts
    # when it took the money from a bank or cash account
    places = set(BankAccount.objects.values_list("account_id", flat=True)) | set(CashAccount.objects.values_list("account_id", flat=True))
    took = JournalLine.objects.filter(entry_id=OuterRef("journal_id"), account_id__in=places, credit__gt=0)
    # nor money a customer paid our supplier for us (29 Dec 2026): none came in
    qs = _window(Payment.objects.filter(status="posted").exclude(Q(method="adjustment") & ~Exists(took)).exclude(method="to_supplier"), "date", date_from, date_to).select_related("collected_by")
    if direction:
        qs = qs.filter(direction=direction)
    rows = [{"number": p.number, "date": p.date, "direction": p.direction, "partner": p.partner_name, "method": "voucher" if p.method == "adjustment" else p.method, "reference": p.reference, "amount": str(p.amount), "by": p.collected_by.full_name if p.collected_by else ""} for p in qs]
    return {"columns": ["number", "date", "direction", "partner", "method", "reference", "amount", "by"], "rows": rows, "totals": {"in": str(sum((Decimal(r["amount"]) for r in rows if r["direction"] == "in"), Z)), "out": str(sum((Decimal(r["amount"]) for r in rows if r["direction"] == "out"), Z))}}


def due_payments_calendar(**_):
    from apps.purchasing.models import PurchaseBill

    rows = [{"due_date": r["due_date"], "bills": r["n"], "amount": str((r["t"] or 0) - (r["p"] or 0))} for r in PurchaseBill.objects.filter(status__in=["posted", "partially_paid"]).values("due_date").annotate(n=Count("id"), t=Sum("total"), p=Sum("paid_amount")).order_by("due_date")]
    return {"columns": ["due_date", "bills", "amount"], "rows": rows, "totals": {"amount": str(sum((Decimal(r["amount"]) for r in rows), Z))}}


def gross_margin_by_supplier(date_from=None, date_to=None, **_):
    return sales_by_supplier(date_from, date_to)


def out_of_area_activity(date_from=None, date_to=None, rep=None, **_):
    """
    Every time a rep's location was checked and fell outside the area they cover — what they were doing, how far
    out they were, and whether it was refused. This is the report the sales manager reads on Monday morning.
    """
    from apps.partners.models import GeoFenceEvent

    qs = _window(GeoFenceEvent.objects.exclude(verdict="inside"), "occurred_at__date", date_from, date_to).select_related("rep", "fence", "customer")
    if scope.current()["types"]:
        qs = qs.filter(customer__type__in=scope.current()["types"])
    if scope.current()["reps"]:
        qs = qs.filter(rep_id__in=scope.current()["reps"])
    if rep:
        qs = qs.filter(rep_id=rep)
    rows = [{
        "when": e.occurred_at, "rep": e.rep.name if e.rep_id else "", "action": e.get_action_display(),
        "outcome": "Refused" if e.blocked else ("No location" if e.verdict == "no_fix" else "Allowed"),
        "nearest_area": e.fence.name if e.fence_id else "", "distance_km": str(round((e.distance_m or 0) / 1000, 2)) if e.distance_m else "",
        "customer": e.customer.name if e.customer_id else "", "document": e.document_number,
        "lat": str(e.gps_lat or ""), "lng": str(e.gps_lng or ""),
    } for e in qs[:5000]]
    return {"columns": ["when", "rep", "action", "outcome", "nearest_area", "distance_km", "customer", "document", "lat", "lng"],
            "rows": rows, "totals": {"count": str(len(rows)), "refused": str(sum(1 for r in rows if r["outcome"] == "Refused"))}}


def area_coverage(**_):
    """Each working area: who covers it, how big it is, and how many customers fall inside."""
    from apps.partners.geofence import GeoFenceService, area_km2
    from apps.partners.models import GeoFence

    rows = []
    for f in GeoFence.objects.prefetch_related("reps"):
        inside = GeoFenceService.customers_in(f)
        rows.append({"area": f.name, "type": f.get_type_display(), "size_km2": str(area_km2(f)),
                     "reps": ", ".join(r.name for r in f.reps.all()) or "— not assigned —",
                     "customers": str(len(inside)), "active": f.is_active})
    rows.sort(key=lambda r: -int(r["customers"]))
    return {"columns": ["area", "type", "size_km2", "reps", "customers", "active"], "rows": rows,
            "totals": {"areas": str(len(rows)), "customers": str(sum(int(r["customers"]) for r in rows))}}


def customers_without_area(**_):
    """Customers no area covers — either the pin is missing, or nobody's area reaches them."""
    from apps.partners.geofence import GeoFenceService
    from apps.partners.models import Customer, GeoFence

    covered = set()
    for f in GeoFence.objects.filter(is_active=True):
        covered.update(c.pk for c in GeoFenceService.customers_in(f))
    rows = []
    for c in Customer.objects.filter(status="active").filter(scope.customer_q()).select_related("route", "territory")[:5000]:
        if c.pk in covered:
            continue
        rows.append({"customer": c.name, "code": c.code, "city": c.city, "route": c.route.name if c.route_id else "",
                     "territory": c.territory.name if c.territory_id else "",
                     "why": "No pin on the map" if c.gps_lat is None else "Outside every area",
                     "reps": ", ".join(r.name for r in c.assigned_reps.all())})
    return {"columns": ["customer", "code", "city", "route", "territory", "why", "reps"], "rows": rows,
            "totals": {"count": str(len(rows)), "no_pin": str(sum(1 for r in rows if r["why"] == "No pin on the map"))}}


def q2(v):
    from decimal import Decimal

    return Decimal(v).quantize(Decimal("0.01"))


def stock_report(date_from=None, date_to=None, category=None, search=None, show_zero=None, **_):
    """
    The owner's stock report (21 Oct 2026, modelled on his InvoiceFlow screen): one row per product with the
    period's story in quantities AND values — opening, purchased, issued, wastage, returns, closing — valued
    at each movement's own cost (opening at the running average).
    """
    from collections import defaultdict
    from decimal import Decimal

    from django.utils import timezone

    from apps.inventory.models import StockMovement

    start = date_from or timezone.localdate().replace(day=1)
    end = date_to or timezone.localdate()
    IN_BUCKETS = {"grn": "purchase", "transfer_in": "purchase"}
    OUT_BUCKETS = {"sale_dispatch": "issue", "transfer_out": "issue", "wastage": "wastage"}
    ADJUST_TYPES = {"adjustment", "count_variance", "grn_cancelled"}
    # goods sent back to the supplier have a column of their own (owner, 30 Dec 2026): under Return they netted off what customers gave back
    RETURN_BUCKETS = {"sales_return": "return", "delivery_return": "return", "return_cancelled": "return"}

    if not show_zero or str(show_zero).strip().lower() in ("0", "false", "no", "off"):
        show_zero = False
    qs = StockMovement.objects.select_related("variant__product__category").filter(occurred_at__date__lte=end)
    if category:
        qs = qs.filter(variant__product__category_id=category)
    if search:
        qs = qs.filter(variant__product__name__icontains=search) | qs.filter(variant__sku__icontains=search)

    per = defaultdict(lambda: defaultdict(Decimal))
    names, prices = {}, {}
    for m in qs:
        key = m.variant_id
        names[key] = m.variant.product.name if m.variant.name == m.variant.product.name else m.variant.name
        prices[key] = m.unit_cost or prices.get(key) or Decimal("0")
        value = (m.qty or 0) * (m.unit_cost or 0)
        # the company's own day (Karachi), as the filter above reads it — a movement at 2 am on the 1st was the 31st in UTC
        if timezone.localtime(m.occurred_at).date() < start:
            per[key]["opening_qty"] += m.qty
            per[key]["opening_value"] += value
            continue
        if m.movement_type == "issue_cancelled":
            per[key]["issue_qty"] -= m.qty
            per[key]["issue_value"] -= value
            continue
        if m.movement_type in ADJUST_TYPES:
            per[key]["adjust_qty"] += m.qty          # signed: an increase adds, a decrease subtracts
            per[key]["adjust_value"] += value
            continue
        if m.movement_type == "purchase_return":
            per[key]["preturn_qty"] += -m.qty
            per[key]["preturn_value"] += -value
            continue
        bucket = IN_BUCKETS.get(m.movement_type) or OUT_BUCKETS.get(m.movement_type) or RETURN_BUCKETS.get(m.movement_type)
        if m.movement_type == "opening":
            per[key]["opening_qty"] += m.qty
            per[key]["opening_value"] += value
        elif bucket == "purchase":
            per[key]["purchase_qty"] += m.qty
            per[key]["purchase_value"] += value
        elif bucket == "issue":
            per[key]["issue_qty"] += -m.qty
            per[key]["issue_value"] += -value
        elif bucket == "wastage":
            per[key]["wastage_qty"] += -m.qty
            per[key]["wastage_value"] += -value
        elif bucket == "return":
            per[key]["return_qty"] += m.qty
            per[key]["return_value"] += value

    rows = []
    for key, b in sorted(per.items(), key=lambda kv: names.get(kv[0], "")):
        closing_qty = b["opening_qty"] + b["purchase_qty"] - b["preturn_qty"] + b["return_qty"] + b["adjust_qty"] - b["issue_qty"] - b["wastage_qty"]
        closing_value = b["opening_value"] + b["purchase_value"] - b["preturn_value"] + b["return_value"] + b["adjust_value"] - b["issue_value"] - b["wastage_value"]
        if not show_zero and all(not b[f] for f in ("opening_qty", "purchase_qty", "preturn_qty", "issue_qty", "wastage_qty", "return_qty", "adjust_qty")):
            continue
        rows.append({
            "sr": str(len(rows) + 1),
            "item": names.get(key, ""), "price": str(prices.get(key) or 0),
            "opening_qty": str(b["opening_qty"]), "opening_value": str(q2(b["opening_value"])),
            "purchase_qty": str(b["purchase_qty"]), "purchase_value": str(q2(b["purchase_value"])),
            "preturn_qty": str(b["preturn_qty"]), "preturn_value": str(q2(b["preturn_value"])),
            "issue_qty": str(b["issue_qty"]), "issue_value": str(q2(b["issue_value"])),
            "wastage_qty": str(b["wastage_qty"]), "wastage_value": str(q2(b["wastage_value"])),
            "return_qty": str(b["return_qty"]), "return_value": str(q2(b["return_value"])),
            "adjust_qty": str(b["adjust_qty"]), "adjust_value": str(q2(b["adjust_value"])),
            "closing_qty": str(closing_qty), "closing_value": str(q2(closing_value)),
        })
    groups = ("opening", "purchase", "preturn", "issue", "wastage", "return", "adjust", "closing")
    totals = {f"{g}_{k}": str(q2(sum(Decimal(r[f"{g}_{k}"]) for r in rows))) for g in groups for k in ("qty", "value")}
    qty_price = ["Stock Qty", "Stock Price"]
    # the cards (owner, 2 Dec 2026: "value in cards is wrong" — all seven read "Stock Price"): each named for its column
    # group, its value in rupees and its quantity under it
    names = {"opening": "Opening", "purchase": "Purchase", "preturn": "Purchase Return", "issue": "Issuance", "wastage": "Wastage", "return": "Return", "adjust": "Adjustment", "closing": "Closing"}
    tones = {"purchase": "success", "preturn": "warning", "issue": "info", "wastage": "danger", "return": "purple", "adjust": "secondary"}
    summary = [{"label": names[g], "value": totals[f"{g}_value"], "sub": f"{Decimal(totals[f'{g}_qty']).normalize():,f} pcs", "tone": tones.get(g, "primary")} for g in groups]
    return {
        "summary": summary,
        "columns": ["sr", "item", "price", "opening_qty", "opening_value", "purchase_qty", "purchase_value", "preturn_qty", "preturn_value",
                    "issue_qty", "issue_value", "wastage_qty", "wastage_value", "return_qty", "return_value",
                    "adjust_qty", "adjust_value", "closing_qty", "closing_value"],
        # the two-row heading the owner wants: group names over Stock Qty / Stock Price pairs
        "header_groups": [{"label": "", "span": 1}, {"label": "", "span": 1}, {"label": "", "span": 1},
                          {"label": "Opening", "span": 2}, {"label": "Purchase", "span": 2}, {"label": "Purchase Return", "span": 2},
                          {"label": "Issuance", "span": 2}, {"label": "Wastage", "span": 2},
                          {"label": "Return", "span": 2}, {"label": "Adjustment", "span": 2},
                          {"label": "Closing", "span": 2}],
        "text_columns": ["sr"],
        "column_labels": {"sr": "Sr No", "item": "Items", "price": "Price",
                          **{f"{g}_qty": qty_price[0] for g in groups},
                          **{f"{g}_value": qty_price[1] for g in groups}},
        # the reference design tints movement quantities: in green, out red, closing bold
        "column_styles": {"purchase_qty": "success", "preturn_qty": "danger", "issue_qty": "danger", "wastage_qty": "danger",
                          "return_qty": "danger", "closing_qty": "bold", "closing_value": "bold"},
        "rows": rows, "totals": totals,
    }


def sales_tax_register(date_from=None, date_to=None, **_):
    """The sales-tax return's working paper (owner, 26 Oct 2026): every FBR-taxed invoice and every
    posted credit note that reverses one, with the buyer's registration and the FBR filing state.
    Credit notes carry negative figures so the totals are the period's net output tax."""
    from apps.sales.models import CreditNote, SalesInvoice

    rows = []
    inv_qs = _window(SalesInvoice.objects.filter(status__in=["posted", "partially_paid", "paid", "overdue", "returned"]).filter(scope.invoice_q()),
                     "date", date_from, date_to)
    inv_qs = inv_qs.filter(Q(force_tax_type__isnull=False) | Q(tax1_total__gt=0)).select_related("customer")
    for i in inv_qs:
        f = getattr(i, "fbr_filing", None)
        rows.append({"date": i.date, "doc": "Invoice", "number": i.number, "customer": i.customer.name,
                     "ntn_cnic": (i.customer.ntn or i.customer.cnic or "").strip(),
                     "registration": i.customer.fbr_registration_type or "",
                     "taxable_value": str(i.subtotal - i.discount), "sales_tax": str(i.tax1_total),
                     "fed": str(i.fed_total), "extra_tax": str(i.extra_tax_total), "further_tax": str(i.further_tax_total),
                     "wht": str(i.wht_total), "advance_tax": str(i.advance_tax_total), "total": str(i.total),
                     "fbr_status": (f.status if f is not None else "") or "not filed",
                     "fbr_number": (f.fbr_invoice_number if f is not None else "") or ""})
    cn_qs = _window(CreditNote.objects.filter(Q(tax1_total__gt=0) | Q(fed_total__gt=0) | Q(extra_tax_total__gt=0)
                                              | Q(further_tax_total__gt=0) | Q(wht_total__gt=0), status="posted").filter(scope.credit_q()),
                    "date", date_from, date_to)
    for c in cn_qs.select_related("customer", "invoice"):
        rows.append({"date": c.date, "doc": "Credit note", "number": c.number, "customer": c.customer.name,
                     "ntn_cnic": (c.customer.ntn or c.customer.cnic or "").strip(),
                     "registration": c.customer.fbr_registration_type or "",
                     "taxable_value": str(-(c.subtotal - c.discount)), "sales_tax": str(-c.tax1_total),
                     "fed": str(-c.fed_total), "extra_tax": str(-c.extra_tax_total), "further_tax": str(-c.further_tax_total),
                     "wht": str(-c.wht_total), "advance_tax": str(-c.advance_tax_total), "total": str(-c.total),
                     "fbr_status": f"against {c.invoice.number}" if c.invoice_id else "standalone", "fbr_number": ""})
    rows.sort(key=lambda r: (str(r["date"]), r["number"]))
    money = ("taxable_value", "sales_tax", "fed", "extra_tax", "further_tax", "wht", "advance_tax", "total")
    totals = {k: str(sum((Decimal(r[k]) for r in rows), Z)) for k in money}
    # FED / Extra / Further / WHT / advance income tax columns appear once any document in the period carries them
    # (owner 26 / 31 Oct 2026) — total is what the buyers owe: with the advance tax, net of WHT
    others = [k for k in ("fed", "extra_tax", "further_tax", "wht", "advance_tax") if any(Decimal(r[k]) for r in rows)]
    return {"columns": ["date", "doc", "number", "customer", "ntn_cnic", "registration", "taxable_value",
                        "sales_tax", *others, "total", "fbr_status", "fbr_number"], "rows": rows, "totals": totals}


def advance_tax_register(date_from=None, date_to=None, customer=None, **_):
    """
    Advance income tax, section 236G/236H (owner, 31 Oct 2026) — the working paper for the withholding statement and the
    deposit: every posted invoice that charged it, on its Grand Total at the customer's rate, and every return that gave
    some back (negative), with the buyer's NTN/CNIC. Owner, 26 Dec 2026: "how much i have to pay fbr and how much customers
    have to pay": per bill what the customer pays FBR himself (with his CPR No.), what we pay FBR, what the customer has
    paid us of it and what not yet; cards add Paid To FBR and Left To Pay FBR from the books (sales/advance_tax.py, as
    the Advance income tax by customer report and the tax summary read them).
    """
    from apps.sales import advance_tax

    rows, whole = advance_tax.figures(date_from, date_to, scope.many(customer))
    cols = ["date", "doc", "number", "customer", "ntn_cnic", "registration", "grand_total", "rate", *advance_tax.TAX_COLUMNS, "cpr"]
    return {"columns": cols, "column_labels": dict(advance_tax.TAX_LABELS), "rows": rows, "summary": advance_tax.cards(rows, whole), "action": advance_tax.pay_fbr(whole),
            "totals": {k: str(sum((Decimal(r[k]) for r in rows), Z)) for k in ("grand_total", *advance_tax.TAX_COLUMNS)}, "text_columns": ["cpr", "ntn_cnic"],
            "links": {"number": {"to": "/app/sales/invoices/", "id": "invoice_id"}, "customer": {"to": "/app/customers/", "id": "customer_id"}}}


def advance_tax_by_customer(date_from=None, date_to=None, customer=None, **_):
    """
    The same figures, one row per customer (owner, 26 Dec 2026: "list of report as well which customer and how much"):
    bills, the tax charged, given back on returns, paid to FBR by the customer himself, what we pay FBR for him, received
    and not yet received. Its totals are the Advance income tax register's, for the same dates.
    """
    from apps.sales import advance_tax

    rows, whole = advance_tax.figures(date_from, date_to, scope.many(customer))
    keys = ("advance_tax", "given_back", "by_customer", "for_fbr", "received", "not_received")
    per = {}
    for r in rows:
        c = per.setdefault(r["customer_id"], {"key": r["customer_id"], "label": r["customer"], "ntn_cnic": r["ntn_cnic"], "invoices": 0, **{k: Z for k in keys}})
        bill = r["doc"] == "Invoice"
        c["invoices"] += 1 if bill else 0
        c["advance_tax" if bill else "given_back"] += Decimal(r["advance_tax"]) * (1 if bill else -1)
        for k in ("by_customer", "for_fbr", "received", "not_received"):
            c[k] += Decimal(r[k])
    called = _customer_names(per)
    out = sorted(per.values(), key=lambda c: (-c["for_fbr"], c["label"].lower()))
    for c in out:
        c["label"] = called.get(c["key"], c["label"])
        c.update({k: str(c[k]) for k in keys})
    cols = ["label", "ntn_cnic", "invoices", *keys]
    return {"columns": cols, "rows": out, "summary": advance_tax.cards(rows, whole), "action": advance_tax.pay_fbr(whole),
            "column_labels": {**advance_tax.TAX_LABELS, "label": "Customer Name", "invoices": "Invoices", "given_back": "Given Back On Returns"},
            "totals": {"invoices": sum(c["invoices"] for c in out), **{k: str(sum((Decimal(c[k]) for c in out), Z)) for k in keys}}, "text_columns": ["ntn_cnic"],
            "drill": {"column": "label", "report": "advance_tax_register", "param": "customer"}}
