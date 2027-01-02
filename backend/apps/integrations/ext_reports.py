"""
My reports on the phone (owner, 6 Dec 2026: "i want to show report related to it own data to user in mobile app as well.
like sale report, overude report etc."). The web's own reports, run for one person only:

- a sales rep sees what they sold and what their shops owe — the Sale Person filter is fixed to them, whatever the
  phone sends, and cost, margin and the company's share never leave the server;
- a delivery person sees their own days and trips;
- office staff on the phone see the company's figures, as far as their web report rights go.

GET /ext/v1/reports           — the reports this login may open, with their filters
GET /ext/v1/reports/<key>     — one report: columns (key, label, type), rows, totals, summary cards
GET /ext/v1/reports/<key>?view=web — the same report in the web page's shape (the rep and company portal), and
    ?format=pdf|xlsx|csv its files (owner, 17 Dec 2026: "Keune reporting should be same like other report")
GET /ext/v1/reports/<key>/options?filter=customer|product|sale_person — what a filter of it may pick, within this login's own view
GET /ext/v1/company-reports/<key> — an office login (management, 13 Dec 2026): any web report its role may open, the
                                    whole company's figures, in the same shape; listed under `company` above
"""
import re
import uuid
from datetime import date

from django.utils import timezone
from rest_framework.response import Response

from apps.core.exceptions import DomainError
from apps.core.permissions import has_tenant_perm

from .ext_views import ExtBase

SALES = ["external.view_own_orders", "external.view_prices"]
OWED = ["external.view_customer_outstanding"]
ORDERS = ["external.view_own_orders"]
INSIDE = ["company_share", "cogs", "gross_margin", "margin_pct", "cost_value", "fuel_cost"]   # the business's own figures
INSIDE_RE = re.compile(r"cost|cogs|margin|profit|company_share")   # any column or total that names them (Returns' totals had cost, 7 Dec 2026)

# key: (title, group, web report, who, phone permissions, columns left out, what it shows)
MY_REPORTS = {
    "my_sales": ("My Sales", "Sales", "sales_by_rep", "rep", SALES, ["label"],
                 "Cash and credit sales, returns, net sales, received and pending for the dates."),
    "sales_by_person": ("Sales by Sale Person", "Sales", "sales_by_rep", "rep", SALES, [],
                        "Every sale person's sales, returns, received and pending for the dates."),
    "shops_everyone": ("Sales by Shop (Everyone)", "Sales", "sales_by_customer", "rep", SALES, ["sale_person"],
                       "What every shop bought, whoever sold it, less what it returned."),
    "products_everyone": ("Sales by Product (Everyone)", "Sales", "sales_by_product", "rep", SALES, [],
                          "Each product sold by every sale person, less returns."),
    "daily_sales": ("Daily Sales", "Sales", "daily_sales", "rep", SALES, ["sale_person", "pdf"],
                    "Every invoice and return, one by one, with its payment status."),
    "sales_by_day": ("Sales by Day / Month", "Sales", "sales_by_period", "rep", SALES, [],
                     "Sales day by day (or month by month)."),
    "sales_by_shop": ("Sales by Shop", "Sales", "sales_by_customer", "rep", SALES, ["sale_person"],
                      "What each shop bought, less what it returned."),
    "sales_by_product": ("Sales by Product", "Sales", "product_by_rep", "rep", SALES, ["sale_person"],
                         "Each product sold, less returns."),
    "daily_sheet": ("Daily Sheet", "Sales", "rep_daily_sheet", "rep", SALES, ["name"],
                    "The daily sheet: shops visited, productive and new, units by product family, total today and till date."),
    "overdue": ("Payment Overdue", "Money owed", "overdue_list", "rep", OWED, ["sale_person"],
                "Invoices past their due date, oldest first, with the shop's phone."),
    "overdue_everyone": ("Payment Overdue (Everyone)", "Money owed", "overdue_list", "rep", OWED, [],
                         "Every shop's invoices past their due date, whoever sold them, oldest first."),
    "pending_payments": ("Pending Payments", "Money owed", "pending_payments", "rep", OWED, ["sale_person", "view"],
                         "Unpaid invoices, cash and credit, and when each falls due."),
    "shop_balances": ("Shop Balances by Age", "Money owed", "ar_ageing", "rep", OWED, [],
                      "What each shop owes: current, 1-30, 31-60, 61-90 and 90+ days."),
    "credit_limits": ("Credit Limits", "Money owed", "credit_utilisation", "rep", OWED, [],
                      "Each shop's credit limit, what it owes and what is left."),
    "returns": ("Returns", "Orders", "returns_report", "rep", ORDERS, ["rep"],
                "Goods that came back, back to stock or wastage, with the reason."),
    "pending_orders": ("Orders Not Delivered Yet", "Orders", "pending_orders", "rep", ORDERS, ["rep"],
                       "Orders still waiting to be delivered, and how old they are."),
    "cancelled_orders": ("Cancelled / Rejected Orders", "Orders", "rejected_orders", "rep", ORDERS, ["rep"],
                         "Orders cancelled or rejected, with the reason."),
    "my_deliveries": ("My Deliveries by Day", "Delivery", "rider_performance", "rider", [], ["rider"],
                      "Each day: trips, stops delivered, refused or shop closed, km, hours and cash collected."),
    "my_trips": ("My Trips", "Delivery", "trip_register", "rider", [], ["driver"],
                 "Every trip: stops, delivered, cash collected and the value loaded."),
}

