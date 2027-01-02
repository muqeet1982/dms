"""
My reports on the phone (owner, 6 Dec 2026: "i want to show report related to it own data to user in mobile app as well.
like sale report, overude report etc."). A rep sees only their own sales and their shops' money, never cost or margin;
a delivery person sees their own days and trips.
"""
import re
from datetime import timedelta
from decimal import Decimal as D

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.core.tenancy import tenant_context

from .conftest import deliver_invoice, issue_order, seed_basic

pytestmark = pytest.mark.django_db

REP_PERMS = ["external.view_assigned_customers", "external.submit_order", "external.view_own_orders", "external.view_prices",
             "external.view_customer_outstanding"]


def _login(tenant, email, role):
    from apps.accounts.models import User
    from apps.accounts.services import UserService

    UserService.create_tenant_user(tenant, email.split("@")[0], email=email, password="Abcd-1234", roles=[role], warehouses=[])
    user = User.objects.get(email=email)
    User.objects.filter(pk=user.pk).update(must_change_password=False)
    return user


def _phone(tenant, email):
    c = APIClient()
    login = c.post("/api/v1/auth/login", {"identifier": email, "password": "Abcd-1234"}, format="json")
    assert login.status_code == 200, login.content
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {login.data['access']}", HTTP_X_TENANT_ID=str(tenant.id))
    return c


@pytest.fixture
def world(api, tenant):
    """Two reps, each with a shop and a sale; Talha's is three days overdue."""
    from apps.accounts.models import TenantMembership
    from apps.accounts.services import RoleService
    from apps.partners.models import Customer, SupplierRep
    from apps.sales.models import SalesInvoice

    wh, sup, v, cust = seed_basic(tenant)
    with tenant_context(tenant, tenant.owner):
        talha = SupplierRep.objects.create(supplier=sup, code="R-T", name="Talha")
        anza = SupplierRep.objects.create(supplier=sup, code="R-A", name="Anza")
        other = Customer.objects.create(code="C-OTHER", name="Anza Shop", phone="03001234567")
        cust.assigned_reps.add(talha)
        other.assigned_reps.add(anza)
        role = RoleService.create_role(tenant, "Field Sales", REP_PERMS, role_type="external")
        for rep, email in ((talha, "talha@probe.pk"), (anza, "anza@probe.pk")):
            user = _login(tenant, email, role)
            rep.user, rep.role = user, role
            rep.save(update_fields=["user", "role"])
            TenantMembership.objects.filter(user=user, tenant=tenant).update(supplier_rep=rep)
    invs = {}
    for rep, shop, qty in ((talha, cust, "2"), (anza, other, "1")):
        o = api.post("/api/v1/sales-orders", {"customer": str(shop.id), "warehouse": str(wh.id), "confirm": True, "rep": str(rep.id), "payment_mode": "cash",
                                              "lines": [{"variant": str(v.id), "qty": qty}]}, format="json").data
        issue_order(api, o["id"])
        inv = api.post(f"/api/v1/sales-orders/{o['id']}/invoice", {"post": True}, format="json").data[0]
        deliver_invoice(api, inv["id"])
        invs[rep.name] = inv
    with tenant_context(tenant, tenant.owner):
        SalesInvoice.objects.filter(pk=invs["Talha"]["id"]).update(due_date=timezone.localdate() - timedelta(days=3))
    return {"talha": _phone(tenant, "talha@probe.pk"), "anza": _phone(tenant, "anza@probe.pk"), "invs": invs, "cust": cust, "other": other}


def test_a_rep_sees_the_list_of_their_reports(world):
    data = world["talha"].get("/ext/v1/reports").data
    keys = [r["key"] for r in data["results"]]
    assert data["as"] == ["rep"]
    assert keys[:3] == ["my_sales", "daily_sales", "sales_by_day"] and "overdue" in keys and "pending_payments" in keys
    assert not {"my_deliveries", "my_trips"} & set(keys), "not a delivery person"
    flt = {r["key"]: [f["name"] for f in r["filters"]] for r in data["results"]}
    assert "sale_person" not in flt["my_sales"] and "customer_type" in flt["my_sales"] and "date_from" in flt["my_sales"]


