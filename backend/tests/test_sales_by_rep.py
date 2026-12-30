"""
The sheet a rep sends the office each day (owner, 5 Nov 2026): name, date, area, shops visited, productive and new, the
units of each product family, and the day's and the month's money. A rep's name on Sales By Rep, the original invoice
summary, opens it for the same dates.
"""
import io
from datetime import date, datetime
from decimal import Decimal as D

import pytest
from django.utils import timezone

from apps.core.tenancy import tenant_context
from apps.reports.rep_daily import FAMILIES, family_of

from .conftest import seed_basic

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("category,name,column", [
    ("Tinta Color", "NO. 1 BLACK - 60 ML", "tinta_regular"),
    ("Tinta Color", "NO. 6.13 - DARK ASH G/BLONDE UC - 60 ML", "tinta_regular"),
    ("Tinta Color", "TINTA COLOR METALLIC COOL", "tinta_regular"),
    ("Tinta Color", "NO. 1000 - NATURAL BLONDE - 60 ML", "tinta_lifting"),
    ("Tinta Color", "NO. 3017 - ULTRA ASH VIOLET BLONDE - 60 G", "tinta_lifting"),
    ("Tinta Color", "RED BOOSTER - 10*3 ML", "others"),
    ("Tinta Developers & Accessories", "DEVELOPER 20 VOL - 60 ML", "developer_60"),
    ("Tinta Developers & Accessories", "DEVELOPER 40 VOL - 1000 ML", "developer_1000"),
    ("Semi Color Activator", "SEMI COLOR ACTIVATOR - 60 ML", "others"),
    ("Bleach", "UB MAGIC BLONDE - 500 G", "lifting_powder"),
    ("Bleach", "UB POWER BLONDE RE-FILL", "lifting_powder"),
    ("Bleach", "CREAM BLEACH 50 G", "cream_blonde"),
    ("Bleach", "ULTIMATE BLONDE CREAM - 500 G", "others"),
    ("Derma Regulate", "CARE DERMA REGULATE SHAMPOO - 300 ML", "care_shampoo"),
    ("Derma Sensitive", "CARE DERMA SENSITIVE CONDITION - 250 ML", "care_conditioner"),
    ("Satin Oil", "CARE SATIN OIL MASK - 200 ML", "care_mask"),
    ("So Pure Treatments", "SP Restore Mask", "care_mask"),
    ("Satin Oil", "CARE SATIN OIL TREATMENT - 95 ML", "care_others"),
    ("Velvet Smooth", "VELVET SMOOTH 2-PHASE SPRAY - 200 ML", "care_others"),
    ("Fix", "STYLE FREESTYLE SPRAY", "spray"),
    ("Fix & Finish", "FREESTYLER 300ML", "spray"),
    ("Texture", "STYLE ULTRA GEL", "gels"),
    ("Smooth & Shine", "SMOOTH OPERATOR", "smooth_operator"),
    ("Semi Color", "SEMI COLOR NO. 1", "others"),
    ("Perms", "HAIR STRAIGHTENER PACK (85+85 ML) - 170 ML", "hair_straightener"),
    ("Perms", "S& S REBONDING E/FORT PACK (85+85 M) - 170 ML", "hair_straightener"),
    ("Keratin Straight Rebonding", "KERATIN STRAIGHTENING PACK NORMAL - 2*100 ML", "keratin_pack"),
    ("Keratin Straight Rebonding", "KERATIN STRAIGHTENING CREAM STRONG - 400 ML", "keratin_400"),
    ("Keratin Straight Rebonding", "KERATIN STRAIGHT NEUTRALIZATION - 1000 ML", "others"),
    ("Accessories", "CARE MASSAGE TOWEL (Imp)", "accessories"),
    ("Color Bowl", "COLOR BOWL (IMP)", "accessories"),
    ("", "Something new nobody has placed", "others"),
])
def test_each_product_counts_under_its_column(category, name, column):
    assert family_of(category, name) == column


def _variant(tenant, category, name, price="100"):
    from apps.catalog.models import Category, UnitOfMeasure
    from apps.catalog.services import ProductService

    with tenant_context(tenant, tenant.owner):
        uom = UnitOfMeasure.objects.get(code="PC")
        cat, _ = Category.objects.get_or_create(name=category)
        product = ProductService.create_product(tenant, {"sku": name[:30], "name": name, "base_uom": uom, "category": cat, "sale_price": D(price), "cost_price": D("10")})
        return product.variants.first()


@pytest.fixture
def world(tenant):
    from apps.partners.models import SupplierRep

    wh, sup, v, cust = seed_basic(tenant)
    tinta = _variant(tenant, "Tinta Color", "NO. 5 - LIGHT BROWN - 60 ML", "100")
    developer = _variant(tenant, "Tinta Developers & Accessories", "DEVELOPER 20 VOL - 60 ML", "50")
    with tenant_context(tenant, tenant.owner):
        from apps.inventory.services import StockService

        for stocked in (tinta, developer):
            StockService.move(warehouse=wh, variant=stocked, qty=D("1000"), movement_type="opening", unit_cost=D("10"))
        rep = SupplierRep.objects.create(supplier=sup, code="R-1", name="Talha")
        other = SupplierRep.objects.create(supplier=sup, code="R-2", name="Anza")
        cust.city = "Lahore"
        cust.save(update_fields=["city"])
    return {"wh": wh, "sup": sup, "cust": cust, "tinta": tinta, "developer": developer, "rep": rep, "other": other}


def _order(tenant, w, on, rep, lines, customer=None, status=None):
    from apps.sales.models import SalesOrder
    from apps.sales.services import OrderService

    with tenant_context(tenant, tenant.owner):
        o = OrderService.create(customer=customer or w["cust"], warehouse=w["wh"], rep=rep, source="rep_app", order_date=on,
                                lines=[{"variant": v, "qty": D(q), "unit_price": None} for v, q in lines])
        if status:
            SalesOrder.objects.filter(pk=o.pk).update(status=status)
        return o


def _shop(tenant, code, rep=None, on=None, **fields):
    from apps.partners.models import Customer

    with tenant_context(tenant, tenant.owner):
        c = Customer.objects.create(code=code, name=f"Shop {code}", requested_by_rep=rep, **fields)
        if on:
            Customer.objects.filter(pk=c.pk).update(created_at=timezone.make_aware(datetime(on.year, on.month, on.day, 12)))
        return c


