"""
ReportRegistry (§12): key → {title, area, params, query, permission}. Every report gets JSON, CSV, XLSX, PDF for free.
"""
from apps.accounting import reports as fin
from apps.reports import operational as ops
from apps.reports import ordered_received as received
from apps.reports import rep_daily

FIN = "accounting.view_financial_reports"
# The Reports page's View switch opens the operational reports. They asked for the old coarse
# "view_operational_reports", which the role editor has no switch for — so a role with Reports → View on still saw
# only the financial ones (TDN, 30 Oct 2026: asif.malik saw 16 of 64). A role holding the old codename still gets
# them: expand() turns it into this one.
OPS = "reports.view_report"
# the Financial switch may store either codename — either one opens the financial reports
ALTERNATIVES = {FIN: (FIN, "reports.view_financial_reports")}


def chosen_for(request):
    """The report keys this caller was given one by one, or None when its Reports switches decide (cached per request)."""
    if not hasattr(request, "_chosen_reports"):
        from apps.accounts.page_permissions import chosen_reports

        m = getattr(request, "membership", None)
        request._chosen_reports = None if (m is None or m.has_full_access()) else chosen_reports(m.permission_codenames())
    return request._chosen_reports


def may_see(request, perm, key=None):
    """
    Whether this caller may open a report needing `perm` (its alternatives count). A role limited to chosen reports
    (owner, 13 Dec 2026: the management role) opens exactly those — `key` names the report — whatever `perm` says.
    """
    from apps.core.permissions import has_tenant_perm

    if key is not None:
        chosen = chosen_for(request)
        if chosen is not None:
            return key in chosen
    return any(has_tenant_perm(request, p) for p in ALTERNATIVES.get(perm, (perm,)))


def open_reports(request):
    """Every report key this login may open — for /me, so the web menu and the phone show only those."""
    from apps.core.permissions import has_tenant_perm
    from apps.core.plan_limits import effective_features

    if not has_tenant_perm(request, "reports.view_report"):
        return []
    feats = effective_features(request.tenant)
    return [k for k, s in REPORTS.items() if may_see(request, s["perm"], k) and (not s.get("feature") or feats.get(s["feature"]))]

DATE_RANGE = [{"name": "date_from", "type": "date"}, {"name": "date_to", "type": "date"}]
AS_OF = [{"name": "as_of", "type": "date"}]
WAREHOUSE = [{"name": "warehouse", "type": "warehouse"}]
# several products at once, searchable (owner, 7 Dec 2026, Sales by Product: "add a searchable dropdown for product and it should be
# multiselect as well")
PRODUCTS = {"name": "product", "type": "variant", "label": "Product", "multi": True}
MOVEMENT_TYPES = ["Opening", "Goods receipt", "Purchase return", "Sale dispatch", "Sales return", "Transfer out", "Transfer in", "Adjustment",
                  "Wastage", "Count variance", "Delivery return", "Receipt cancelled", "Issue reversed", "Return cancelled"]