# everyone's figures, not only the login's own: opened by the owner's tick alone (owner, 17 Dec 2026: "also add sale by person
# and my sale only in reports"), never because a role may see prices. Of the login's own company's products only
EVERYONE = {"sales_by_person", "shops_everyone", "products_everyone", "overdue_everyone"}
ROLE_LABELS = {"my_sales": "My Sales Only", "sales_by_person": "Sales by Sale Person (Everyone)", "overdue": "Payment Overdue (Own Only)",
               "sales_by_shop": "Sales by Shop (Own Only)", "sales_by_product": "Sales by Product (Own Only)"}   # as the role editor names them

# whole numbers and units, not money; percentages; dates
COUNTS = {"qty", "invoices", "trips", "stops", "delivered", "refused", "shop_closed", "sent_later", "moved", "receipts", "days_overdue",
          "age_days", "qty_pending", "visited_count", "productive_count", "new_count", "count", "planned_km", "actual_km", "hours",
          "avg_minutes_per_stop", "bills"}
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
QTY_RE = re.compile(r"^-?\d+\.\d{3}$")   # quantities carry three decimals, money two or four (the Daily Sheet's units read as money)
# a column with no value in any row is still money by its name (Pending Payments' cash_due when nothing is due in cash)
MONEY_NAME = re.compile(r"(^|_)(due|amount|balance|total|sales?|paid|received|pending|value|cash|credit|returns|limit|available|outstanding|current|"
                        r"discount|tax|net|collected)($|_)|^awaiting_delivery$|^\d+-\d+$|^\d+\+$")
# names and numbers of things: text even when they are all digits (Keune's batches) or a money word starts them (credit_note)
TEXT_NAMES = {"batch", "invoice", "order", "credit_note", "delivery_note", "number", "phone", "code", "item_code", "upc", "sku", "trip",
              "po", "grn", "bill", "reference", "supplier_invoice", "cheque_no", "ntn", "cnic", "sale_person"}
NOT_FILTERS = {"sale_person", "rep", "rider"}   # who it is about is never the phone's to choose


def _people(request):
    """Who this login is on the phone: ("rep", rep) / ("rider", user) — either, both, or ("staff", None)."""
    out = []
    m = getattr(request, "membership", None)
    key = getattr(request, "api_key", None)
    rep = m.supplier_rep if (m is not None and m.supplier_rep_id) else (key.rep if key is not None and key.rep_id else None)
    if rep is not None:
        out.append(("rep", rep))
    if m is not None:
        from apps.delivery.models import DeliveryTrip, Driver

        # a driver linked to this login, or a delivery person named on a trip (never by permission: the owner holds every one)
        if Driver.objects.filter(user=request.user, is_active=True).exists() or DeliveryTrip.objects.filter(delivery_rep=request.user).exists():
            out.append(("rider", request.user))
    return out