def _visit(tenant, customer, rep, on, hour=11):
    from apps.partners.models import CustomerVisit

    with tenant_context(tenant, tenant.owner):
        return CustomerVisit.objects.create(customer=customer, rep=rep, at=timezone.make_aware(datetime(on.year, on.month, on.day, hour)))


def _report(api, **params):
    r = api.get("/api/v1/reports/rep_daily_sheet", params)
    assert r.status_code == 200, r.content
    return r.data


def _row(data, name, on):
    return next(r for r in data["rows"] if r["name"] == name and r["date"] == on.isoformat())


def test_it_has_every_field_the_owner_listed_in_order(api, tenant, world):
    data = _report(api)
    flat = []
    at = 0
    for g in data["header_groups"]:
        for c in data["columns"][at:at + g["span"]]:
            flat.append(f"{g['label']} {data['column_labels'][c]}".strip())
        at += g["span"]
    assert flat == [
        "Sale Person", "Date", "Area", "No Of Shops Visited", "Productive Shops", "New Shops",
        "Tinta Regular Color", "Tinta Lifting Colors", "Developer 60 ml", "Developer 1000 ml", "Lifting Powder 500 gms", "Cream Blonde 50 g",
        "Care Shampoo", "Care Conditioner", "Care Mask", "Care Others", "Spray", "Gels", "Smooth Operator", "Others",
        "Hair Straightener Normal & Rebonding Extra Forte", "Keratin Straight Pack", "Keratin Straight 400 ml", "Accessories",
        "Total Today", "Total Till Date",
    ]


def test_a_reps_day(api, tenant, world):
    w = world
    on = date(2026, 11, 3)
    second = _shop(tenant, "C-2", city="Lahore")
    quiet = _shop(tenant, "C-3", city="Lahore")
    new = _shop(tenant, "C-4", rep=w["rep"], on=on, city="Lahore")
    _order(tenant, w, on, w["rep"], [(w["tinta"], "4"), (w["developer"], "2")])
    _order(tenant, w, on, w["rep"], [(w["tinta"], "1")])   # a second order at the same shop: still one shop
    _order(tenant, w, on, w["rep"], [(w["developer"], "6")], customer=second)
    _order(tenant, w, on, w["rep"], [(w["tinta"], "9")], customer=quiet, status="cancelled")   # visited, but no sale
    _visit(tenant, w["cust"], w["rep"], on)               # checked in where an order was taken: not counted twice

    row = _row(_report(api, date_from=on, date_to=on), "Talha", on)
    assert row["visited_count"] == "4", "the two with orders, the cancelled one and the new one"
    assert row["productive_count"] == "2"
    assert row["new_count"] == "1"
    assert D(row["tinta_regular"]) == 5 and D(row["developer_60"]) == 8, "units; the cancelled order's 9 are not in them"
    assert D(row["total_today"]) == D("900"), "5 × 100 + 8 × 50"
    assert row["area"] == "Lahore"
    assert all(D(row[k]) == 0 for k, _h, _l in FAMILIES if k not in ("tinta_regular", "developer_60"))


def test_a_visit_with_no_order_is_a_row_of_its_own(api, tenant, world):
    w = world
    on = date(2026, 11, 4)
    _visit(tenant, w["cust"], w["other"], on)
    row = _row(_report(api, date_from=on, date_to=on), "Anza", on)
    assert (row["visited_count"], row["productive_count"], row["new_count"]) == ("1", "0", "0")
    assert D(row["total_today"]) == 0


def test_a_visit_late_at_night_counts_on_the_local_day(api, tenant, world):
    from apps.partners.models import CustomerVisit

    w = world
    with tenant_context(tenant, tenant.owner):
        CustomerVisit.objects.create(customer=w["cust"], rep=w["rep"], at=timezone.make_aware(datetime(2026, 11, 4, 23, 30)))
    assert _report(api, date_from=date(2026, 11, 4), date_to=date(2026, 11, 4))["rows"][0]["date"] == "2026-11-04"
    assert _report(api, date_from=date(2026, 11, 5), date_to=date(2026, 11, 5))["rows"] == []


def test_till_date_runs_from_the_first_of_the_month_even_when_the_range_starts_later(api, tenant, world):
    w = world
    _order(tenant, w, date(2026, 10, 30), w["rep"], [(w["tinta"], "7")])    # last month: not in November's till date
    _order(tenant, w, date(2026, 11, 2), w["rep"], [(w["tinta"], "1")])
    _order(tenant, w, date(2026, 11, 3), w["rep"], [(w["tinta"], "2")])
    _order(tenant, w, date(2026, 11, 5), w["rep"], [(w["tinta"], "4")])

    data = _report(api, date_from=date(2026, 11, 3), date_to=date(2026, 11, 3))
    assert [r["date"] for r in data["rows"] if r["name"] == "Talha"] == ["2026-11-03"], "only the day asked for is listed"
    row = _row(data, "Talha", date(2026, 11, 3))
    assert D(row["total_today"]) == 200 and D(row["total_till_date"]) == 300, "1st to the 3rd, the 2nd included"

    month = _report(api, date_from=date(2026, 10, 1), date_to=date(2026, 11, 30))
    assert [D(_row(month, "Talha", d)["total_till_date"]) for d in (date(2026, 10, 30), date(2026, 11, 2), date(2026, 11, 3), date(2026, 11, 5))] == [700, 100, 300, 700]


def test_rows_read_rep_by_rep_with_a_total_at_the_bottom(api, tenant, world):
    w = world
    _order(tenant, w, date(2026, 11, 3), w["rep"], [(w["tinta"], "1")])
    _order(tenant, w, date(2026, 11, 2), w["rep"], [(w["tinta"], "2")])
    _order(tenant, w, date(2026, 11, 3), w["other"], [(w["developer"], "2")])
    _order(tenant, w, date(2026, 11, 3), None, [(w["developer"], "1")])

    rows = _report(api, date_from=date(2026, 11, 1), date_to=date(2026, 11, 30))["rows"]
    assert [(r["name"], r["date"]) for r in rows] == [
        ("Anza", "2026-11-03"), ("Talha", "2026-11-02"), ("Talha", "2026-11-03"), ("(No Rep)", "2026-11-03"), ("Total", "")]
    total = rows[-1]
    assert total["kind"] == "subtotal" and total["total_till_date"] == "", "a running figure does not add up"
    assert D(total["tinta_regular"]) == 3 and D(total["developer_60"]) == 3
    assert D(total["total_today"]) == D("450") and total["productive_count"] == "4"