# Customer type and sale person, several of each, on every report about customers and sales (owner, 2 Dec 2026: "add
# customer type and sale person in all report and option to multiselect as well"). Purchasing, stock, payables and the
# books have no customer or sale person to narrow by. Each report narrows its own documents (apps/reports/scope.py).
SCOPED = {
    "sales_by_product", "sales_by_brand", "sales_by_supplier", "daily_sales", "sales_by_customer", "sales_by_territory", "sales_by_route",
    "sales_by_rep", "product_by_rep", "out_of_area_activity", "customers_without_area", "sales_by_period", "order_fulfilment", "pending_orders",
    "dispatched_not_delivered", "returns_report", "rejected_orders", "customer_rejections", "scheme_cost", "discount_sharing", "company_claims",
    "ar_ageing", "collection_report", "pending_payments", "settlement_discounts", "overdue_list", "cheque_register", "credit_utilisation",
    "trip_register", "driver_performance", "delivery_success", "cash_per_trip",
    "sales_tax_register", "advance_tax_register", "advance_tax_by_customer", "gross_margin_by_supplier",
}
ONLY_TYPE = {"rep_daily_sheet"}            # one sale person's own sheet: its rep stays the one chosen
ONLY_PERSON = {"cash_with_reps"}           # cash a rep holds: no customer to type
REPORTS = {
    # ---- sales
    "sales_by_product": {"title": "Sales by product", "area": "sales", "params": DATE_RANGE + [PRODUCTS], "query": ops.sales_by_product, "perm": OPS, "saved_filters": False},
    "sales_by_brand": {"title": "Sales by brand", "area": "sales", "params": DATE_RANGE, "query": ops.sales_by_brand, "perm": OPS},
    "sales_by_supplier": {"title": "Sales by supplier (manufacturer)", "area": "sales", "params": DATE_RANGE, "query": ops.sales_by_supplier, "perm": OPS},
    "daily_sales": {"title": "Daily sale report", "area": "sales", "params": [{"name": "date_from", "type": "date", "default": "today"}, {"name": "date_to", "type": "date", "default": "today"},
                    {"name": "rep", "type": "rep", "label": "Sale Person"}, {"name": "payment_status", "type": "select", "options": ["", "Unpaid", "Partially Paid", "Paid", "Overdue", "Returned"]},
                    {"name": "show", "type": "select", "label": "Show", "options": ["Sales and returns", "Sales only", "Returns only"], "default": "Sales and returns"}],
                    "query": ops.daily_sales, "perm": OPS},
    "sales_by_customer": {"title": "Sales by customer", "area": "sales", "params": DATE_RANGE + [{"name": "customer", "type": "customer", "label": "Customer", "multi": True}], "query": ops.sales_by_customer, "perm": OPS, "saved_filters": False},
    "sales_by_territory": {"title": "Sales by area", "area": "sales", "params": DATE_RANGE, "query": ops.sales_by_territory, "perm": OPS},
    "sales_by_route": {"title": "Sales by route", "area": "sales", "params": DATE_RANGE, "query": ops.sales_by_route, "perm": OPS},
    "sales_by_rep": {"title": "Sales by Sale Person", "area": "sales", "params": DATE_RANGE + [
        {"name": "delivery", "type": "select", "label": "Sales", "options": list(ops.SALES_TO_SHOW), "default": ops.DELIVERED_SALES}], "query": ops.sales_by_rep, "perm": OPS},
    "product_by_rep": {"title": "Products by Sale Person", "area": "sales", "params": DATE_RANGE + [{"name": "rep", "type": "rep", "label": "Sale Person"}], "query": ops.product_by_rep, "perm": OPS},
    "rep_daily_sheet": {"title": "Sales by Sale Person — daily sheet", "area": "sales", "params": DATE_RANGE + [{"name": "rep", "type": "rep", "label": "Sale Person"}], "query": rep_daily.daily_sheet, "perm": OPS},
    "out_of_area_activity": {"title": "Out-of-area activity (working areas)", "area": "sales", "params": DATE_RANGE + [{"name": "rep", "type": "rep", "label": "Sale Person"}], "query": ops.out_of_area_activity, "perm": OPS},
    "area_coverage": {"title": "Working areas — coverage", "area": "sales", "params": [], "query": ops.area_coverage, "perm": OPS},
    "customers_without_area": {"title": "Customers in no working area", "area": "sales", "params": [], "query": ops.customers_without_area, "perm": OPS},
    "sales_by_period": {"title": "Sales by day / month", "area": "sales", "params": DATE_RANGE + [{"name": "granularity", "type": "select", "options": ["day", "month"]}], "query": ops.sales_by_period, "perm": OPS},
    "order_fulfilment": {"title": "Order fulfilment rate", "area": "sales", "params": DATE_RANGE, "query": ops.order_fulfilment, "perm": OPS},
    "pending_orders": {"title": "Pending orders / backorders", "area": "sales", "params": [], "query": ops.pending_orders, "perm": OPS},
    "dispatched_not_delivered": {"title": "Dispatched not delivered", "area": "sales", "params": [], "query": ops.dispatched_not_delivered, "perm": OPS},
    "returns_report": {"title": "Returns: back to stock / wastage", "area": "sales", "params": DATE_RANGE + [{"name": "result", "type": "select", "options": ["", "Back To Stock", "Wastage", "Not Back Yet"]}], "query": ops.returns_report, "perm": OPS},
    "rejected_orders": {"title": "Rejected / cancelled orders", "area": "sales", "params": DATE_RANGE, "query": ops.rejected_orders, "perm": OPS},
    # owner, 17 Dec 2026: who rejects their orders, and how often; opens on every order
    "customer_rejections": {"title": "Customer rejections", "area": "sales", "params": [
        {"name": "date_from", "type": "date", "default": ""}, {"name": "date_to", "type": "date", "default": ""},
        {"name": "at_least", "type": "select", "label": "Refused At Least", "options": ["1", "2", "3", "5", "10"], "default": "1"},
        {"name": "blocked", "type": "select", "label": "Customers", "options": ["", "Blocked Only"], "default": ""}], "query": ops.customer_rejections, "perm": OPS},
    "scheme_cost": {"title": "Scheme cost", "area": "sales", "params": DATE_RANGE, "query": ops.scheme_cost, "perm": OPS},
    # ---- purchasing
    # owner, 16 Dec 2026: ordered by PO against what came, with PO, supplier and product to search; opens on every order
    "ordered_vs_received": {"title": "Ordered vs Received (Purchase Orders)", "area": "purchasing", "params": [
        {"name": "date_from", "type": "date", "default": ""}, {"name": "date_to", "type": "date", "default": ""},
        {"name": "po", "type": "po", "label": "PO", "multi": True}, {"name": "supplier", "type": "supplier", "label": "Supplier", "multi": True}, PRODUCTS,
        {"name": "status", "type": "select", "label": "Status", "options": ["", *received.STATUSES]}, *WAREHOUSE,
        {"name": "show", "type": "select", "label": "Show", "options": list(received.VIEWS), "default": received.PRODUCT_WISE}],
        "query": received.ordered_vs_received, "perm": OPS},
    "purchase_register": {"title": "Purchase register", "area": "purchasing", "params": DATE_RANGE + [{"name": "supplier", "type": "supplier"}], "query": ops.purchase_register, "perm": OPS},
    "grn_register": {"title": "GRN register", "area": "purchasing", "params": DATE_RANGE, "query": ops.grn_register, "perm": OPS},
    "receipts_by_item": {"title": "Purchase receipts by item (boxes received, rejected, still due)", "area": "purchasing", "params": DATE_RANGE + [{"name": "supplier", "type": "supplier"}], "query": ops.receipts_by_item, "perm": OPS},
    "purchases_by_supplier": {"title": "Supplier-wise purchases", "area": "purchasing", "params": DATE_RANGE, "query": ops.purchases_by_supplier, "perm": OPS},
    "pending_pos": {"title": "Pending purchase orders", "area": "purchasing", "params": [], "query": ops.pending_pos, "perm": OPS},
    "price_variance": {"title": "Purchase price variance", "area": "purchasing", "params": DATE_RANGE, "query": ops.price_variance, "perm": OPS},
    "returns_to_supplier": {"title": "Returns to supplier", "area": "purchasing", "params": DATE_RANGE, "query": ops.returns_to_supplier, "perm": OPS},
    # ---- inventory
    # the side menu's Stock ledger page lives here (owner, 7 Dec 2026: "Stock Ledger report hid. show that and move to all reports"):
    # first in Inventory, every item or one, with the movement type to narrow it
    "stock_ledger": {"title": "Stock ledger", "area": "inventory", "params": DATE_RANGE + WAREHOUSE + [{"name": "variant", "type": "variant", "label": "Product"},
                     {"name": "type", "type": "select", "label": "Type", "options": ["", *MOVEMENT_TYPES]}], "query": ops.stock_ledger, "perm": OPS},
    "stock_inventory": {"title": "Stock Inventory", "area": "inventory", "params": WAREHOUSE + [{"name": "category", "type": "category"}, PRODUCTS], "query": ops.stock_inventory, "perm": OPS},
    # a finished stock count, item by item (owner, 30 Dec 2026)
    "stock_count_result": {"title": "Stock count result", "area": "inventory", "params": [{"name": "count", "type": "stock_count", "label": "Stock Count", "placeholder": "Last Finished"},
                           {"name": "show", "type": "select", "label": "Show", "options": ["", *ops.COUNT_SHOW]}], "query": ops.stock_count_result, "perm": OPS},
    "stock_summary": {"title": "Stock summary (in stock / dispatched / delivered)", "area": "inventory", "params": WAREHOUSE, "query": ops.stock_summary, "perm": OPS},
    "stock_report": {"title": "Stock report — opening, purchase, issuance, wastage, return, closing", "area": "inventory", "params": DATE_RANGE + [{"name": "category", "type": "category"}, {"name": "search", "type": "text"}, {"name": "show_zero", "type": "checkbox"}], "query": ops.stock_report, "perm": OPS},
    "movement_summary": {"title": "Movement summary by type", "area": "inventory", "params": DATE_RANGE + WAREHOUSE, "query": ops.movement_summary, "perm": OPS},
    "stock_valuation": {"title": "Stock valuation", "area": "inventory", "params": WAREHOUSE, "query": ops.stock_valuation, "perm": "inventory.view_valuation"},
    "stock_by_batch": {"title": "Stock by batch — quantity, expiry and value", "area": "inventory", "params": WAREHOUSE + [{"name": "variant", "type": "variant", "label": "Product"}], "query": ops.stock_by_batch, "perm": "inventory.view_valuation"},
    "stock_ageing": {"title": "Stock ageing (days in stock)", "area": "inventory", "params": WAREHOUSE + [{"name": "variant", "type": "variant", "label": "Product"}], "query": ops.stock_ageing, "perm": OPS},
    "expiry_report": {"title": "Expiry report", "area": "inventory", "params": WAREHOUSE + [{"name": "variant", "type": "variant", "label": "Product"}, {"name": "days", "type": "number", "default": 90}], "query": ops.expiry_report, "perm": OPS},
    "low_stock": {"title": "Low stock / reorder", "area": "inventory", "params": [], "query": ops.low_stock, "perm": OPS},
    "items_not_sold": {"title": "Items not sold", "area": "inventory", "params": [{"name": "days", "type": "number", "default": 30, "label": "Not Sold In Last (Days)"},
                       {"name": "supplier", "type": "supplier", "label": "Company"}, {"name": "show", "type": "select", "options": ["All active items", "In stock only"], "default": "All active items"}],
                       "query": ops.items_not_sold, "perm": OPS},
    "dead_stock": {"title": "Dead stock", "area": "inventory", "params": [], "query": ops.dead_stock, "perm": OPS},
    "wastage_by_reason": {"title": "Wastage & loss by reason", "area": "inventory", "params": DATE_RANGE, "query": ops.wastage_by_reason, "perm": OPS},
    "transfer_register": {"title": "Transfer register", "area": "inventory", "params": DATE_RANGE, "query": ops.transfer_register, "perm": OPS},
    "count_variance_history": {"title": "Count variance history", "area": "inventory", "params": DATE_RANGE, "query": ops.count_variance_history, "perm": OPS},
    # ---- delivery
    "trip_register": {"title": "Trip register", "area": "delivery", "params": DATE_RANGE, "query": ops.trip_register, "perm": OPS},
    "driver_performance": {"title": "Driver performance", "area": "delivery", "params": DATE_RANGE, "query": ops.driver_performance, "perm": OPS},
    "rider_performance": {"title": "Delivery Person Performance", "area": "delivery", "params": DATE_RANGE + [{"name": "rider", "type": "person", "label": "Delivery Person"}], "query": ops.rider_performance, "perm": OPS},
    "trip_cost": {"title": "Trip Km, Time & Fuel Cost", "area": "delivery",
                  "params": DATE_RANGE + [{"name": "rider", "type": "person", "label": "Delivery Person"}, {"name": "vehicle", "type": "vehicle", "label": "Vehicle"}],
                  "query": ops.trip_cost, "perm": OPS},
    "vehicle_usage": {"title": "Vehicle usage & running cost", "area": "delivery", "params": DATE_RANGE, "query": ops.vehicle_usage, "perm": OPS},
    "delivery_success": {"title": "Delivery success rate & undelivered reasons", "area": "delivery", "params": DATE_RANGE, "query": ops.delivery_success, "perm": OPS},
    "cash_per_trip": {"title": "Cash collected per trip", "area": "delivery", "params": DATE_RANGE, "query": ops.cash_per_trip, "perm": OPS},
    # ---- receivables / payables
    "ar_ageing": {"title": "Receivables ageing", "area": "receivables", "params": AS_OF + [{"name": "customer", "type": "customer"}], "query": fin.ar_ageing, "perm": OPS},
    "collection_report": {"title": "Collection report by staff / rep", "area": "receivables", "params": DATE_RANGE, "query": ops.collection_report, "perm": OPS},
    "cash_with_reps": {"title": "Cash with reps", "area": "receivables", "params": AS_OF, "query": fin.cash_with_reps, "perm": OPS},
    "pending_payments": {"title": "Pending payments: cash and credit", "area": "receivables",
                         # the invoice date, as on the invoice lists (owner, 6 Dec 2026): All dates unless a day or a period is picked, and
                         # picking one shows all of that period's unpaid bills, not only those due in the next 7 days
                         "params": [{"name": "date_from", "type": "date", "default": ""}, {"name": "date_to", "type": "date", "default": ""},
                                    {"name": "due_within", "type": "select", "label": "Show", "options": ["Next 7 days", "Next 14 days", "Next 30 days", "Overdue", "All pending", ops.AWAITING_SALES], "default": "Next 7 days"},
                                    {"name": "pay_type", "type": "select", "label": "Cash / Credit", "options": ["", "Cash", "Credit"]},
                                    {"name": "rep", "type": "rep", "label": "Sale Person"}, {"name": "customer", "type": "customer"}],
                         "preset_sets": {"due_within": "All pending"}, "query": ops.pending_payments, "perm": OPS},
    "settlement_discounts": {"title": "Settlement discounts", "area": "receivables", "params": DATE_RANGE + [{"name": "customer", "type": "customer"}], "query": ops.settlement_discounts, "perm": OPS},
    # owner, 22 Dec 2026: "Payment Overdue", with the bill's dates (all unless picked), how long overdue, cash or credit, and customer
    "overdue_list": {"title": "Payment overdue", "area": "receivables", "params": [
        {"name": "date_from", "type": "date", "default": ""}, {"name": "date_to", "type": "date", "default": ""},
        {"name": "overdue", "type": "select", "label": "Overdue", "options": [""] + list(ops.OVERDUE_BANDS)},
        {"name": "pay_type", "type": "select", "label": "Cash / Credit", "options": ["", "Cash", "Credit"]},
        {"name": "customer", "type": "customer", "label": "Customer", "multi": True}], "query": ops.overdue_list, "perm": OPS},
    "cheque_register": {"title": "Cheque register", "area": "receivables", "params": [{"name": "cheque_status", "type": "select", "options": ["", "pending", "deposited", "cleared", "bounced"]}], "query": ops.cheque_register, "perm": OPS},
    "credit_utilisation": {"title": "Credit limit utilisation", "area": "receivables", "params": [], "query": ops.credit_utilisation, "perm": OPS},
    "ap_ageing": {"title": "Payables ageing", "area": "payables", "params": AS_OF + [{"name": "supplier", "type": "supplier"}], "query": fin.ap_ageing, "perm": OPS},
    "discount_sharing": {"title": "Discount sharing: distributor and company", "area": "sales", "params": DATE_RANGE + [{"name": "customer_type", "type": "select", "options": ["", "Salon", "Retailer", "Wholesaler", "LMT", "Other"]}, {"name": "customer", "type": "customer"}, {"name": "supplier", "type": "supplier"},
                         {"name": "show", "type": "select", "options": ["Item wise", "Invoice wise"], "default": "Item wise"}], "query": ops.discount_sharing, "perm": FIN},
    "company_claims": {"title": "Company discount claims", "area": "sales", "params": DATE_RANGE + [{"name": "supplier", "type": "supplier"}, {"name": "status", "type": "select", "options": ["posted", "partially_paid", "paid"]}], "query": fin.company_claims, "perm": FIN},
    "payment_register": {"title": "Payment register", "area": "payables", "params": DATE_RANGE + [{"name": "direction", "type": "select", "options": ["", "in", "out"]}], "query": ops.payment_register, "perm": OPS},
    "due_payments": {"title": "Due payments calendar", "area": "payables", "params": [], "query": ops.due_payments_calendar, "perm": OPS},
    # ---- financial
    "trial_balance": {"title": "Trial balance", "area": "financial", "params": DATE_RANGE + [{"name": "level", "type": "number", "default": 4}], "query": fin.trial_balance, "perm": FIN},
    "general_ledger": {"title": "General ledger", "area": "financial", "params": DATE_RANGE + [{"name": "account", "type": "account"}], "query": fin.general_ledger, "perm": FIN},
    "journal_register": {"title": "Journal register", "area": "financial", "params": DATE_RANGE + [{"name": "type", "type": "select", "options": ["", "manual", "auto", "opening", "closing"]}], "query": fin.journal_register, "perm": FIN},
    "day_book": {"title": "Day book", "area": "financial", "params": [{"name": "date", "type": "date"}], "query": fin.day_book, "perm": FIN},
    "profit_and_loss": {"feature": "advanced_accounting", "title": "Income statement", "area": "financial", "params": DATE_RANGE + [{"name": "cost_centre", "type": "cost_centre"}, {"name": "compare_from", "type": "date"}, {"name": "compare_to", "type": "date"}], "query": fin.profit_and_loss, "perm": FIN},
    "balance_sheet": {"feature": "advanced_accounting", "title": "Balance sheet", "area": "financial", "params": AS_OF, "query": fin.balance_sheet, "perm": FIN},
    "cash_flow": {"feature": "advanced_accounting", "title": "Cash flow (indirect)", "area": "financial", "params": DATE_RANGE, "query": fin.cash_flow, "perm": FIN},
    "cash_bank_book": {"title": "Cash & bank book", "area": "financial", "params": DATE_RANGE + [{"name": "account", "type": "account"}], "query": fin.cash_bank_book, "perm": FIN},
    "tax_summary": {"title": "Tax summary per tax type", "area": "financial", "params": DATE_RANGE, "query": fin.tax_summary, "perm": FIN},
    "advance_tax_register": {"title": "Advance income tax register (236G / 236H)", "area": "financial", "params": DATE_RANGE + [{"name": "customer", "type": "customer", "label": "Customer", "multi": True}],
                             "query": ops.advance_tax_register, "perm": FIN},
    # owner, 26 Dec 2026: "how much i have to pay fbr and how much customers have to pay … which customer and how much"
    "advance_tax_by_customer": {"title": "Advance income tax by customer", "area": "financial", "params": DATE_RANGE + [{"name": "customer", "type": "customer", "label": "Customer", "multi": True}],
                                "query": ops.advance_tax_by_customer, "perm": FIN},
    "sales_tax_register": {"title": "Sales tax register (FBR tax invoices & credit notes)", "area": "financial", "params": DATE_RANGE, "query": ops.sales_tax_register, "perm": FIN},
    "expense_by_category": {"title": "Expense by category", "area": "financial", "params": DATE_RANGE, "query": fin.expense_by_category, "perm": FIN},
    "inventory_reconciliation": {"title": "Inventory valuation vs GL", "area": "financial", "params": AS_OF, "query": fin.inventory_reconciliation, "perm": FIN},
    "gross_margin_by_supplier": {"title": "Gross margin by supplier / brand", "area": "financial", "params": DATE_RANGE, "query": ops.gross_margin_by_supplier, "perm": FIN},
    "audit_trail": {"title": "Audit trail of journals", "area": "financial", "params": DATE_RANGE, "query": fin.audit_trail, "perm": FIN},
}