def _office(request):
    """An office login on the phone — no rep or driver behind it and no rep (external) rights."""
    m = getattr(request, "membership", None)
    return m is not None and not _people(request) and not any(p.startswith("external.") for p in m.permission_codenames())


def _allowed(request, view, who, perms, spec, key=None, phone_key=""):
    roles = dict(_people(request))
    if roles:
        if who not in roles:
            return False
        from apps.accounts.page_permissions import phone_report_ticked

        # an external role may be given its reports one by one (owner, 17 Dec 2026); an API key was never ticked anything
        m = getattr(request, "membership", None)
        ticked = phone_report_ticked(m.permission_codenames() if m is not None else (), phone_key)
        if ticked is not None and not (m is not None and m.has_full_access()):
            return ticked
        try:
            for p in perms:
                view.perm(request, p)
        except DomainError:
            return False
        return True
    # office staff on the phone: the company's figures, as far as their web report rights go
    from apps.reports.registry import may_see

    m = getattr(request, "membership", None)
    if m is None or phone_key in EVERYONE or any(p.startswith("external.") for p in m.permission_codenames()):
        return False   # an office login's My Sales is everyone's already; a field login with no rep or driver behind it has no figures of its own
    return has_tenant_perm(request, "reports.view_report") and may_see(request, spec["perm"], key)


def _col_type(key, rows, month=False):
    if key in TEXT_NAMES or key.endswith(("_number", "_no")):
        return "text"
    if key.endswith("_pct") or key == "success_rate":
        return "pct"
    if key in COUNTS:
        return "number"
    sample = next((r.get(key) for r in rows if r.get(key) not in (None, "")), None)
    if isinstance(sample, date) or (isinstance(sample, str) and DATE_RE.match(sample)):
        return "month" if month and key == "period" else "date"
    if isinstance(sample, str) and QTY_RE.match(sample):
        return "number"
    if isinstance(sample, int) and not isinstance(sample, bool):
        return "number"
    if isinstance(sample, float) or (isinstance(sample, str) and re.match(r"^-?\d+(\.\d+)?$", sample)):
        return "money"
    if sample is None and MONEY_NAME.search(key):
        return "money"
    return "text"


def _card_type(card, cols):
    """What a summary card's value is, as a column's type: the column it names, else a count by its words, else money."""
    label = str(card.get("label", "")).strip().lower()
    for c in cols:
        if c["label"].strip().lower() == label:
            return c["type"]
    if "count" not in card and re.search(r"invoices|orders|shops|stops|trips|visits|bills|customers|qty|units", label):
        return "number"
    return "money"


def _filters(spec, office=False, everyone=False):
    """`everyone`: a report of every sale person's figures can be narrowed to some of them."""
    from apps.reports.scope import SCOPE_PARAMS

    # who a report is about is never a field login's to choose; an office login picks it like on the web
    params = [p for p in spec["params"] if office or p["name"] not in NOT_FILTERS]
    if not any(p["name"] == "customer_type" for p in params):
        params += [p for p in SCOPE_PARAMS if p["name"] == "customer_type"]
    if everyone:
        params += [p for p in SCOPE_PARAMS if p["name"] == "sale_person"]
    return [{k: v for k, v in p.items() if k in ("name", "type", "label", "options", "multi", "default")} for p in params]


class ExtReportsView(ExtBase):
    def get(self, request):
        from apps.reports.registry import OPENS_ON_MONTH, REPORTS

        # a client that fills its pick lists from /reports/<key>/options also gets the Sale Person filter; the phone does not ask yet
        picks = request.query_params.get("options") == "1"
        out = []
        for key, (title, group, base, who, perms, _hide, about) in MY_REPORTS.items():
            spec = REPORTS[base]
            if _allowed(request, self, who, perms, spec, base, key):
                row = {"key": key, "title": title, "group": group, "about": about, "filters": _filters(spec, everyone=picks and key in EVERYONE)}
                if picks:
                    row |= {"opens_on": "month" if base in OPENS_ON_MONTH else "today", "preset_sets": spec.get("preset_sets")}
                out.append(row)
        return Response({"results": out, "as": [w for w, _ in _people(request)] or ["staff"], "company": _company_list(request)})