def test_my_sales_is_mine_only_and_keeps_cost_and_margin_in(world):
    on = timezone.localdate().isoformat()
    data = world["talha"].get("/ext/v1/reports/my_sales", {"date_from": on, "date_to": on, "sale_person": "everyone"}).data
    assert len(data["rows"]) == 1 and D(data["rows"][0]["total_sale"]) == D("300")
    keys = [c["key"] for c in data["columns"]]
    assert not {"cogs", "margin_pct", "company_share", "label"} & set(keys) and not {"cogs", "margin_pct", "company_share"} & set(data["totals"])
    assert {c["key"]: c["type"] for c in data["columns"]}["total_sale"] == "money" and {c["key"]: c["type"] for c in data["columns"]}["qty"] == "number"
    assert [s["label"] for s in data["summary"]][:3] == ["Total Sale", "Cash", "Credit"]
    anza = world["anza"].get("/ext/v1/reports/my_sales", {"date_from": on, "date_to": on}).data
    assert D(anza["rows"][0]["total_sale"]) == D("150")


def test_overdue_and_balances_are_only_my_shops(world):
    mine = world["talha"].get("/ext/v1/reports/overdue").data
    assert [r["invoice"] for r in mine["rows"]] == [world["invs"]["Talha"]["number"]] and mine["rows"][0]["days_overdue"] == 3
    assert "sale_person" not in [c["key"] for c in mine["columns"]]
    assert world["anza"].get("/ext/v1/reports/overdue").data["rows"] == []
    ageing = world["anza"].get("/ext/v1/reports/shop_balances").data
    assert [r["customer"] for r in ageing["rows"]] == ["Anza Shop"]
    pending = world["talha"].get("/ext/v1/reports/pending_payments", {"due_within": "All pending"}).data
    assert [r["invoice"] for r in pending["rows"]] == [world["invs"]["Talha"]["number"]] and pending["summary"]


def test_sales_by_shop_and_product_leave_out_cost(world):
    on = timezone.localdate().isoformat()
    for key in ("sales_by_shop", "sales_by_product", "daily_sales", "sales_by_day", "daily_sheet", "returns", "pending_orders", "cancelled_orders", "credit_limits"):
        r = world["talha"].get(f"/ext/v1/reports/{key}", {"date_from": on, "date_to": on})
        assert r.status_code == 200, (key, r.content)
        cols = {c["key"] for c in r.data["columns"]}
        assert not {"cogs", "gross_margin", "margin_pct", "company_share", "cost_value", "sale_person"} & cols, key
    shops = world["talha"].get("/ext/v1/reports/sales_by_shop", {"date_from": on, "date_to": on}).data
    assert [r["label"] for r in shops["rows"]] == [world["cust"].name]


def test_what_a_rep_cannot_open(world, tenant):
    assert world["talha"].get("/ext/v1/reports/my_trips").status_code == 403, "a rep's login is not a delivery person"
    assert world["talha"].get("/ext/v1/reports/no_such").status_code == 404
    from apps.accounts.services import RoleService
    from apps.accounts.models import TenantMembership

    with tenant_context(tenant, tenant.owner):
        bare = RoleService.create_role(tenant, "Orders only", ["external.view_own_orders", "external.submit_order"], role_type="external")
        m = TenantMembership.objects.get(user__email="anza@probe.pk", tenant=tenant)
        m.groups.set([bare.group])
        m.permissions_version += 1
        m.save(update_fields=["permissions_version"])
    phone = _phone(tenant, "anza@probe.pk")
    keys = [r["key"] for r in phone.get("/ext/v1/reports").data["results"]]
    assert "overdue" not in keys and "my_sales" not in keys and "returns" in keys, "no prices, no outstanding"
    assert phone.get("/ext/v1/reports/overdue").status_code == 403