def test_the_rep_filter_shows_one_rep(api, tenant, world):
    w = world
    on = date(2026, 11, 3)
    _order(tenant, w, on, w["rep"], [(w["tinta"], "1")])
    _order(tenant, w, on, w["other"], [(w["tinta"], "1")])
    _visit(tenant, w["cust"], w["other"], on)
    data = _report(api, date_from=on, date_to=on, rep=str(w["rep"].id))
    rows = data["rows"]
    assert [r["name"] for r in rows] == ["Talha", "Total"]
    # one sale person's sheet: the name heads the report instead of filling a column (owner, 8 Nov 2026)
    assert data["title"] == "Sales by Sale Person — daily sheet: Talha" and "name" not in data["columns"]
    assert sum(g["span"] for g in data["header_groups"]) == len(data["columns"]) and rows[-1]["date"] == "Total"


def test_area_is_the_shops_territory_then_route_then_city(api, tenant, world):
    from apps.partners.models import Route, Territory

    w = world
    on = date(2026, 11, 3)
    with tenant_context(tenant, tenant.owner):
        territory = Territory.objects.create(name="Cantt")
        route = Route.objects.create(name="Walton Road")
    a = _shop(tenant, "A-1", territory=territory, route=route, city="Lahore")
    b = _shop(tenant, "A-2", route=route, city="Lahore")
    c = _shop(tenant, "A-3", city="Multan")
    for shop in (a, b, c):
        _visit(tenant, shop, w["rep"], on)
    assert _row(_report(api, date_from=on, date_to=on), "Talha", on)["area"] == "Cantt, Multan, Walton Road"


def test_with_nothing_in_the_range_there_is_no_total_row(api, tenant, world):
    assert _report(api, date_from=date(2000, 1, 1), date_to=date(2000, 1, 2))["rows"] == []


@pytest.fixture
def excel_on(tenant):
    with tenant_context(tenant, tenant.owner):
        sub = getattr(tenant, "subscription", None)
        if sub is not None:
            sub.plan_snapshot = {**sub.plan_snapshot, "features": {**(sub.plan_snapshot.get("features") or {}), "excel_export": True}}
            sub.save(update_fields=["plan_snapshot"])
    return tenant


def test_print_pdf_and_excel_carry_the_same_sheet(api, excel_on, world):
    from openpyxl import load_workbook

    w = world
    on = date(2026, 11, 3)
    _order(excel_on, w, on, w["rep"], [(w["tinta"], "4"), (w["developer"], "2")])
    params = {"date_from": on.isoformat(), "date_to": on.isoformat()}

    text = api.get("/api/v1/reports/rep_daily_sheet", {**params, "format": "csv"}).content.decode("utf-8-sig")
    head = text.splitlines()[0]
    assert head.startswith("Sale Person,Date,Area,No Of Shops Visited,Productive Shops,New Shops,Tinta Regular Color,Tinta Lifting Colors,Developer 60 ml")
    assert head.endswith("Accessories,Total Today,Total Till Date")
    assert "03/11/2026" in text and "2026-11-03" not in text
    assert "\nsales," not in text and "\r\nsales," not in text, "the totals are the bottom row, not repeated underneath"

    book = load_workbook(io.BytesIO(api.get("/api/v1/reports/rep_daily_sheet", {**params, "format": "xlsx"}).content)).active
    assert [c.value for c in book[1]][6:8] == ["Tinta", ""] or book[1][6].value == "Tinta", "the two-row heading"
    assert book[2][6].value == "Regular Color" and book[2][3].value == "No Of Shops Visited"
    assert [c.value for c in book[3]][:2] == ["Talha", "03/11/2026"]
    assert book[3][6].value == 4 and book[3][8].value == 2
    assert book.cell(row=4, column=1).value == "Total" and book.cell(row=4, column=1).font.bold

    pdf = api.get("/api/v1/reports/rep_daily_sheet", {**params, "format": "pdf"})
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF-")


def test_the_print_fits_the_page_and_names_the_rep_and_the_dates_properly(api, excel_on, world, monkeypatch):
    """26 columns: the first print ran off the right edge of an A4 landscape page, losing both totals."""
    from django.template import loader

    w = world
    on = date(2026, 11, 3)
    _order(excel_on, w, on, w["rep"], [(w["tinta"], "4")])
    seen = {}
    real = loader.render_to_string

    def spy(name, context=None, *a, **k):
        seen.update(context or {})
        html = real(name, context, *a, **k)
        seen["html"] = html
        return html

    monkeypatch.setattr(loader, "render_to_string", spy)
    r = api.get("/api/v1/reports/rep_daily_sheet", {"date_from": on.isoformat(), "date_to": on.isoformat(), "rep": str(w["rep"].id), "format": "pdf"})
    assert r.status_code == 200 and r.content.startswith(b"%PDF-")
    assert seen["landscape"] and seen["fit"] == "fit-tiny"
    assert seen["params"] == {"date_from": "03/11/2026", "date_to": "03/11/2026"}, "the heading names the sale person"
    assert seen["title"] == "Sales by Sale Person — daily sheet: Talha"
    assert 'class="st-subtotal"' in seen["html"] and 'class="r z"' in seen["html"], "the Total row stands out and the zeros fade"
    assert not seen["dark_header"] and 'class="lines fit-tiny"' in seen["html"], "the header is the colour of every other report"
    assert not {0, 1} & seen["num_cols"] and {2, 3} <= seen["num_cols"], "Date and Area are words: left; the figures after them right"