def _company_list(request):
    """
    Every web report an office login may open (owner, 13 Dec 2026: management sees on the phone what was chosen for it
    on the web), by area, with all its filters. Run each with GET /ext/v1/company-reports/<key>. Field logins get none.
    """
    from apps.reports.registry import AREA_LABELS, REPORTS, open_reports

    if not _office(request):
        return []
    return [{"key": k, "title": REPORTS[k]["title"], "group": AREA_LABELS.get(REPORTS[k]["area"], REPORTS[k]["area"].title()),
             "filters": _filters(REPORTS[k], office=True)} for k in open_reports(request)]


class ExtReportRunView(ExtBase):
    not_filters = NOT_FILTERS

    def resolve(self, request, key):
        """(title, web report key, its spec, columns left out) — or refused."""
        from apps.reports.registry import REPORTS

        if key not in MY_REPORTS:
            raise DomainError(f"Unknown report {key}.", status_code=404)
        title, _group, base, who, perms, hide, _about = MY_REPORTS[key]
        spec = REPORTS[base]
        if not _allowed(request, self, who, perms, spec, base, key):
            raise DomainError("You cannot open this report.", status_code=403)
        return title, base, spec, hide, who

    def get(self, request, key):
        fmt = request.query_params.get("format") or "json"
        if fmt not in ("json", "csv", "xlsx", "pdf"):
            raise DomainError("format must be json, csv, xlsx or pdf", status_code=400)
        if fmt != "json" and not _people(request) and not has_tenant_perm(request, "reports.export_reports"):
            raise DomainError("You cannot export reports.", status_code=403)   # an office login, as on the web
        if fmt == "xlsx":
            from apps.core.plan_limits import effective_features

            if not effective_features(request.tenant).get("excel_export"):
                raise DomainError("Excel export is not enabled for your plan.", status_code=403)
        ran = self.run(request, key)
        if fmt != "json":
            return self.as_file(request, key, fmt, ran)
        return Response(self.as_page(ran) if request.query_params.get("view") == "web" else self.as_phone(key, ran))

    def run(self, request, key):
        """The report for this login: its figures, and which columns stay on the server."""
        from apps.reports.exporters import plain_figures
        from apps.reports.views import DATE_PARAMS
        from apps.reports.scope import scoped

        title, base, spec, hide, who = self.resolve(request, key)
        NOT_FILTERS = self.not_filters  # noqa: N806 — a field login never picks who; an office login does
        roles = dict(_people(request))
        today = timezone.localdate()
        q, params = request.query_params, {}
        names = {p["name"] for p in spec["params"]}
        for p in spec["params"]:
            name = p["name"]
            if name in NOT_FILTERS:
                continue
            v = q.get(name)
            if v in (None, ""):
                d = p.get("default")
                if name in ("date_from", "date_to", "as_of") and d in (None, "today"):
                    params[name] = today   # the phone opens on today; a report whose dates may be left out ("") runs on all
                elif d not in (None, ""):
                    params[name] = d
                continue
            if p["type"] == "date" or name in DATE_PARAMS:
                try:
                    v = date.fromisoformat(v)
                except ValueError:
                    raise DomainError(f"{name} must be a date like 2026-12-06.", status_code=400) from None
            elif p["type"] == "number":
                v = int(v)
            params[name] = v
        if "date_from" in params and "date_to" in params and params["date_from"] > params["date_to"]:
            raise DomainError("date_from is after date_to.", status_code=400)
        reps = supplier = None
        if roles:
            if who == "rep":
                rep = roles["rep"]
                reps, supplier = (_uuids(q.get("sale_person")), rep.supplier_id) if key in EVERYONE else ([str(rep.pk)], None)
                if "rep" in names or base in ("product_by_rep", "rep_daily_sheet"):
                    params["rep"] = str(rep.pk)
            else:
                params["rider"] = str(roles["rider"].pk)
        if not roles and who == "office":
            reps = q.get("sale_person") or None   # an office login filters by sale person as on the web
        with scoped(q.get("customer_type"), reps, supplier):
            result = plain_figures(spec["query"](**params))
        leave_out = set(hide) | (set(INSIDE) if roles else set())
        inside = (lambda k: k in leave_out or bool(INSIDE_RE.search(k))) if roles else (lambda k: k in leave_out)
        return {"title": title, "base": base, "spec": spec, "params": params, "result": result, "inside": inside, "roles": roles,
                "everyone": key in EVERYONE, "sale_person": ",".join(reps or []) if key in EVERYONE else "", "who": who, "customer_type": q.get("customer_type") or ""}

    def as_page(self, ran):
        """
        The result as the web's own report page reads it, less what this login must not see: only the columns left, and of
        each row only what they show. No link into the office, which this login cannot open.
        """
        result, inside = ran["result"], ran["inside"]
        if ran["everyone"]:
            # every sale person's figures: whose shop it is may be read (it is the report's own filter)
            hidden, inside = inside, (lambda k: k != "sale_person" and hidden(k))
        cols = [c for c in result.get("columns", []) if not inside(c)]
        out = {"columns": cols}
        if result.get("export_columns"):
            out["export_columns"] = [c for c in result["export_columns"] if not inside(c)]
        # a small line under a cell; "sold_by" names the sale person, so it goes where that column goes
        beside = lambda m: {c: k for c, k in (result.get(m) or {}).items() if c in cols and not inside(k) and not (k == "sold_by" and inside("sale_person"))}  # noqa: E731
        out["notes"], out["tags"] = beside("notes"), beside("tags")
        show = dict.fromkeys([*cols, *out.get("export_columns", ()), *out["notes"].values(), *out["tags"].values(), "kind", "level", "is_group"])
        out["rows"] = [{k: r[k] for k in show if k in r} for r in result.get("rows", [])]
        # a note that opens its invoices (Sales by Sale Person's Awaiting Delivery, owner 2 Jan 2027: "need same for keune
        # reporting"): the list goes too, without the ids that link into the office
        out["note_lists"] = {c: v for c, v in (result.get("note_lists") or {}).items() if c in out["notes"]}
        for row, r in zip(out["rows"], result.get("rows", [])):
            for v in out["note_lists"].values():
                if r.get(v["rows"]):
                    row[v["rows"]] = [{k: x for k, x in item.items() if k != "id" and not k.endswith("_id")} for item in r[v["rows"]]]
        out["totals"] = {k: v for k, v in (result.get("totals") or {}).items() if not inside(k)}
        out["column_labels"] = {k: v for k, v in (result.get("column_labels") or {}).items() if not inside(k)}
        out["column_styles"] = {k: v for k, v in (result.get("column_styles") or {}).items() if k in cols}
        out["summary"] = [c for c in (result.get("summary") or []) if not (ran["roles"] and INSIDE_RE.search(str(c.get("label", "")).lower().replace(" ", "_")))]
        for k in ("text_columns", "merge_down"):
            if result.get(k):
                out[k] = [c for c in result[k] if not inside(c)]
        for k in ("totals_in_rows", "faint_zeros", "plain_header", "column_lines", "title_suffix"):
            if result.get(k):
                out[k] = result[k]
        if result.get("header_groups"):
            groups, at = [], 0
            for g in result["header_groups"]:
                span = sum(1 for c in result["columns"][at:at + g["span"]] if c in cols)
                at += g["span"]
                if span:
                    groups.append({**g, "span": span})
            out["header_groups"] = groups
        return {**out, "title": f"{ran['title']}: {result['title_suffix']}" if result.get("title_suffix") else ran["title"]}

    def as_file(self, request, key, fmt, ran):
        from django.http import HttpResponse

        from apps.reports.exporters import to_csv, to_pdf, to_xlsx, without_columns
        from apps.reports.views import named_params

        page = self.as_page(ran)
        hide = [c for c in request.query_params.get("hide_columns", "").split(",") if c]
        if hide:
            page = without_columns(page, hide)
        title = page["title"]
        if fmt == "csv":
            data, ct = to_csv(page, title), "text/csv"
        elif fmt == "xlsx":
            data, ct = to_xlsx(page, title), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        else:
            spec = {"params": _filters(ran["spec"], everyone=ran["everyone"])}
            named = {p["name"] for p in spec["params"]}
            # what was picked; whose own report it is by name, never an id
            picked = {**{k: v for k, v in ran["params"].items() if k in named}, "customer_type": ran["customer_type"], "sale_person": ran["sale_person"]}
            heading = named_params(spec, {k: v for k, v in picked.items() if v not in (None, "")})
            if ran["who"] == "rep" and not ran["everyone"] and "rep" in ran["roles"]:
                heading["sale_person"] = ran["roles"]["rep"].name
            labels = {"sale_person": "Sale Person", **{p["name"]: p["label"] for p in spec["params"] if p.get("label")}}
            data, ct = to_pdf(page, title, request.tenant, heading, labels), "application/pdf"
        resp = HttpResponse(data, content_type=ct)
        resp["Content-Disposition"] = f'{"inline" if fmt == "pdf" else "attachment"}; filename="{key}.{fmt}"'
        return resp

    def as_phone(self, key, ran):
        title, base, params, result, inside, roles = (ran[k] for k in ("title", "base", "params", "result", "inside", "roles"))
        NOT_FILTERS = self.not_filters  # noqa: N806
        labels = result.get("column_labels") or {}
        cols = [c for c in result.get("columns", []) if not inside(c)]
        rows = [{**{c: r.get(c) for c in cols}, **{k: v for k, v in r.items() if k.endswith("_id") and v}} for r in result.get("rows", [])]
        _with_order_ids(rows)
        totals = {k: v for k, v in (result.get("totals") or {}).items() if not inside(k)}
        summary = result.get("summary")
        if base == "sales_by_rep" and not summary:
            # the totals, not the first row: an office login's cards are the whole company's (mobile AI, 16 Dec 2026)
            summary = [{"label": labels.get(c, c), "value": str(totals.get(c) or 0), "type": "number" if c == "invoices" else "money"} for c in
                       ("total_sale", "cash_sale", "credit_sale", "awaiting_delivery", "delivered_sale", "returns", "settlement", "net_sale", "received", "pending", "invoices")]
        month = str(params.get("granularity", "")).lower() == "month"
        columns = [{"key": c, "label": labels.get(c) or c.replace("_", " ").title(), "type": _col_type(c, rows, month)} for c in cols]
        summary = [{**card, "type": card.get("type") or _card_type(card, columns)} for card in (summary or []) if not (roles and INSIDE_RE.search(str(card.get("label", "")).lower().replace(" ", "_")))]
        return {
            "key": key, "title": title, "params": {k: str(v) for k, v in params.items() if k not in NOT_FILTERS},
            "columns": columns, "rows": rows, "totals": totals, "summary": summary,
            # the report's totals are rows of its own (the Daily Sheet's total line), not the totals object
            "totals_in_rows": bool(result.get("totals_in_rows")),
        }


