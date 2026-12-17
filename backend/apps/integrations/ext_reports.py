"""
My reports on the phone (owner, 6 Dec 2026: "i want to show report related to it own data to user in mobile app as well.
like sale report, overude report etc."). The web's own reports, run for one person only:

- a sales rep sees what they sold and what their shops owe — the Sale Person filter is fixed to them, whatever the
  phone sends, and cost, margin and the company's share never leave the server;
- a delivery person sees their own days and trips;
- office staff on the phone see the company's figures, as far as their web report rights go.

GET /ext/v1/reports           — the reports this login may open, with their filters
GET /ext/v1/reports/<key>     — one report: columns (key, label, type), rows, totals, summary cards
GET /ext/v1/company-reports/<key> — an office login (management, 13 Dec 2026): any web report its role may open, the
                                    whole company's figures, in the same shape; listed under `company` above
"""
import re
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
    "overdue": ("Overdue Invoices", "Money owed", "overdue_list", "rep", OWED, ["sale_person"],
                "Invoices past their due date, oldest first, with the shop's phone."),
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
EVERYONE = {"sales_by_person", "shops_everyone", "products_everyone"}
ROLE_LABELS = {"my_sales": "My Sales Only", "sales_by_person": "Sales by Sale Person (Everyone)",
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


def _filters(spec, office=False):
    from apps.reports.scope import SCOPE_PARAMS

    # who a report is about is never a field login's to choose; an office login picks it like on the web
    params = [p for p in spec["params"] if office or p["name"] not in NOT_FILTERS]
    if not any(p["name"] == "customer_type" for p in params):
        params += [p for p in SCOPE_PARAMS if p["name"] == "customer_type"]
    return [{k: v for k, v in p.items() if k in ("name", "type", "label", "options", "multi", "default")} for p in params]


class ExtReportsView(ExtBase):
    def get(self, request):
        from apps.reports.registry import REPORTS

        out = []
        for key, (title, group, base, who, perms, _hide, about) in MY_REPORTS.items():
            spec = REPORTS[base]
            if _allowed(request, self, who, perms, spec, base, key):
                out.append({"key": key, "title": title, "group": group, "about": about, "filters": _filters(spec)})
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
                reps, supplier = (None, rep.supplier_id) if key in EVERYONE else ([str(rep.pk)], None)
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
        labels = result.get("column_labels") or {}
        cols = [c for c in result.get("columns", []) if not inside(c)]
        rows = [{**{c: r.get(c) for c in cols}, **{k: v for k, v in r.items() if k.endswith("_id") and v}} for r in result.get("rows", [])]
        _with_order_ids(rows)
        totals = {k: v for k, v in (result.get("totals") or {}).items() if not inside(k)}
        summary = result.get("summary")
        if base == "sales_by_rep" and not summary:
            # the totals, not the first row: an office login's cards are the whole company's (mobile AI, 16 Dec 2026)
            summary = [{"label": labels.get(c, c), "value": str(totals.get(c) or 0), "type": "number" if c == "invoices" else "money"} for c in
                       ("total_sale", "cash_sale", "credit_sale", "awaiting_delivery", "delivered_sale", "returns", "net_sale", "received", "pending", "invoices")]
        month = str(params.get("granularity", "")).lower() == "month"
        columns = [{"key": c, "label": labels.get(c) or c.replace("_", " ").title(), "type": _col_type(c, rows, month)} for c in cols]
        summary = [{**card, "type": card.get("type") or _card_type(card, columns)} for card in (summary or []) if not (roles and INSIDE_RE.search(str(card.get("label", "")).lower().replace(" ", "_")))]
        return Response({
            "key": key, "title": title, "params": {k: str(v) for k, v in params.items() if k not in NOT_FILTERS},
            "columns": columns, "rows": rows, "totals": totals, "summary": summary,
            # the report's totals are rows of its own (the Daily Sheet's total line), not the totals object
            "totals_in_rows": bool(result.get("totals_in_rows")),
        })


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