def test_the_original_report_is_back_and_its_names_open_the_sheet(api, tenant, world):
    """Owner, 5 Nov 2026: "wanted the original report as well, when click on the name on that report then show this"."""
    from .conftest import issue_order

    w = world
    on = timezone.localdate()
    order = _order(tenant, w, on, w["rep"], [(w["tinta"], "4")])
    with tenant_context(tenant, tenant.owner):
        from apps.sales.services import OrderService

        OrderService.confirm(order)
    issue_order(api, order.pk)
    assert api.post(f"/api/v1/sales-orders/{order.pk}/invoice", {"post": True}, format="json").status_code == 201

    summary = api.get("/api/v1/reports/sales_by_rep", {"date_from": on.isoformat(), "date_to": on.isoformat(), "delivery": "All Sales"}).data
    assert summary["columns"] == ["label", "qty", "cash_sale", "credit_sale", "total_sale", "awaiting_delivery", "delivered_sale", "returns", "settlement", "net_sale", "received", "pending", "company_share", "cogs", "margin_pct", "invoices"], "the owner's sheet, 4 Dec 2026, with COGS and Margin % (6 Dec)"
    assert summary["totals"] and not summary.get("totals_in_rows") and not summary.get("header_groups")
    row = next(r for r in summary["rows"] if r["label"] == "Talha")
    assert D(row["total_sale"]) == 400 and D(row["cash_sale"]) == 400
    assert summary["drill"] == {"column": "label", "report": "rep_daily_sheet", "param": "rep"}
    assert row["key"] == str(w["rep"].id), "what the link carries"

    sheet = api.get(f"/api/v1/reports/{summary['drill']['report']}", {"date_from": on.isoformat(), "date_to": on.isoformat(), summary["drill"]["param"]: row["key"]}).data
    assert [r["name"] for r in sheet["rows"]] == ["Talha", "Total"] and D(sheet["rows"][0]["tinta_regular"]) == 4
    assert sheet["plain_header"] and sheet["header_groups"]


def test_both_reports_are_in_the_catalogue(api, tenant):
    keys = {r["key"]: r["title"] for r in api.get("/api/v1/reports").data}
    assert keys["sales_by_rep"] == "Sales by Sale Person" and keys["rep_daily_sheet"] == "Sales by Sale Person — daily sheet"


def _billed(api, tenant, w, rep, qty, mode, customer=None):
    """An order taken as cash or credit, issued and invoiced today."""
    from apps.sales.services import OrderService

    from .conftest import issue_order

    with tenant_context(tenant, tenant.owner):
        order = OrderService.create(customer=customer or w["cust"], warehouse=w["wh"], rep=rep, source="rep_app", payment_mode=mode,
                                    lines=[{"variant": w["tinta"], "qty": D(qty), "unit_price": None}])
        OrderService.confirm(order)
    issue_order(api, order.pk)
    made = api.post(f"/api/v1/sales-orders/{order.pk}/invoice", {"post": True}, format="json")
    assert made.status_code == 201, made.content
    return order


def _summary(api, on=None):
    on = (on or timezone.localdate()).isoformat()
    r = api.get("/api/v1/reports/sales_by_rep", {"date_from": on, "date_to": on, "delivery": "All Sales"})
    assert r.status_code == 200, r.content
    return r.data


def test_the_main_report_shows_how_much_on_cash_and_how_much_on_credit(api, tenant, world):
    """Owner, 5 Nov 2026: "also show in main rep report how much on cash and how much on credit"."""
    w = world
    _billed(api, tenant, w, w["rep"], "4", "cash")
    _billed(api, tenant, w, w["rep"], "1", "cash")
    _billed(api, tenant, w, w["rep"], "2", "credit")
    _billed(api, tenant, w, w["other"], "3", "credit")

    data = _summary(api)
    talha = next(r for r in data["rows"] if r["label"] == "Talha")
    anza = next(r for r in data["rows"] if r["label"] == "Anza")
    assert (D(talha["total_sale"]), D(talha["cash_sale"]), D(talha["credit_sale"])) == (D("700"), D("500"), D("200"))
    assert (D(anza["total_sale"]), D(anza["cash_sale"]), D(anza["credit_sale"])) == (D("300"), D("0"), D("300"))
    t = data["totals"]
    assert (D(t["total_sale"]), D(t["cash_sale"]), D(t["credit_sale"]), D(t["returns"]), D(t["net_sale"])) == (D("1000"), D("500"), D("500"), D("0"), D("1000"))
    assert list(t) == ["label", "qty", "cash_sale", "credit_sale", "total_sale", "awaiting_delivery", "delivered_sale", "returns", "settlement", "net_sale", "received", "pending", "company_share", "cogs", "margin_pct", "invoices", "total_pending"][1:]


def test_a_tax_invoice_counts_its_sale_as_sales_by_customer_does(api, tenant, world):
    """Owner, 26 Dec 2026 ("why total sale is different?"): the sale as every sales report counts it, not the bill money —
    which Received and Pending stay in. Until then this report counted the whole bill (4 Dec 2026)."""
    from apps.catalog.models import TaxType

    w = world
    with tenant_context(tenant, tenant.owner):
        TaxType.objects.create(code="ST", name="Sales Tax", kind="sales_tax", applies_to="both")
    from apps.sales.services import OrderService

    from .conftest import issue_order

    with tenant_context(tenant, tenant.owner):
        order = OrderService.create(customer=w["cust"], warehouse=w["wh"], rep=w["rep"], source="rep_app", payment_mode="credit", charge_tax=True,
                                    lines=[{"variant": w["tinta"], "qty": D("5"), "unit_price": None}])
        OrderService.confirm(order)
    issue_order(api, order.pk)
    assert api.post(f"/api/v1/sales-orders/{order.pk}/invoice", {"post": True, "apply_tax": True}, format="json").status_code == 201
    _billed(api, tenant, w, w["rep"], "1", "cash")

    data = _summary(api)
    row = next(r for r in data["rows"] if r["label"] == "Talha")
    with tenant_context(tenant, tenant.owner):
        from apps.sales.models import SalesInvoice

        bill = SalesInvoice.objects.get(order_id=order.pk).total
    on = timezone.localdate().isoformat()
    by_customer = api.get("/api/v1/reports/sales_by_customer", {"date_from": on, "date_to": on}).data["totals"]
    assert bill > D("400") and D(row["credit_sale"]) == D("400"), "the 400 sold, not the bill's sales tax (not the company's here)"
    assert D(row["total_sale"]) == D("500") == D(data["totals"]["total_sale"]) == D(by_customer["sales"])
    assert D(row["pending"]) == bill + D("100"), "what the shops still pay, the tax and all"
    assert f"sales tax {bill - D('400'):,.2f}" in row["pending_note"]