def test_a_delivery_person_sees_their_own_days_and_trips(api, tenant, world):
    from apps.accounts.services import RoleService
    from apps.delivery.models import DeliveryTrip, Driver

    with tenant_context(tenant, tenant.owner):
        role = RoleService.create_role(tenant, "Rider", ["delivery.view_trip", "delivery.report_arrival", "tracking.view_own"])
        user = _login(tenant, "rider@probe.pk", role)
        driver = Driver.objects.create(name="Bilal", user=user)
        other = Driver.objects.create(name="Someone Else")
        from apps.inventory.models import Warehouse

        wh = Warehouse.objects.first()
        DeliveryTrip.objects.create(number="TRIP-MINE", date=timezone.localdate(), warehouse=wh, driver=driver, status="completed")
        DeliveryTrip.objects.create(number="TRIP-OTHER", date=timezone.localdate(), warehouse=wh, driver=other, status="completed")
    phone = _phone(tenant, "rider@probe.pk")
    data = phone.get("/ext/v1/reports").data
    assert data["as"] == ["rider"] and [r["key"] for r in data["results"]] == ["my_deliveries", "my_trips"]
    trips = phone.get("/ext/v1/reports/my_trips").data
    assert [r["number"] for r in trips["rows"]] == ["TRIP-MINE"] and "driver" not in [c["key"] for c in trips["columns"]]
    days = phone.get("/ext/v1/reports/my_deliveries").data
    assert [r["trips"] for r in days["rows"]] == [1] and "fuel_cost" not in [c["key"] for c in days["columns"]]
    assert phone.get("/ext/v1/reports/my_sales").status_code == 403


def test_the_owner_on_the_phone_sees_the_company(api, world):
    on = timezone.localdate().isoformat()
    data = api.get("/ext/v1/reports").data
    assert data["as"] == ["staff"] and "my_sales" in [r["key"] for r in data["results"]]
    rows = api.get("/ext/v1/reports/my_sales", {"date_from": on, "date_to": on}).data["rows"]
    assert sum(D(r["total_sale"]) for r in rows) == D("450"), "both reps"
    # the cards are the company's, not the first sale person's; with no rows they keep their types (mobile AI, 16 Dec 2026)
    for path in ("/ext/v1/reports/my_sales", "/ext/v1/company-reports/sales_by_rep"):
        got = api.get(path, {"date_from": on, "date_to": on}).data
        assert D({c["label"]: c["value"] for c in got["summary"]}["Total Sale"]) == D("450") == D(got["totals"]["total_sale"])
        none = api.get(path, {"date_from": "2020-01-01", "date_to": "2020-01-02"}).data
        assert none["rows"] == [] and {c["label"]: c["type"] for c in none["summary"]}["Awaiting Delivery"] == "money"
        assert {c["key"]: c["type"] for c in none["columns"]}["awaiting_delivery"] == "money"


def test_what_the_mobile_ai_found_in_the_data(world):
    """Mobile AI, 6 Dec 2026: Returns' totals carried cost; an all-empty money column read as text; cards had no type;
    an invoice row could not open its PDF (opened by order)."""
    on = timezone.localdate().isoformat()
    back = world["talha"].get("/ext/v1/reports/returns", {"date_from": on, "date_to": on}).data
    assert not [k for k in back["totals"] if "cost" in k] and not [c for c in back["columns"] if "cost" in c["key"]]

    pending = world["talha"].get("/ext/v1/reports/pending_payments", {"due_within": "All pending"}).data
    types = {c["key"]: c["type"] for c in pending["columns"]}
    assert types["cash_due"] == "money" and types["credit_due"] == "money" and types["due"] == "money"
    assert all(card.get("type") in ("money", "number", "pct", "date", "text") for card in pending["summary"])
    assert pending["rows"][0].get("order_id") and pending["rows"][0].get("invoice_id")

    overdue = world["talha"].get("/ext/v1/reports/overdue").data
    assert overdue["rows"][0].get("invoice_id") == world["invs"]["Talha"]["id"] and overdue["rows"][0].get("order_id")

    mine = world["talha"].get("/ext/v1/reports/my_sales", {"date_from": on, "date_to": on}).data
    cards = {c["label"]: c["type"] for c in mine["summary"]}
    assert cards["Invoices"] == "number" and cards["Total Sale"] == "money"

    month = world["talha"].get("/ext/v1/reports/sales_by_day", {"date_from": on, "date_to": on, "granularity": "month"}).data
    assert {c["key"]: c["type"] for c in month["columns"]}.get("period") == "month"