# The Reports page opens every report on today; these period statements open on the month so far (owner, 24 Nov
# 2026), and so does Sales by Sale Person (owner, 25 Nov). Only the page's starting dates: the API without dates is unchanged.
OPENS_ON_MONTH = {"profit_and_loss", "trial_balance", "cash_flow", "tax_summary", "sales_tax_register", "advance_tax_register", "advance_tax_by_customer",
                  "expense_by_category", "gross_margin_by_supplier", "sales_by_rep", "settlement_discounts"}   # Products by Sale Person opens on today (owner, 27 Nov 2026)
assert OPENS_ON_MONTH <= set(REPORTS), OPENS_ON_MONTH - set(REPORTS)
# Every report has the Columns switch: a column left out is off the table and every file (owner, 25 Nov 2026 for Sales by
# Sale Person; 27 Nov for all reports). `pick_columns` stays in the catalog for older clients.


AREA_LABELS = {"sales": "Sales", "purchasing": "Purchasing", "inventory": "Inventory", "delivery": "Delivery", "receivables": "Receivables",
               "payables": "Payables", "financial": "Financial"}


def catalog():
    return [{"key": k, "title": v["title"], "area": v["area"], "params": v["params"], "permission": v["perm"], "feature": v.get("feature"),
             "saved_filters": v.get("saved_filters", True), "opens_on": "month" if k in OPENS_ON_MONTH else "today", "pick_columns": True,
             "preset_sets": v.get("preset_sets")} for k, v in REPORTS.items()]


def _scope_params():
    from .scope import SCOPE_PARAMS

    t, r = SCOPE_PARAMS
    for key, spec in REPORTS.items():
        add = [t, r] if key in SCOPED else [t] if key in ONLY_TYPE else [r] if key in ONLY_PERSON else []
        if not add:
            continue
        # the single Rep / Customer type filters a few had become these multi-choice ones
        drop = {"customer_type"} | ({"rep"} if key not in ONLY_TYPE else set())
        spec["params"] = [p for p in spec["params"] if p["name"] not in drop] + [dict(p) for p in add]


_scope_params()