def test_an_older_order_that_never_said_goes_by_the_customers_terms(api, tenant, world):
    from apps.sales.models import SalesOrder

    w = world
    on_terms = _shop(tenant, "T-1", credit_days=30, credit_limit=D("100000"))
    a = _billed(api, tenant, w, w["rep"], "2", "cash")
    b = _billed(api, tenant, w, w["rep"], "3", "credit", customer=on_terms)
    with tenant_context(tenant, tenant.owner):
        SalesOrder.objects.filter(pk__in=[a.pk, b.pk]).update(payment_mode="")
    row = next(r for r in _summary(api)["rows"] if r["label"] == "Talha")
    assert (D(row["cash_sale"]), D(row["credit_sale"])) == (D("200"), D("300"))


def test_the_other_sales_reports_do_not_grow_the_columns(api, tenant):
    on = timezone.localdate().isoformat()
    assert "cash_sale" not in api.get("/api/v1/reports/sales_by_customer", {"date_from": on, "date_to": on}).data["columns"]


def test_the_owners_columns(api, tenant, world):
    """Owner, 4 Dec 2026: "cash sale, credit sale, total sale, return, net sale … keep it simple", with a sheet to copy; 6 Dec
    2026: "COGS, PCT Margin - add these column in sale by sale person"."""
    w = world
    _billed(api, tenant, w, w["rep"], "4", "cash")
    data = _summary(api)
    assert data["columns"] == ["label", "qty", "cash_sale", "credit_sale", "total_sale", "awaiting_delivery", "delivered_sale", "returns", "settlement", "net_sale", "received", "pending", "company_share", "cogs", "margin_pct", "invoices"]
    assert [data["column_labels"][c] for c in data["columns"]] == ["Sale Person", "Net Qty", "Cash", "Credit", "Total Sale", "Awaiting Delivery", "Delivered Sale", "Returns", "Settlement Discount", "Net Sales", "Received", "Pending", "Company Share", "COGS", "Margin %", "Invoices"]
    assert not {"gross_margin", "sales_tax", "advance_tax", "net_bill"} & set(data["totals"])
    assert not data.get("header_groups")
    row = next(r for r in data["rows"] if r["label"] == "Talha")
    # 4 sold at 100 that cost the world's unit cost: the margin on the sale before tax, as every sales report's
    cost = D(row["cogs"])
    assert cost > 0 and D(row["margin_pct"]) == ((D("400") - cost) / D("400") * 100).quantize(D("0.01"))
    assert data["totals"]["margin_pct"] == row["margin_pct"] and D(data["totals"]["cogs"]) == cost


def test_an_invoice_with_many_lines_is_counted_once(api, tenant, world):
    from apps.sales.services import OrderService

    from .conftest import issue_order

    w = world
    with tenant_context(tenant, tenant.owner):
        order = OrderService.create(customer=w["cust"], warehouse=w["wh"], rep=w["rep"], source="rep_app", payment_mode="cash",
                                    lines=[{"variant": w["tinta"], "qty": D("2"), "unit_price": None}, {"variant": w["developer"], "qty": D("2"), "unit_price": None}])
        OrderService.confirm(order)
    issue_order(api, order.pk)
    assert api.post(f"/api/v1/sales-orders/{order.pk}/invoice", {"post": True}, format="json").status_code == 201
    row = next(r for r in _summary(api)["rows"] if r["label"] == "Talha")
    assert D(row["total_sale"]) == D("300"), "not 600"


def test_a_return_counts_on_the_day_the_goods_came_back(api, tenant, world):
    """
    A cash sale of 400 and a credit sale of 200; 100 of the cash sale comes back NEXT month and 150 is paid on the credit
    one. This month reads Cash 400 + Credit 200 = Total Sale 600, no returns, Net Sales 600 = Received 150 + Pending 450 (its
    bills now owe 350, noted). Next month reads the 100 back: Returns 100, Net Sales -100 = Pending -100 — as the sale person
    counts them (owner, 6 Dec 2026: Naveed's November "returns should be 16,444 as per sale person"), and every row adds up
    (owner, 13 Dec 2026: "pending data is wrong … may be because of return").
    """
    from datetime import timedelta

    from apps.accounting.services import PaymentService
    from apps.sales.models import CreditNote, SalesInvoice
    from apps.sales.services import CreditNoteService

    w = world
    cash_order = _billed(api, tenant, w, w["rep"], "4", "cash")
    credit_order = _billed(api, tenant, w, w["rep"], "2", "credit")
    with tenant_context(tenant, tenant.owner):
        cash_inv = SalesInvoice.objects.get(order_id=cash_order.pk)
        credit_inv = SalesInvoice.objects.get(order_id=credit_order.pk)
        line = cash_inv.lines.first()
        from apps.delivery.models import DeliveryNote

        DeliveryNote.objects.filter(order_id=cash_order.pk).update(status="delivered")
        cn = CreditNoteService.post(CreditNoteService.create(customer=cash_inv.customer, invoice=cash_inv, reason="back", lines=[
            {"variant": line.variant, "qty": D("1"), "unit_price": str(line.unit_price), "unit_cost": str(line.unit_cost), "condition": "damaged", "restock": False}]))
        CreditNote.objects.filter(pk=cn.pk).update(date=timezone.localdate() + timedelta(days=40))
        PaymentService.record(direction="in", partner_type="customer", partner_id=str(w["cust"].id), amount=D("150"), method="cash",
                              allocations=[{"document_type": "sales_invoice", "document_id": str(credit_inv.pk), "amount": D("150")}], auto_allocate=False)

    data = _summary(api)
    r = next(x for x in data["rows"] if x["label"] == "Talha")
    got = {k: D(r[k]) for k in ("cash_sale", "credit_sale", "total_sale", "returns", "settlement", "net_sale", "received", "pending")}
    assert got == {"cash_sale": 400, "credit_sale": 200, "total_sale": 600, "returns": 0, "settlement": 0, "net_sale": 600, "received": 150, "pending": 450}, got
    # with the reason, a line each (owner, 16 Dec 2026: "why still owe is in nagitive?")
    assert r["pending_note"] == "total pending 350.00\nbills still owe 350.00\nreturned after these dates 100.00" and data["notes"]["pending"] == "pending_note"
    assert D(r["qty"]) == 6 and r["invoices"] == 2
    assert data["column_lines"]
    later = next(x for x in _summary(api, timezone.localdate() + timedelta(days=40))["rows"] if x["label"] == "Talha")
    assert (D(later["total_sale"]), D(later["returns"]), D(later["net_sale"]), D(later["qty"]), later["invoices"]) == (0, 100, -100, -1, 0), later
    assert D(later["pending"]) == -100 and later["pending_note"] == "total pending 350.00\nbills still owe 0.00\nreturns on older bills 100.00", later
    assert (D(later["received"]), D(later["pending"])) == (0, -100), "the return takes 100 off what is left to collect"
    for row in (r, later):
        assert D(row["net_sale"]) + D(row["settlement"]) == D(row["received"]) + D(row["settled"]) + D(row["pending"]), row