def test_numbers_of_things_are_text_and_order_lists_carry_their_amount(tenant):
    """Mobile AI, 13 Dec 2026: Keune's all-digit batches and an empty credit_note column came typed money; Orders Not
    Delivered Yet and Cancelled / Rejected Orders sent only a count as their total."""
    from apps.integrations.ext_reports import _col_type
    from apps.reports.operational import pending_orders, rejected_orders

    assert _col_type("batch", [{"batch": "208795"}]) == "text"
    assert _col_type("credit_note", [{"credit_note": None}]) == "text"
    assert _col_type("total", [{"total": "12.50"}]) == "money"
    with tenant_context(tenant, tenant.owner):
        for out in (pending_orders(), rejected_orders()):
            assert set(out["totals"]) == {"count", "total"}
            assert D(out["totals"]["total"]) == sum((D(r["total"]) for r in out["rows"]), D(0))


def test_an_external_role_opens_only_the_reports_ticked_for_it(api, world, tenant):
    """Owner, 17 Dec 2026: "in external role give option to only assign the report i want. not all"."""
    from apps.accounts.models import GroupProfile

    role = GroupProfile.objects.get(tenant=tenant, name="Field Sales")
    card = next(m for m in api.get("/api/v1/permissions-catalog", {"role_type": "external"}).data if m.get("only_chosen"))
    assert {p["label"] for p in card["permissions"]} >= {"My Sales Only", "Sales by Sale Person (Everyone)", "Payment Overdue (Own Only)", "Payment Overdue (Everyone)", "My Trips"}
    ticked = REP_PERMS + ["external.only_chosen_reports", "external.report_my_sales", "external.report_overdue"]
    r = api.patch(f"/api/v1/roles/{role.id}", {"permissions": ticked}, format="json")
    assert r.status_code == 200 and set(r.data["permissions"]) == set(ticked), r.content
    c = _phone(tenant, "talha@probe.pk")
    assert {x["key"] for x in c.get("/ext/v1/reports").data["results"]} == {"my_sales", "overdue"}
    assert c.get("/ext/v1/reports/my_sales").status_code == 200
    assert c.get("/ext/v1/reports/sales_by_shop").status_code == 403
    # a role with nothing but ticks opens them (TDN's "Keune Reporting": every tick was greyed out without its other rights)
    on = timezone.localdate().isoformat()
    api.patch(f"/api/v1/roles/{role.id}", {"permissions": ["external.only_chosen_reports", "external.report_my_sales", "external.report_sales_by_person"]}, format="json")
    c = _phone(tenant, "talha@probe.pk")
    assert {x["key"] for x in c.get("/ext/v1/reports").data["results"]} == {"my_sales", "sales_by_person"}
    mine = c.get("/ext/v1/reports/my_sales", {"date_from": on, "date_to": on}).data
    every = c.get("/ext/v1/reports/sales_by_person", {"date_from": on, "date_to": on}).data
    assert len(mine["rows"]) == 1 and {r["label"] for r in every["rows"]} == {"Talha", "Anza"} and D(every["totals"]["total_sale"]) == D("450")
    assert not [k["key"] for k in every["columns"] if k["key"] in ("cogs", "margin_pct", "company_share")] and "cogs" not in every["totals"]
    # none ticked: none; not limited: all of them again
    api.patch(f"/api/v1/roles/{role.id}", {"permissions": REP_PERMS + ["external.only_chosen_reports"]}, format="json")
    assert _phone(tenant, "talha@probe.pk").get("/ext/v1/reports").data["results"] == []
    api.patch(f"/api/v1/roles/{role.id}", {"permissions": REP_PERMS}, format="json")
    every = [x["key"] for x in _phone(tenant, "talha@probe.pk").get("/ext/v1/reports").data["results"]]
    assert len(every) == 13 and "sales_by_person" not in every, "everyone's figures only by their own tick"


def test_an_office_role_cannot_hold_a_reps_report(api, tenant):
    r = api.post("/api/v1/roles", {"name": "Clerk", "role_type": "internal", "permissions": ["external.report_my_sales"]}, format="json")
    assert r.status_code == 400