class ExtReportOptionsView(ExtReportRunView):
    """
    GET /ext/v1/reports/<key>/options?filter=customer|product|sale_person — every choice of one filter of a report this login
    opens: {"results": [{value, label, sub, search}]}. Only names the report itself can show: a rep's own shops, the
    company's own products, the sale persons of a report of everyone.
    """

    def get(self, request, key):
        from django.db.models import Q

        from apps.catalog.models import ProductVariant
        from apps.partners.models import Customer, SupplierRep
        from apps.partners.views import sale_person_ids
        from apps.reports.scope import invoice_q, scoped
        from apps.sales.models import SalesInvoice, SalesInvoiceLine

        _title, _base, spec, _hide, who = self.resolve(request, key)
        name = request.query_params.get("filter") or ""
        kind = next((p["type"] for p in _filters(spec, everyone=key in EVERYONE) if p["name"] == name), None)
        if kind not in ("customer", "variant", "rep"):
            raise DomainError(f"No list for {name}.", status_code=404)
        rep = dict(_people(request)).get("rep") if who == "rep" else None
        supplier = rep.supplier_id if rep is not None else None
        if kind == "customer":
            qs = Customer.objects.all()
            if rep is not None and key in EVERYONE:
                qs = qs.filter(pk__in=SalesInvoiceLine.objects.filter(variant__product__supplier_id=supplier).values("invoice__customer_id"))
            elif rep is not None:
                with scoped(None, [str(rep.pk)]):
                    qs = qs.filter(Q(pk__in=self.customers_qs(request).values("pk")) | Q(pk__in=SalesInvoice.objects.filter(invoice_q()).values("customer_id")))
            rows = [{"value": str(c.pk), "label": c.name, "sub": " · ".join(x for x in (c.code, c.address) if x), "search": f"{c.code or ''} {c.phone or ''} {c.address or ''}"}
                    for c in qs.order_by("name").only("id", "name", "code", "phone", "address")[:5000]]
        elif kind == "variant":
            qs = ProductVariant.objects.select_related("product").filter(is_active=True)
            if supplier is not None:
                qs = qs.filter(product__supplier_id=supplier)
            rows = [{"value": str(v.pk), "label": v.name, "search": " ".join(str(x) for x in (v.sku, v.product.item_code, v.product.upc, v.product.sku) if x)}
                    for v in qs.order_by("name")[:5000]]
        else:
            qs = SupplierRep.objects.filter(is_active=True, pk__in=sale_person_ids())
            if supplier is not None:
                qs = qs.filter(supplier_id=supplier)
            people = list(qs.order_by("name"))
            same = [r.name.strip().lower() for r in people]
            rows = [{"value": str(r.pk), "label": f"{r.name} ({r.code})" if same.count(r.name.strip().lower()) > 1 else r.name, "search": r.code} for r in people]
        return Response({"results": rows})