def test_a_return_on_a_paid_bill_is_named_under_pending(api, tenant, world):
    """The bill is paid in full, then goods come back: the credit stays with the shop, so Pending reads below what the bill owes (16 Dec 2026)."""
    from apps.accounting.services import PaymentService
    from apps.delivery.models import DeliveryNote
    from apps.sales.models import SalesInvoice
    from apps.sales.services import CreditNoteService

    w = world
    o = _billed(api, tenant, w, w["rep"], "4", "cash")
    with tenant_context(tenant, tenant.owner):
        inv = SalesInvoice.objects.get(order_id=o.pk)
        DeliveryNote.objects.filter(order_id=o.pk).update(status="delivered")
        PaymentService.record(direction="in", partner_type="customer", partner_id=str(w["cust"].id), amount=D("400"), method="cash",
                              allocations=[{"document_type": "sales_invoice", "document_id": str(inv.pk), "amount": D("400")}], auto_allocate=False)
        line = inv.lines.first()
        CreditNoteService.post(CreditNoteService.create(customer=inv.customer, invoice=SalesInvoice.objects.get(pk=inv.pk), reason="back", lines=[
            {"variant": line.variant, "qty": D("1"), "unit_price": str(line.unit_price), "unit_cost": str(line.unit_cost), "condition": "damaged", "restock": False}]))
    r = next(x for x in _summary(api)["rows"] if x["label"] == "Talha")
    assert D(r["pending"]) == -100 and r["pending_note"] == "total pending 0.00\nbills still owe 0.00\nreturns kept as the shop's credit 100.00", r


def test_a_sale_counts_once_its_goods_are_delivered(api, tenant, world):
    """
    Owner, 16 Dec 2026: "only show sale in sale by sale person report after complete orders are delivered", then "report with
    column which can on off. all, not yet delivered, and delivered only". Total Sale is every bill, Awaiting Delivery and
    Delivered Sale its two parts; the report opens on Delivered Sales, and Net Sales, Received and Pending follow the choice.
    """
    from apps.delivery.models import DeliveryNote

    w = world
    there = _billed(api, tenant, w, w["rep"], "4", "cash")
    _billed(api, tenant, w, w["rep"], "2", "credit")
    door = _billed(api, tenant, w, w["rep"], "1", "cash")
    with tenant_context(tenant, tenant.owner):
        DeliveryNote.objects.filter(order_id=there.pk).update(status="delivered")
        DeliveryNote.objects.filter(order_id=door.pk).update(status="failed")   # nobody at the shop: it goes out again
    on = timezone.localdate().isoformat()

    def talha(**more):
        data = api.get("/api/v1/reports/sales_by_rep", {"date_from": on, "date_to": on, **more}).data
        r = next(x for x in data["rows"] if x["label"] == "Talha")
        return data, {k: D(r[k]) for k in ("total_sale", "awaiting_delivery", "delivered_sale", "net_sale", "pending", "invoices", "qty")}, r

    parts = {"total_sale": 700, "awaiting_delivery": 300, "delivered_sale": 400}
    data, got, r = talha()
    assert data["params"]["delivery"] == "Delivered Sales", "what it opens on"
    assert got == {**parts, "net_sale": 400, "pending": 400, "invoices": 1, "qty": 4} and r["awaiting_note"] == "2 invoices"
    # a click on "2 invoices" lists them (owner, 28 Dec 2026), adding up to the Awaiting Delivery figure
    assert data["note_lists"]["awaiting_delivery"]["rows"] == "awaiting_invoices"
    assert len(r["awaiting_invoices"]) == 2 and sum(D(x["amount"]) for x in r["awaiting_invoices"]) == 300
    assert {x["delivery_status"] for x in r["awaiting_invoices"]} == {"Issued", "Failed"} and all(x["number"] and x["customer"] for x in r["awaiting_invoices"])
    assert talha(delivery="Awaiting Delivery")[1] == {**parts, "net_sale": 300, "pending": 300, "invoices": 2, "qty": 3}
    assert talha(delivery="All Sales")[1] == {**parts, "net_sale": 700, "pending": 700, "invoices": 3, "qty": 7}
    assert {"awaiting_delivery", "delivered_sale"} <= set(data["columns"]) and data["column_labels"]["awaiting_delivery"] == "Awaiting Delivery"
    spec = next(x for x in api.get("/api/v1/reports").data if x["key"] == "sales_by_rep")
    pick = next(p for p in spec["params"] if p["name"] == "delivery")
    assert (pick["label"], pick["options"], pick["default"]) == ("Sales", ["Delivered Sales", "Awaiting Delivery", "All Sales"], "Delivered Sales")


def test_a_sale_person_with_nothing_delivered_keeps_a_row(api, tenant, world):
    w = world
    _billed(api, tenant, w, w["rep"], "2", "cash")
    on = timezone.localdate().isoformat()
    r = next(x for x in api.get("/api/v1/reports/sales_by_rep", {"date_from": on, "date_to": on}).data["rows"] if x["label"] == "Talha")
    assert (D(r["total_sale"]), D(r["awaiting_delivery"]), D(r["net_sale"]), D(r["pending"]), r["invoices"], r["pending_note"]) == (200, 200, 0, 0, 0, "total pending 0.00"), "nothing delivered: nothing to collect yet"