def test_one_reps_own_reports_stand_over_the_role(api, world, tenant):
    """Owner, 17 Dec 2026: "also option to set what report to show to what role and user and also on mobile app as well."."""
    from apps.accounts.models import TenantMembership

    m = TenantMembership.objects.get(tenant=tenant, user__email="talha@probe.pk")
    own = ["external.only_chosen_reports", "external.report_my_sales"]
    r = api.patch(f"/api/v1/users/{m.id}", {"report_choice": own + ["reports.only_chosen_reports", "reports.open_daily_sales"]}, format="json")
    assert r.status_code == 200, r.content
    c = _phone(tenant, "talha@probe.pk")
    assert {x["key"] for x in c.get("/ext/v1/reports").data["results"]} == {"my_sales"}, "and no office report, though one was sent"
    assert c.get("/ext/v1/reports/overdue").status_code == 403
    assert not any(p.startswith("reports.") for p in c.get("/ext/v1/me").data["permissions"])
    assert api.patch(f"/api/v1/users/{m.id}", {"report_choice": ["external.view_prices"]}, format="json").status_code == 400
    assert api.patch(f"/api/v1/users/{m.id}", {"report_choice": None}, format="json").data["report_choice"] is None
    assert len(_phone(tenant, "talha@probe.pk").get("/ext/v1/reports").data["results"]) == 13


def test_everyones_reports_are_of_the_logins_own_company_only(api, world, tenant):
    """Owner, 17 Dec 2026: "Everyone" versions of Sales By Shop and By Product, showing a Keune person only Keune products."""
    from apps.accounts.models import GroupProfile
    from apps.catalog.models import ProductVariant
    from apps.partners.models import Supplier
    from apps.sales.models import SalesInvoice, SalesInvoiceLine

    keys = ["sales_by_person", "shops_everyone", "products_everyone"]
    role = GroupProfile.objects.get(tenant=tenant, name="Field Sales")
    api.patch(f"/api/v1/roles/{role.id}", {"permissions": ["external.only_chosen_reports", *[f"external.report_{k}" for k in keys]]}, format="json")
    c = _phone(tenant, "talha@probe.pk")
    on = timezone.localdate().isoformat()
    run = lambda k: c.get(f"/ext/v1/reports/{k}", {"date_from": on, "date_to": on}).data
    assert {x["key"] for x in c.get("/ext/v1/reports").data["results"]} == set(keys)
    assert len(run("shops_everyone")["rows"]) == 2 and len(run("products_everyone")["rows"]) == 1, "both reps' shops, one product"
    for k in keys:
        assert not [x["key"] for x in run(k)["columns"] if x["key"] in ("cogs", "gross_margin", "margin_pct", "company_share")], k

    # a third of Talha's bill becomes another company's product: that part leaves all three, its own two thirds stay
    before = {k: run(k)["totals"] for k in keys}
    with tenant_context(tenant, tenant.owner):
        inv = SalesInvoice.objects.get(pk=world["invs"]["Talha"]["id"])
        line = inv.lines.first()
        v = line.variant
        other = type(v.product).objects.get(pk=v.product_id)
        other.pk, other.code = None, "OTHER-1"
        for f in ("sku", "item_code", "upc"):
            if hasattr(other, f):
                setattr(other, f, "OTHER-1")
        other.name, other.supplier = "Other Cream", Supplier.objects.create(code="S-2", name="Other Maker")
        other._state.adding = True
        other.save()
        ov = ProductVariant.objects.create(product=other, name="Other Cream", sku="OTHER-1", sale_price=v.sale_price)
        SalesInvoiceLine.objects.filter(pk=line.pk).update(qty=line.qty * 2 / 3, line_total=line.line_total * 2 / 3)
        line.pk, line.variant, line.qty, line.line_total = None, ov, line.qty / 3, line.line_total / 3
        line._state.adding = True
        line.save()
    after = {k: run(k)["totals"] for k in keys}
    assert [r["label"] for r in run("products_everyone")["rows"]] != [] and "Other Cream" not in str(run("products_everyone"))
    lost = D(world["invs"]["Talha"]["total"]) / 3
    assert abs(D(before["sales_by_person"]["total_sale"]) - D(after["sales_by_person"]["total_sale"]) - lost) < D("0.02")
    for k in ("shops_everyone", "products_everyone"):
        assert abs(D(before[k]["net_sales"]) - D(after[k]["net_sales"]) - lost) < D("0.02"), k
    assert D(api.get("/ext/v1/reports/my_sales", {"date_from": on, "date_to": on}).data["totals"]["total_sale"]) == D("450"), "the office still reads every company"