def _uuids(value):
    """The ids in a comma list; anything else in it is no choice at all."""
    out = []
    for v in str(value or "").split(","):
        try:
            out.append(str(uuid.UUID(v.strip())))
        except ValueError:
            continue
    return out or None


def _with_order_ids(rows):
    """An invoice row also names its order: the phone opens a rep's invoice PDF by order (mobile AI, 6 Dec 2026)."""
    ids = {r["invoice_id"] for r in rows if r.get("invoice_id")}
    if not ids:
        return
    from apps.sales.models import SalesInvoice

    orders = {str(i): str(o) for i, o in SalesInvoice.objects.filter(pk__in=ids, order_id__isnull=False).values_list("id", "order_id")}
    for r in rows:
        if orders.get(str(r.get("invoice_id"))):
            r["order_id"] = orders[str(r["invoice_id"])]


class ExtCompanyReportView(ExtReportRunView):
    """
    GET /ext/v1/company-reports/<key> — a web report for an office login on the phone (the management role, owner
    13 Dec 2026): the whole company's figures, exactly as far as its role's report choice goes, in the phone's shape.
    """

    not_filters = set()

    def resolve(self, request, key):
        from apps.core.plan_limits import effective_features
        from apps.reports.registry import REPORTS, may_see

        spec = REPORTS.get(key)
        if spec is None:
            raise DomainError(f"Unknown report {key}.", status_code=404)
        if not _office(request) or not has_tenant_perm(request, "reports.view_report") or not may_see(request, spec["perm"], key):
            raise DomainError("You cannot open this report.", status_code=403)
        if spec.get("feature") and not effective_features(request.tenant).get(spec["feature"]):
            raise DomainError("You cannot open this report.", status_code=403)
        return spec["title"], key, spec, [], "office"