def test_a_delivered_sale_counts_on_its_delivery_day(api, tenant, world):
    """Owner, 16 Dec 2026, asked which month a bill of 30 Nov delivered on 2 Dec counts in: "deliver for now". All Sales stays on the bills' dates."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from apps.delivery.models import DeliveryNote
    from apps.sales.models import SalesInvoice

    w = world
    crossed, waits = _billed(api, tenant, w, w["rep"], "4", "cash"), _billed(api, tenant, w, w["rep"], "2", "cash")
    with tenant_context(tenant, tenant.owner):
        SalesInvoice.objects.filter(order_id__in=[crossed.pk, waits.pk]).update(date="2026-11-30")
        # ten past midnight on 2 December here is still 1 December in UTC
        DeliveryNote.objects.filter(order_id=crossed.pk).update(status="delivered", delivered_at=datetime(2026, 12, 2, 0, 10, tzinfo=ZoneInfo("Asia/Karachi")))

    def month(a, b, **more):
        t = api.get("/api/v1/reports/sales_by_rep", {"date_from": a, "date_to": b, **more}).data["totals"]
        return tuple(D(t[k]) for k in ("total_sale", "awaiting_delivery", "delivered_sale", "net_sale"))

    assert month("2026-11-01", "2026-11-30") == (200, 200, 0, 0), "November keeps the one still waiting"
    assert month("2026-12-01", "2026-12-31") == (400, 0, 400, 400)
    assert month("2026-12-02", "2026-12-02") == (400, 0, 400, 400) and month("2026-12-01", "2026-12-01") == (0, 0, 0, 0)
    assert month("2026-11-01", "2026-11-30", delivery="Awaiting Delivery") == (200, 200, 0, 200)
    assert month("2026-11-01", "2026-11-30", delivery="All Sales") == (600, 200, 400, 600)
    assert month("2026-12-01", "2026-12-31", delivery="All Sales") == (0, 0, 0, 0)


def test_the_total_pending_stays_whatever_the_dates(api, tenant, world):
    """Owner, 17 Dec 2026: Pending goes by the dates; everything they still have to collect is under it, as Pending Payments counts it.
    30 Dec 2026: only delivered bills are to collect; Delivered Sales ties to Total pending, Awaiting Delivery to its own card."""
    from datetime import timedelta

    from apps.delivery.models import DeliveryNote
    from apps.sales.models import SalesInvoice

    w = world
    old, _new = _billed(api, tenant, w, w["rep"], "3", "credit"), _billed(api, tenant, w, w["rep"], "2", "cash")
    with tenant_context(tenant):
        SalesInvoice.objects.filter(order_id=old.pk).update(date=timezone.localdate() - timedelta(days=60))
        DeliveryNote.objects.filter(order_id=old.pk).update(status="delivered", delivered_at=timezone.now() - timedelta(days=59))
    data = _summary(api)
    r = next(x for x in data["rows"] if x["label"] == "Talha")
    assert (D(r["pending"]), D(r["total_pending"])) == (200, 500) and r["pending_note"].splitlines()[0] == "total pending 500.00"
    cards = {c["label"]: D(c["value"]) for c in api.get("/api/v1/reports/pending_payments", {"due_within": "All pending"}).data["summary"]}
    assert (cards["Total pending"], cards["Awaiting Delivery"]) == (300, 200)
    assert D(data["totals"]["total_pending"]) == cards["Total pending"] + cards["Awaiting Delivery"] == 500
    on = timezone.localdate().isoformat()
    for view, card in (("Delivered Sales", "Total pending"), ("Awaiting Delivery", "Awaiting Delivery")):
        t = api.get("/api/v1/reports/sales_by_rep", {"date_from": on, "date_to": on, "delivery": view}).data["totals"]
        assert D(t["total_pending"]) == cards[card], view


def test_the_dashboard_says_what_was_delivered_this_month_as_the_report_does(api, tenant, world):
    """Owner, 26 Dec 2026: "Dashboard Delivered sale count does not match with sales by sale person delivered"; "do 1" — the
    card keeps this month's bills and adds what reached the shops this month, naming last month's bills in it."""
    from datetime import timedelta

    from apps.delivery.models import DeliveryNote
    from apps.sales.models import SalesInvoice

    w = world
    crossed, waits = _billed(api, tenant, w, w["rep"], "4", "cash"), _billed(api, tenant, w, w["rep"], "2", "cash")
    mine = _billed(api, tenant, w, w["rep"], "1", "cash")
    today = timezone.localdate()
    first = today.replace(day=1)
    last_month = first - timedelta(days=1)
    with tenant_context(tenant, tenant.owner):
        SalesInvoice.objects.filter(order_id__in=[crossed.pk, waits.pk]).update(date=last_month)
        DeliveryNote.objects.filter(order_id__in=[crossed.pk, mine.pk]).update(status="delivered", delivered_at=timezone.now())
    s = api.get("/api/v1/dashboard").data["sales"]
    assert (D(s["month"]), D(s["delivered"]), D(s["awaiting_delivery"])) == (100, 100, 0), "this month's bills, as before"
    assert (D(s["delivered_in_month"]), s["earlier_bills"], s["earlier_month"], s["month_name"]) == (500, 1, f"{last_month:%B}", f"{first:%B}")
    t = api.get("/api/v1/reports/sales_by_rep", {"date_from": first.isoformat(), "date_to": today.isoformat()}).data["totals"]
    assert D(t["delivered_sale"]) == D(s["delivered_in_month"]), "the same as Sales by Sale Person's Delivered Sales"


def test_the_dashboard_sales_performance_reads_as_sales_by_sale_person(api, tenant, world):
    """Owner, 29 Dec 2026, a list of 11 figures for the dashboard: Gross Sales, Discounts Allowed, Sales Returns, Net Sales,
    Average Order Value, Number of Sales Invoices, Today's Orders, Total Collections, Cash & Bank Balance, Cash and Credit
    Sales — each as Sales by Sale Person's All Sales view reads the month, by quick sums."""
    from apps.accounting.services import PaymentService
    from apps.delivery.models import DeliveryNote
    from apps.sales.models import SalesInvoice, SalesOrder
    from apps.sales.services import CreditNoteService

    w = world
    cash_order, credit_order = _billed(api, tenant, w, w["rep"], "4", "cash"), _billed(api, tenant, w, w["rep"], "2", "credit")
    gone = _billed(api, tenant, w, w["rep"], "1", "cash")
    with tenant_context(tenant, tenant.owner):
        SalesOrder.objects.filter(pk=gone.pk).update(status="cancelled")
        SalesInvoice.objects.filter(order_id=gone.pk).update(status="cancelled")
        cash_inv, credit_inv = SalesInvoice.objects.get(order_id=cash_order.pk), SalesInvoice.objects.get(order_id=credit_order.pk)
        DeliveryNote.objects.filter(order_id=cash_order.pk).update(status="delivered")
        line = cash_inv.lines.first()
        CreditNoteService.post(CreditNoteService.create(customer=cash_inv.customer, invoice=cash_inv, reason="back", lines=[
            {"variant": line.variant, "qty": D("1"), "unit_price": str(line.unit_price), "unit_cost": str(line.unit_cost), "condition": "damaged", "restock": False}]))
        PaymentService.record(direction="in", partner_type="customer", partner_id=str(w["cust"].id), amount=D("160"), method="cash",
                              allocations=[{"document_type": "sales_invoice", "document_id": str(credit_inv.pk), "amount": D("160")}], auto_allocate=False)
        PaymentService.settle_remaining(SalesInvoice.objects.get(pk=credit_inv.pk), over_limit_allowed=True)
    d = api.get("/api/v1/dashboard").data
    p, cash = d["performance"], d["cash"]
    t = api.get("/api/v1/reports/sales_by_rep", {"date_from": str(p["date_from"]), "date_to": str(p["date_to"]), "delivery": "All Sales"}).data["totals"]
    for mine, theirs in (("total_sale", "total_sale"), ("cash_sale", "cash_sale"), ("credit_sale", "credit_sale"), ("returns", "returns"), ("settlement", "settlement"), ("net_sales", "net_sale")):
        assert D(p[mine]) == D(t[theirs]), (mine, p[mine], t[theirs])
    assert p["invoices"] == int(t["invoices"]) == 2, "the cancelled bill is no sale"
    assert (D(p["total_sale"]), D(p["cash_sale"]), D(p["credit_sale"]), D(p["returns"]), D(p["settlement"]), D(p["net_sales"])) == (600, 400, 200, 100, 40, 460)
    assert D(p["gross_sales"]) == D(p["total_sale"]) + D(p["bill_discount"])
    assert D(p["gross_sales"]) - D(p["discounts"]) - D(p["returns"]) == D(p["net_sales"]), "Gross − Discounts − Returns = Net Sales"
    assert D(p["average"]) == 300 and p["orders_today"] == d["orders"]["today"] == 2 and D(p["orders_today_value"]) == 600, "today's orders, the cancelled one left out"
    assert (D(cash["collected_month"]), cash["receipts_month"]) == (160, 1)
    assert D(cash["cash_and_bank"]) == D(cash["in_hand"]) + D(cash["bank"])