def test_switched_off_columns_stay_on_the_login(world):
    """Owner, 17 Dec 2026: a company's login switches its report columns, and finds them so next time, on any computer."""
    talha, anza = world["talha"], world["anza"]
    assert talha.get("/api/v1/me").data["hidden_columns"] == {}
    r = talha.post("/api/v1/me/columns", {"key": "portal.hide.my_sales", "hide": ["returns", "pending", "returns"]}, format="json")
    assert r.status_code == 200 and r.data["hide"] == ["returns", "pending"]
    talha.post("/api/v1/me/columns", {"key": "portal.hide.overdue", "hide": ["phone"]}, format="json")
    talha.post("/api/v1/me/columns", {"key": "portal.hide.my_sales", "hide": []}, format="json")   # all back on is a choice too
    assert talha.get("/api/v1/me").data["hidden_columns"] == {"portal.hide.my_sales": [], "portal.hide.overdue": ["phone"]}
    assert anza.get("/api/v1/me").data["hidden_columns"] == {}
    assert talha.post("/api/v1/me/columns", {"key": "x", "hide": "returns"}, format="json").status_code in (400, 422)


def test_the_portal_gets_the_web_page_its_filters_and_files(world, tenant):
    """Owner, 17 Dec 2026: "Keune reporting should be same like other report like filters and excel, pdf print"."""
    from apps.accounts.models import TenantMembership
    from apps.accounts.services import RoleService
    from apps.catalog.models import Product
    from apps.partners.models import Supplier, SupplierRep

    with tenant_context(tenant, tenant.owner):
        sup = SupplierRep.objects.get(name="Talha").supplier
        role = RoleService.create_role(tenant, "Company Reporting", ["external.only_chosen_reports", "external.report_sales_by_person",
                                                                      "external.report_shops_everyone", "external.report_products_everyone"], role_type="external")
        user = _login(tenant, "boss@probe.pk", role)
        boss = SupplierRep.objects.create(supplier=sup, code="R-B", name="Company Boss", user=user, role=role)
        TenantMembership.objects.filter(user=user, tenant=tenant).update(supplier_rep=boss)
        stranger = SupplierRep.objects.create(supplier=Supplier.objects.create(code="S-X", name="Another Company"), code="R-X", name="Stranger")
        talha, anza = SupplierRep.objects.get(name="Talha"), SupplierRep.objects.get(name="Anza")
        assert Product.objects.filter(supplier=sup).exists()
    c, on = _phone(tenant, "boss@probe.pk"), timezone.localdate().isoformat()
    dates = {"date_from": on, "date_to": on}
    # the filters the office has; a client that does not fill lists from the server (the phone) is not offered Sale Person
    listed = {r["key"]: r for r in c.get("/ext/v1/reports", {"options": 1}).data["results"]}
    assert set(listed) == {"sales_by_person", "shops_everyone", "products_everyone"}
    assert [f["name"] for f in listed["shops_everyone"]["filters"]] == ["date_from", "date_to", "customer", "customer_type", "sale_person"]
    assert all("sale_person" not in [f["name"] for f in r["filters"]] for r in c.get("/ext/v1/reports").data["results"])
    # what each may pick
    pick = lambda key, f: {o["label"]: o["value"] for o in c.get(f"/ext/v1/reports/{key}/options", {"filter": f}).data["results"]}  # noqa: E731
    assert set(pick("shops_everyone", "customer")) == {world["cust"].name, "Anza Shop"} and len(pick("products_everyone", "product")) >= 1
    assert {"Talha", "Anza"} <= set(pick("sales_by_person", "sale_person")) and stranger.name not in pick("sales_by_person", "sale_person")
    assert c.get("/ext/v1/reports/sales_by_shop/options", {"filter": "customer"}).status_code == 403   # not a report it was given
    assert c.get("/ext/v1/reports/shops_everyone/options", {"filter": "warehouse"}).status_code == 404
    # the page: the office's shape, nothing of cost or margin anywhere, and the filters narrow it
    for key in listed:
        page = c.get(f"/ext/v1/reports/{key}", {**dates, "view": "web"}).data
        assert page["rows"] and isinstance(page["columns"][0], str) and "drill" not in page and "links" not in page
        assert not re.search("cogs|margin|company_share|cost", str(page)), key
    shops = lambda **q: sorted(r["label"] for r in c.get("/ext/v1/reports/shops_everyone", {**dates, "view": "web", **q}).data["rows"])  # noqa: E731
    assert len(shops()) == 2 and shops(customer=str(world["other"].id)) == ["Anza Shop"] == shops(sale_person=str(anza.id))
    assert [r["label"] for r in c.get("/ext/v1/reports/sales_by_person", {**dates, "view": "web", "sale_person": str(talha.id)}).data["rows"]] == ["Talha"]
    # the files: the same columns, less the ones switched off
    for fmt in ("pdf", "xlsx", "csv"):
        r = c.get("/ext/v1/reports/shops_everyone", {**dates, "format": fmt, "sale_person": str(anza.id)})
        assert r.status_code == 200 and f"shops_everyone.{fmt}" in r["Content-Disposition"]
    text = c.get("/ext/v1/reports/shops_everyone", {**dates, "format": "csv", "hide_columns": "returns"}).content.decode("utf-8-sig")
    assert "Anza Shop" in text and "Total Sale" in text and "Returns" not in text and not re.search("COGS|Margin|Company Share", text)
    # a rep's own report stays their own, whoever they ask for, and so do its files and its list of shops
    mine = world["talha"].get("/ext/v1/reports/sales_by_shop", {**dates, "view": "web", "sale_person": str(anza.id)}).data
    assert [r["label"] for r in mine["rows"]] == [world["cust"].name] and "Anza" not in str(mine)
    assert "Anza" not in world["talha"].get("/ext/v1/reports/sales_by_shop", {**dates, "format": "csv"}).content.decode("utf-8-sig")
    assert [o["label"] for o in world["talha"].get("/ext/v1/reports/sales_by_shop/options", {"filter": "customer"}).data["results"]] == [world["cust"].name]
    assert world["talha"].get("/ext/v1/reports/shops_everyone", {**dates, "format": "pdf"}).status_code == 403