def test_the_owner_changes_an_invoice_from_cash_to_credit(api, tenant, world):
    """Owner, 29 Dec 2026: "owner can edit the invoice's payment methord as well" — posted or not; the reports, the list's
    filter and the due date follow it; nobody else may."""
    from datetime import timedelta

    from rest_framework.test import APIClient

    from apps.accounts.models import User
    from apps.accounts.services import RoleService, UserService
    from apps.sales.models import SalesInvoice

    w = world
    with tenant_context(tenant, tenant.owner):
        w["cust"].credit_days = 0
        w["cust"].save(update_fields=["credit_days"])
    order = _billed(api, tenant, w, w["rep"], "4", "cash")
    with tenant_context(tenant, tenant.owner):
        inv = SalesInvoice.objects.get(order_id=order.pk)
        days = int(tenant.setting("credit_days_default") or 0)
    assert inv.status == "posted" and inv.payment_mode == "cash" and inv.due_date == inv.date

    r = api.post(f"/api/v1/invoices/{inv.pk}/payment-mode", {"payment_mode": "credit"}, format="json")
    assert r.status_code == 200, r.content
    assert r.data["payment_mode"] == "credit" and r.data["due_date"] == (inv.date + timedelta(days=days)).isoformat(), "not delivered: the days to pay from the bill's date"
    assert [x["id"] for x in api.get("/api/v1/invoices", {"payment_mode": "credit"}).data["results"]] == [str(inv.pk)]
    assert not api.get("/api/v1/invoices", {"payment_mode": "cash"}).data["results"]
    row = next(x for x in _summary(api)["rows"] if x["label"] == "Talha")
    assert (D(row["cash_sale"]), D(row["credit_sale"])) == (0, 400), "Sales by Sale Person reads the owner's choice"
    assert api.post(f"/api/v1/invoices/{inv.pk}/payment-mode", {"payment_mode": "later"}, format="json").status_code == 400

    with tenant_context(tenant, tenant.owner):
        role = RoleService.create_role(tenant, "Invoice Desk", ["sales.view_invoice", "sales.add_invoice", "sales.change_invoice"])
        UserService.create_tenant_user(tenant, "Desk", email="desk@modes.pk", password="Abcd-1234", roles=[role], warehouses=[])
        User.objects.filter(email="desk@modes.pk").update(must_change_password=False)
    c = APIClient()
    login = c.post("/api/v1/auth/login", {"identifier": "desk@modes.pk", "password": "Abcd-1234"}, format="json")
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {login.data['access']}", HTTP_X_TENANT_ID=str(tenant.id))
    assert c.post(f"/api/v1/invoices/{inv.pk}/payment-mode", {"payment_mode": "cash"}, format="json").status_code == 403, "the owner alone"

    back = api.post(f"/api/v1/invoices/{inv.pk}/payment-mode", {"payment_mode": "cash"}, format="json")
    assert back.data["payment_mode"] == "cash" and back.data["due_date"] == inv.date.isoformat()


def test_the_user_list_reads_a_to_z(api, tenant):
    """Owner, 29 Dec 2026: "user list page. show user alfabaticly" — small and capital letters alike."""
    from apps.accounts.models import User
    from apps.accounts.services import UserService

    with tenant_context(tenant, tenant.owner):
        for name in ("zubair", "Bilal", "asad", "Kamran"):
            UserService.create_tenant_user(tenant, name, email=f"{name.lower()}@atoz.pk", password="Abcd-1234", roles=[], warehouses=[])
        User.objects.filter(email__endswith="@atoz.pk").update(must_change_password=False)
    names = [u["full_name"] for u in api.get("/api/v1/users", {"page_size": 100}).data["results"]]
    assert names == sorted(names, key=str.lower) and len(names) >= 5, names