def test_the_portal_opens_the_invoices_awaiting_delivery(api, world, tenant):
    """Owner, 2 Jan 2027: Sales by Sale Person's Awaiting Delivery shows how many invoices and opens their list — "need same
    for keune reporting as well for their users". The list goes without the ids that link into the office."""
    from apps.accounts.models import TenantMembership
    from apps.accounts.services import RoleService
    from apps.inventory.models import Warehouse
    from apps.partners.models import SupplierRep

    with tenant_context(tenant, tenant.owner):
        talha = SupplierRep.objects.get(name="Talha")
        role = RoleService.create_role(tenant, "Company Reporting", ["external.only_chosen_reports", "external.report_sales_by_person"], role_type="external")
        user = _login(tenant, "boss@probe.pk", role)
        boss = SupplierRep.objects.create(supplier=talha.supplier, code="R-B", name="Company Boss", user=user, role=role)
        TenantMembership.objects.filter(user=user, tenant=tenant).update(supplier_rep=boss)
        wh, v = Warehouse.objects.get(code="MAIN"), talha.supplier.products.first().variants.first()
    o = api.post("/api/v1/sales-orders", {"customer": str(world["cust"].id), "warehouse": str(wh.id), "confirm": True, "rep": str(talha.id), "payment_mode": "cash",
                                          "lines": [{"variant": str(v.id), "qty": "1"}]}, format="json").data
    issue_order(api, o["id"])
    waiting = api.post(f"/api/v1/sales-orders/{o['id']}/invoice", {"post": True}, format="json").data[0]
    on = timezone.localdate().isoformat()
    page = _phone(tenant, "boss@probe.pk").get("/ext/v1/reports/sales_by_person", {"date_from": on, "date_to": on, "delivery": "All Sales", "view": "web"}).data
    assert page["note_lists"] == {"awaiting_delivery": {"rows": "awaiting_invoices", "title": "Awaiting Delivery"}}
    row = next(r for r in page["rows"] if r["label"] == "Talha")
    assert row["awaiting_note"] == "1 invoice"
    (item,) = row["awaiting_invoices"]
    assert item["number"] == waiting["number"] and item["customer"] == world["cust"].name and D(item["amount"]) == D("150")
    assert not [k for k in item if k == "id" or k.endswith("_id")], "nothing that links into the office"
